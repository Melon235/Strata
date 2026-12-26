"""Exercise diagnostic projections and visible-scope admission offline."""

from __future__ import annotations

import json
from difflib import unified_diff
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_flash24 import _cases, _profile

from eval.flash import transport
from eval.flash24.protocol import SLOTS, canonical
from eval.oracle import __main__ as oracle
from eval.oracle.bank import Artifact
from eval.oracle.judge import GroupResult
from eval.oracle.workspace import PatchRejected, make_solver_commit, pack_snapshot
from eval.p24_followup import scoped_inputs
from eval.p24_followup.replay import project_patch, verify_projection
from eval.p24_followup.scoped_inputs import ScopedInput, prepare_scoped_request
from eval.pilot.experiment import _git_output
from eval.pilot.protocol import checksum

_IMPLEMENTATION = "pkg/fixture/value.go"
_PUBLIC_TEST = "pkg/fixture/value_test.go"
_HIDDEN_TEST = "pkg/fixture/contract_test.go"
_PACKAGE = "example.local/module/pkg/fixture"
_BASE = b"package fixture\n\nfunc value() int { return 0 }\n"
_UPDATED = _BASE.replace(b"return 0", b"return 1")
_PUBLIC = b"package fixture\n\n// Original public test file.\n"
_DIFF_FLAGS = ("diff", "--binary", "--no-ext-diff", "--no-textconv", "HEAD")


def _work(root: Path) -> None:
    (root / _IMPLEMENTATION).parent.mkdir(parents=True)
    (root / _IMPLEMENTATION).write_bytes(_BASE)
    (root / _IMPLEMENTATION).chmod(0o644)
    (root / _PUBLIC_TEST).write_bytes(_PUBLIC)
    (root / "KEEP").write_text("Keep original bytes.\n", encoding="utf-8")


def _diff(name: str, old: bytes, new: bytes) -> bytes:
    return (
        f"diff --git a/{name} b/{name}\n".encode()
        + "".join(
            unified_diff(
                old.decode().splitlines(keepends=True),
                new.decode().splitlines(keepends=True),
                fromfile=f"a/{name}",
                tofile=f"b/{name}",
            )
        ).encode()
    )


def test_projection_retains_entire_implementation_and_frozen_public_test(tmp_path):
    captured = tmp_path / "capture"
    _work(captured)
    make_solver_commit(captured)
    head = _git_output(captured, "rev-parse", "HEAD").strip().decode()
    (captured / _IMPLEMENTATION).write_bytes(_UPDATED)
    allowed = _git_output(captured, *_DIFF_FLAGS)
    (captured / _PUBLIC_TEST).write_bytes(_PUBLIC + b"// Do not copy this.\n")
    patch = _git_output(captured, *_DIFF_FLAGS)

    selected = project_patch(patch, (_IMPLEMENTATION,), _PACKAGE, {_HIDDEN_TEST})
    assert selected.patch == allowed
    assert selected.omitted_tests == (_PUBLIC_TEST,)

    work = tmp_path / "replay"
    _work(work)
    proof = verify_projection(work, head, selected)
    assert proof["implementation_sha256"] == {_IMPLEMENTATION: checksum(_UPDATED)}
    assert (work / _IMPLEMENTATION).read_bytes() == _UPDATED
    assert (work / _PUBLIC_TEST).read_bytes() == _PUBLIC
    assert _git_output(captured, *_DIFF_FLAGS) == patch


@pytest.mark.parametrize(
    "invalid_path", ["elsewhere/other_test.go", _HIDDEN_TEST, "go.mod"]
)
def test_projection_rejects_paths_outside_implementation_and_adjacent_public_test(
    invalid_path,
):
    patch = _diff(_IMPLEMENTATION, _BASE, _UPDATED)
    patch += _diff(invalid_path, _PUBLIC, _PUBLIC + b"// change\n")
    with pytest.raises(PatchRejected, match="outside implementation"):
        project_patch(patch, (_IMPLEMENTATION,), _PACKAGE, {_HIDDEN_TEST})


@pytest.mark.parametrize(
    "mode_change", [b"old mode 100644\nnew mode 100755\n", b"new file mode 100644\n"]
)
def test_projection_validates_metadata_on_discarded_file(mode_change):
    allowed = _diff(_IMPLEMENTATION, _BASE, _UPDATED)
    header, rest = _diff(_PUBLIC_TEST, _PUBLIC, _PUBLIC + b"// change\n").split(
        b"\n", 1
    )
    with pytest.raises(PatchRejected, match="modify existing file contents"):
        project_patch(
            allowed + header + b"\n" + mode_change + rest,
            (_IMPLEMENTATION,),
            _PACKAGE,
            set(),
        )


def test_frozen_judge_admits_implementation_and_rejects_unlisted_tests(
    tmp_path, monkeypatch
):
    start = tmp_path / "start"
    _work(start)
    archive = tmp_path / "source.tar.gz"
    pack_snapshot(start, (_IMPLEMENTATION, _PUBLIC_TEST), {}, archive)
    case = _cases()[0]
    public = case.public.model_copy(update={"package": _PACKAGE})
    case = case.model_copy(
        update={
            "allowed": (_IMPLEMENTATION,),
            "snapshot": Artifact.capture(tmp_path, archive.name),
            "public": public,
        }
    )
    seen = []

    def run_public(toolchain, work, cache, group, log):
        assert group == public
        assert (work / _IMPLEMENTATION).read_bytes() == _UPDATED
        assert (work / _PUBLIC_TEST).read_bytes() == _PUBLIC
        seen.append(log.name)
        return GroupResult("failed", expected=1, executed=1)

    monkeypatch.setattr(oracle, "run_tests", run_public)
    implementation = _diff(_IMPLEMENTATION, _BASE, _UPDATED)
    mixed = implementation + _diff(_PUBLIC_TEST, _PUBLIC, _PUBLIC + b"// change\n")
    verdict = oracle.evaluate(
        tmp_path, case, implementation, tmp_path / "cache", tmp_path / "safe"
    )
    assert verdict.status == "public_failure" and seen == ["public.jsonl"]
    verdict = oracle.evaluate(
        tmp_path, case, mixed, tmp_path / "cache", tmp_path / "blocked"
    )
    assert verdict.status == "patch_rejected" and seen == ["public.jsonl"]


def test_all_scoped_inputs_recompute_from_judge_even_if_tampering_is_rehashed(
    tmp_path, monkeypatch
):
    run = Mock()
    run.root = tmp_path / "sealed"
    frozen = run.root / "frozen"
    (frozen / "inputs").mkdir(parents=True)
    run.original.bank.cases = _cases()
    run.original.protocol.profile = _profile()
    run.protocol.attachments = {}
    for slot in SLOTS:
        raw = f"{slot.case} original request.  \n".encode()
        if slot.arm == "oracle":
            raw += b"\n| Normative table |\n\nTrailing whitespace preserved.  \n"
        (frozen / slot.input_path).write_bytes(raw)
        run.protocol.attachments[slot.input_path] = checksum(raw)
    monkeypatch.setattr(scoped_inputs, "sealed_run", lambda: (run, {}))
    root = tmp_path / "new"
    digest = scoped_inputs.generate_inputs(root)
    _, inputs = scoped_inputs.verify_inputs(root, digest)
    assert len(inputs) == 8
    for case in run.original.bank.cases:
        direct = inputs[f"inputs/{case.id}-native.md"]
        reference = inputs[f"inputs/{case.id}-oracle.md"]
        assert direct.scope == reference.scope
        assert b"- `decision.go`" in direct.scope
        assert b"Do not add, modify, delete, or rename any test file" in direct.scope
        assert reference.prompt.removeprefix(reference.scope) == reference.original
        assert reference.original.startswith(direct.original)
        for arm in ("native", "oracle"):
            path = f"inputs/{case.id}-{arm}.md"
            assert inputs[path].original == (frozen / path).read_bytes()

    target = "inputs/Q01-oracle.md"
    (root / target).write_bytes(inputs[target].original)
    with pytest.raises(ValueError, match="missing the exact"):
        scoped_inputs.verify_inputs(root, digest)
    record = json.loads((root / "manifest.json").read_bytes())
    record["inputs"][target]["scoped_sha256"] = checksum(inputs[target].original)
    altered = canonical(record) + b"\n"
    (root / "manifest.json").write_bytes(altered)
    with pytest.raises(ValueError, match="manifest differs"):
        scoped_inputs.verify_inputs(root, checksum(altered))


def _message(body: bytes, role: str = "user") -> dict:
    return {
        "type": "message",
        "role": role,
        "content": [{"type": "input_text", "text": body.decode()}],
    }


def _request(*messages: dict, **metadata) -> bytes:
    return json.dumps({"input": messages, **metadata}).encode()


@pytest.mark.parametrize(
    "fault", ["metadata", "developer", "wrong-path", "wrong-arm", "duplicate"]
)
def test_scope_gate_denies_before_compiling_untrusted_input(fault):
    item = ScopedInput(b"Original task.\n", (_IMPLEMENTATION,))
    body = {
        "metadata": _request(_message(item.original), scope=item.scope.decode()),
        "developer": _request(
            _message(item.scope, "developer"), _message(item.original)
        ),
        "wrong-path": _request(
            _message(ScopedInput(item.original, ("other.go",)).prompt)
        ),
        "wrong-arm": _request(_message(item.prompt + b"Other arm.\n")),
        "duplicate": _request(_message(item.prompt), _message(item.prompt)),
    }[fault]
    compile_request = Mock()
    with pytest.raises(transport._RequestRejected, match="authorized_prompt"):
        prepare_scoped_request(
            compile_request,
            item,
            body,
            item.prompt.decode(),
            True,
            transport._History(),
            None,
        )
    compile_request.assert_not_called()


def test_scope_gate_rechecks_final_serialized_continuation():
    item = ScopedInput(b"Original task with long appendix.\n", (_IMPLEMENTATION,))
    raw = _request(_message(item.prompt))
    resume = transport._Compaction("synthetic recap", ())
    continuation = _message(b"Continue the original task.")
    correct = _request(_message(item.prompt), continuation)
    prepare = Mock(return_value=Mock(body=correct))
    assert (
        prepare_scoped_request(
            prepare,
            item,
            raw,
            item.prompt.decode(),
            False,
            transport._History(),
            resume,
        ).body
        == correct
    )
    prepare.return_value = Mock(body=_request(_message(item.original), continuation))
    with pytest.raises(transport._RequestRejected, match="authorized_prompt"):
        prepare_scoped_request(
            prepare,
            item,
            raw,
            item.prompt.decode(),
            False,
            transport._History(),
            resume,
        )
