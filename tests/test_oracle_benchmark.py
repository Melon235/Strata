import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from codecs import BOM_UTF8
from difflib import diff_bytes, unified_diff
from pathlib import Path
from stat import S_IMODE

import pytest

from eval.oracle import __main__ as oracle
from eval.oracle import judge
from eval.oracle.bank import Artifact, Bank, Case, Toolchain
from eval.oracle.bank import TestGroup as Group
from eval.oracle.judge import ContainerRun, GroupResult, container_command, judge_events
from eval.oracle.receipt import Verdict, audit_receipt, matches_calibration
from eval.oracle.receipt import test_verdict as score_test_runs
from eval.oracle.workspace import (
    PatchRejected,
    apply_candidate,
    make_solver_commit,
    pack_snapshot,
    read_patch,
    unpack_snapshot,
)

PACKAGE = "example.invalid/toy"
GO_FILE = "controller.go"
HIDDEN = "invariants_test.go"
GROUP = Group(package=PACKAGE, run="^TestBehavior$", expected=("TestBehavior",))
FULL = Group(package=PACKAGE, run=None, expected=("TestBehavior",))
TOOLCHAIN = Toolchain(
    image="sha256:" + "a" * 64, platform="linux/amd64", go_version="go1.26.2"
)
ORIGINAL = b"package toy\n\nconst decision = 0\n"
PATCH = (
    b"diff --git a/controller.go b/controller.go\n"
    b"--- a/controller.go\n+++ b/controller.go\n@@ -1,3 +1,3 @@\n"
    b" package toy\n \n-const decision = 0\n+const decision = 1\n"
)


def artifact(root: Path, path: Path) -> Artifact:
    return Artifact(
        path=path.relative_to(root).as_posix(),
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )


def event(action: str, test: str | None = None, **fields: object) -> bytes:
    value = {"Action": action, "Package": PACKAGE, **fields}
    if test is not None:
        value["Test"] = test
    return json.dumps(value).encode() + b"\n"


@pytest.mark.parametrize(
    ("lines", "code", "status"),
    [
        (
            [
                event("run", "TestBehavior"),
                event("pass", "TestBehavior"),
                event("pass"),
            ],
            0,
            "passed",
        ),
        ([event("pass")], 0, "failed"),
        (
            [event("run", "TestOther"), event("pass", "TestOther"), event("pass")],
            0,
            "failed",
        ),
        ([event("pass", "TestBehavior"), event("pass")], 0, "infrastructure_error"),
        (
            [
                event("run", "TestBehavior"),
                event("skip", "TestBehavior"),
                event("pass"),
            ],
            0,
            "failed",
        ),
        (
            [
                event("run", "TestBehavior"),
                event("fail", "TestBehavior"),
                event("fail"),
            ],
            1,
            "failed",
        ),
        (
            [
                event("run", "TestBehavior"),
                event(
                    "output",
                    "TestBehavior",
                    Output="[build failed] is the ordinary assertion text\n",
                ),
                event("fail", "TestBehavior"),
                event("fail"),
            ],
            1,
            "failed",
        ),
        ([f"FAIL\t{PACKAGE} [build failed]\n".encode()], 2, "compile_error"),
        (
            [
                event("build-fail", ImportPath="sample"),
                event("fail", FailedBuild="sample"),
            ],
            1,
            "compile_error",
        ),
        ([], 125, "infrastructure_error"),
        ([event("fail")], 2, "infrastructure_error"),
        ([b"invalid log", event("pass")], 0, "infrastructure_error"),
    ],
)
def test_go_test_events_require_execution_and_success(lines, code, status):
    assert judge_events(lines, code, GROUP).status == status


def test_test_group_requires_the_expected_subtest():
    group = GROUP.model_copy(update={"expected": ("TestBehavior", "TestBehavior/edge")})
    lines = [event("run", "TestBehavior"), event("pass", "TestBehavior"), event("pass")]
    result = judge_events(lines, 0, group)
    assert result.status == "failed"
    assert (result.expected, result.executed, result.passed) == (2, 1, 1)


@pytest.mark.parametrize(
    ("lines", "reason", "complete", "failed_leaves"),
    [
        (
            [
                event("run", "TestBehavior"),
                event("pass", "TestBehavior"),
                event("fail"),
            ],
            "package_failure",
            1,
            0,
        ),
        ([event("run", "TestBehavior"), event("fail")], "invalid_events", 0, 0),
        (
            [
                event("fail", "TestBehavior"),
                event("run", "TestBehavior"),
                event("fail"),
            ],
            "invalid_events",
            0,
            0,
        ),
        (
            [
                event("run", "TestBehavior"),
                event("skip", "TestBehavior"),
                event("fail"),
            ],
            "skipped_tests",
            1,
            0,
        ),
        (
            [
                event("run", "TestBehavior"),
                event("pass", "TestBehavior"),
                event("run", "TestOther"),
                event("fail", "TestOther"),
                event("fail"),
            ],
            "unexpected_tests",
            1,
            0,
        ),
        (
            [
                event("run", "TestBehavior"),
                event("fail", "TestBehavior"),
                event("fail"),
            ],
            "test_failure",
            1,
            1,
        ),
        (
            [
                event("run", "TestBehavior"),
                event("fail", "TestBehavior"),
                event("fail"),
                event("output", Output="late output"),
            ],
            "invalid_events",
            1,
            1,
        ),
    ],
)
def test_negative_calibration_requires_an_actual_expected_leaf_failure(
    lines, reason, complete, failed_leaves
):
    observed = judge_events(lines, 1, GROUP)
    assert (observed.reason, observed.completed, observed.failed_leaves) == (
        reason,
        complete,
        failed_leaves,
    )
    verdict = Verdict("contract_failure", hidden=observed)
    assert matches_calibration(verdict, "wrong") is (reason == "test_failure")


def test_failing_parent_does_not_count_as_a_second_leaf_failure():
    child = "TestBehavior/edge"
    group = GROUP.model_copy(update={"expected": ("TestBehavior", child)})
    result = judge_events(
        [
            event("run", "TestBehavior"),
            event("run", child),
            event("fail", child),
            event("fail", "TestBehavior"),
            event("fail"),
        ],
        1,
        group,
    )
    assert (result.completed, result.failed_leaves, result.reason) == (
        2,
        1,
        "test_failure",
    )


@pytest.mark.parametrize(
    ("parent", "child", "reason", "failed_leaves", "qualifies"),
    [
        ("fail", "pass", "test_failure", 0, False),
        ("pass", "pass", "package_failure", 0, False),
        ("fail", "fail", "test_failure", 1, True),
    ],
    ids=["parent-assertion", "package-exit", "leaf-assertion"],
)
def test_stage_classification_and_negative_control_have_distinct_requirements(
    parent, child, reason, failed_leaves, qualifies
):
    child_name = "TestBehavior/edge"
    group = GROUP.model_copy(update={"expected": ("TestBehavior", child_name)})
    result = judge_events(
        [
            event("run", "TestBehavior"),
            event("run", child_name),
            event(child, child_name),
            event(parent, "TestBehavior"),
            event("fail"),
        ],
        1,
        group,
    )
    assert (result.completed, result.reason, result.failed_leaves) == (
        2,
        reason,
        failed_leaves,
    )
    public_pass = judge_events(
        [event("run", "TestBehavior"), event("pass", "TestBehavior"), event("pass")],
        0,
        FULL,
    )
    public_verdict = score_test_runs(result)
    hidden_verdict = score_test_runs(public_pass, result)
    if reason == "test_failure":
        assert public_verdict.status == "public_failure"
        assert hidden_verdict.status == "contract_failure"
    else:
        assert public_verdict.status == hidden_verdict.status == "infrastructure_error"
    assert matches_calibration(hidden_verdict, "wrong") is qualifies


def make_patch(before: bytes, after: bytes) -> bytes:
    return b"diff --git a/controller.go b/controller.go\n" + b"".join(
        diff_bytes(
            unified_diff,
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            b"a/controller.go",
            b"b/controller.go",
        )
    )


@pytest.mark.parametrize(
    "submission",
    [
        PATCH.replace(b"controller.go", b"controller_test.go"),
        PATCH.replace(b"controller.go", b"go.mod"),
        PATCH.replace(b"controller.go", b"../controller.go"),
        PATCH.replace(
            b"--- a/controller.go",
            b"old mode 100644\nnew mode 100755\n--- a/controller.go",
        ),
        PATCH.replace(b"+++ b/controller.go", b"+++ b/elsewhere.go"),
        PATCH + PATCH,
    ],
)
def test_candidate_cannot_modify_unapproved_paths_or_modes(tmp_path, submission):
    file = tmp_path / GO_FILE
    file.write_bytes(ORIGINAL)
    with pytest.raises(PatchRejected):
        apply_candidate(tmp_path, submission, (GO_FILE,))
    assert file.read_bytes() == ORIGINAL


def test_candidate_can_change_only_regular_preexisting_source(tmp_path):
    file = tmp_path / GO_FILE
    file.write_bytes(ORIGINAL)
    apply_candidate(tmp_path, PATCH, (GO_FILE,))
    assert file.read_bytes() == ORIGINAL.replace(b"= 0", b"= 1")
    previous = file.rename(tmp_path / "other.go")
    file.symlink_to(previous)
    with pytest.raises(PatchRejected):
        apply_candidate(tmp_path, PATCH, (GO_FILE,))


def test_git_apply_preserves_mode_under_private_umask(tmp_path):
    file = tmp_path / GO_FILE
    file.write_bytes(ORIGINAL)
    file.chmod(0o644)
    previous = os.umask(0o077)
    try:
        apply_candidate(tmp_path, PATCH, (GO_FILE,))
    finally:
        os.umask(previous)
    assert S_IMODE(file.stat().st_mode) == 0o644


def test_candidate_cannot_change_build_directives(tmp_path):
    (tmp_path / GO_FILE).write_bytes(ORIGINAL)
    patch = PATCH.replace(b"@@ -1,3 +1,3 @@", b"@@ -1,3 +1,5 @@").replace(
        b" package toy\n", b"+//go:build ignore\n+\n package toy\n"
    )
    with pytest.raises(PatchRejected, match="build or generation directives"):
        apply_candidate(tmp_path, patch, (GO_FILE,))


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (ORIGINAL, BOM_UTF8 + b"//go:build linux\n\n" + ORIGINAL),
        (BOM_UTF8 + b"//go:build linux\n\n" + ORIGINAL, BOM_UTF8 + ORIGINAL),
        (
            BOM_UTF8 + b"//go:build linux\n\n" + ORIGINAL,
            BOM_UTF8 + b"//go:build windows\n\n" + ORIGINAL,
        ),
    ],
)
def test_bom_does_not_hide_changes_to_go_build_constraints(tmp_path, before, after):
    (tmp_path / GO_FILE).write_bytes(before)
    with pytest.raises(PatchRejected, match="build or generation directives"):
        apply_candidate(tmp_path, make_patch(before, after), (GO_FILE,))


def test_content_patch_keeps_bom_and_build_constraint(tmp_path):
    file = tmp_path / GO_FILE
    before = BOM_UTF8 + b"//go:build linux\n\n" + ORIGINAL
    after = before.replace(b"= 0", b"= 1")
    file.write_bytes(before)
    apply_candidate(tmp_path, make_patch(before, after), (GO_FILE,))
    assert file.read_bytes() == after


@pytest.mark.parametrize("bom", [b"", BOM_UTF8], ids=["plain", "bom"])
@pytest.mark.parametrize(
    ("gap", "separator"),
    [
        (b"", b" "),
        (b" ", b" "),
        (b" \t", b"\t"),
        (b"\v\f", b"\f"),
        (b"\xc2\xa0", b"\xe2\x80\x83"),
    ],
    ids=["compact", "space", "tab", "other-ascii-space", "unicode-space"],
)
def test_legacy_build_constraint_requires_preserving_the_directive(
    tmp_path, bom, gap, separator
):
    file = tmp_path / GO_FILE
    directive = b"//" + gap + b"+build" + separator
    plain = bom + ORIGINAL
    guarded = bom + directive + b"linux\n\n" + ORIGINAL
    changed = bom + directive + b"windows\n\n" + ORIGINAL
    for before, after in ((plain, guarded), (guarded, plain), (guarded, changed)):
        file.write_bytes(before)
        with pytest.raises(PatchRejected, match="build or generation directives"):
            apply_candidate(tmp_path, make_patch(before, after), (GO_FILE,))

    file.write_bytes(guarded)
    implementation_change = guarded.replace(b"= 0", b"= 1")
    apply_candidate(tmp_path, make_patch(guarded, implementation_change), (GO_FILE,))
    assert file.read_bytes() == implementation_change


@pytest.mark.parametrize("bom", [b"", BOM_UTF8], ids=["plain", "bom"])
def test_legacy_build_constraint_requires_preserving_header_attachment(tmp_path, bom):
    file = tmp_path / GO_FILE
    guarded = bom + b"//+build linux\n\n" + ORIGINAL
    detached = bom + b"//+build linux\n" + ORIGINAL
    for before, after in ((guarded, detached), (detached, guarded)):
        file.write_bytes(before)
        with pytest.raises(PatchRejected, match="build or generation directives"):
            apply_candidate(tmp_path, make_patch(before, after), (GO_FILE,))


def test_empty_legacy_directive_and_similar_ordinary_comment(tmp_path):
    file = tmp_path / GO_FILE
    guarded = b"//+build\n\n" + ORIGINAL
    file.write_bytes(guarded)
    with pytest.raises(PatchRejected, match="build or generation directives"):
        apply_candidate(tmp_path, make_patch(guarded, ORIGINAL), (GO_FILE,))

    plain = b"// +build: ordinary comment\n\n" + ORIGINAL
    revised = plain.replace(b"ordinary", b"edited")
    file.write_bytes(plain)
    apply_candidate(tmp_path, make_patch(plain, revised), (GO_FILE,))
    assert file.read_bytes() == revised


def test_read_patch_accepts_empty_regular_file_and_rejects_link_and_oversize(tmp_path):
    candidate = tmp_path / "candidate.patch"
    candidate.touch()
    assert read_patch(candidate) == b""
    link = tmp_path / "link.patch"
    link.symlink_to(candidate)
    with pytest.raises(PatchRejected, match="could not open"):
        read_patch(link)
    with candidate.open("wb") as handle:
        handle.truncate(1024 * 1024 + 1)
    with pytest.raises(PatchRejected, match="bounded regular file"):
        read_patch(candidate)


def test_deterministic_snapshot_and_standalone_git(tmp_path):
    original = tmp_path / "pinned"
    original.mkdir()
    (original / GO_FILE).write_bytes(ORIGINAL)
    (original / "local-link").symlink_to(GO_FILE)
    a = tmp_path / "a.tar.gz"
    b = tmp_path / "b.tar.gz"
    pack_snapshot(original, (GO_FILE, "local-link"), {}, a)
    pack_snapshot(original, ("local-link", GO_FILE), {}, b)
    assert artifact(tmp_path, a).sha256 == artifact(tmp_path, b).sha256
    exported = tmp_path / "exported"
    unpack_snapshot(a, exported)
    assert (exported / "local-link").read_bytes() == ORIGINAL
    assert not (exported / ".git").exists()
    make_solver_commit(exported)
    assert (
        subprocess.check_output(["git", "-C", exported, "rev-list", "--count", "HEAD"])
        == b"1\n"
    )
    assert not subprocess.check_output(["git", "-C", exported, "remote"])
    assert not (exported / ".git/objects/info/alternates").exists()
    assert (
        subprocess.check_output(["git", "-C", exported, "config", "--get", "gc.auto"])
        == b"0\n"
    )
    rebuilt = tmp_path / "rebuilt"
    unpack_snapshot(b, rebuilt)
    make_solver_commit(rebuilt)
    assert subprocess.check_output(
        ["git", "-C", exported, "rev-parse", "HEAD"]
    ) == subprocess.check_output(["git", "-C", rebuilt, "rev-parse", "HEAD"])


@pytest.mark.parametrize(
    "entry", ["../outside", ".git/config", "source-link", "linked/file.go"]
)
def test_untrusted_snapshot_entries_are_rejected(tmp_path, entry):
    source = tmp_path / "untrusted.tar.gz"
    with tarfile.open(source, "w:gz") as archive:
        if entry.startswith("linked/"):
            member = tarfile.TarInfo("linked")
            member.type = tarfile.SYMTYPE
            member.linkname = "existing"
            archive.addfile(member)
        member = tarfile.TarInfo(entry)
        if entry == "source-link":
            member.type = tarfile.SYMTYPE
            member.linkname = "../outside"
            archive.addfile(member)
        else:
            member.size = 3
            archive.addfile(member, io.BytesIO(b"txt"))
    with pytest.raises(ValueError):
        unpack_snapshot(source, tmp_path / "extract")
    assert not (tmp_path / "outside").exists()


def fake_case(root: Path, content: bytes = ORIGINAL) -> Case:
    input_tree = root / "input"
    input_tree.mkdir()
    (input_tree / GO_FILE).write_bytes(content)
    packed = root / "snapshot.tar.gz"
    pack_snapshot(input_tree, (GO_FILE,), {}, packed)
    file = root / "private.go"
    file.write_text("package toy\n", encoding="utf-8")
    design = root / "private.md"
    design.write_text("# Synthetic specification\n", encoding="utf-8")
    metadata = root / "private.yaml"
    metadata.write_text("status: implemented\n", encoding="utf-8")
    return Case(
        id="Q91",
        category="C",
        toolchain=TOOLCHAIN,
        snapshot=artifact(root, packed),
        prompt=artifact(root, file),
        provenance=artifact(root, file),
        evidence_files=(artifact(root, design), artifact(root, metadata)),
        reference_patch=artifact(root, file),
        wrong_patch=artifact(root, file),
        allowed=(GO_FILE,),
        public=FULL,
        hidden=GROUP,
        hidden_files=({"destination": HIDDEN, "artifact": artifact(root, file)},),
    )


@pytest.mark.parametrize("public_pass", [False, True])
def test_judge_uses_fresh_source_and_injects_hidden_after_public(
    tmp_path, monkeypatch, public_pass
):
    case = fake_case(tmp_path)
    saw_hidden = []

    def execute(toolchain, source, cache, group, log):
        assert (source / GO_FILE).read_bytes() == ORIGINAL.replace(b"= 0", b"= 1")
        saw_hidden.append((source / HIDDEN).exists())
        return GroupResult("passed" if public_pass else "failed", expected=1)

    monkeypatch.setattr(oracle, "run_tests", execute)
    verdict = oracle.evaluate(
        tmp_path, case, PATCH, tmp_path / "cache", tmp_path / "logs"
    )
    assert verdict.status == ("passed" if public_pass else "public_failure")
    assert saw_hidden == ([False, True] if public_pass else [False])
    assert not list(tmp_path.glob("strata-judge-*"))
    case.snapshot.verified(tmp_path)


def test_full_public_package_catches_regression_in_adjacent_function(
    tmp_path, monkeypatch
):
    before = ORIGINAL + b"\nfunc neighbor() int { return 7 }\n"
    after = before.replace(b"= 0", b"= 1").replace(b"return 7", b"return 6")
    public = FULL.model_copy(update={"expected": ("TestBehavior", "TestNeighbor")})
    case = fake_case(tmp_path, before).model_copy(update={"public": public})
    stages = []

    def execute(toolchain, source, cache, entrypoint, command, log):
        stages.append(log.stem)
        assert "-run" not in command
        assert command[-1] == PACKAGE
        content = (source / GO_FILE).read_bytes()
        assert b"decision = 1" in content
        assert not (source / HIDDEN).exists()
        neighbor = "pass" if b"return 7" in content else "fail"
        log.write_bytes(
            b"".join(
                [
                    event("run", "TestBehavior"),
                    event("pass", "TestBehavior"),
                    event("run", "TestNeighbor"),
                    event(neighbor, "TestNeighbor"),
                    event(neighbor),
                ]
            )
        )
        log.with_suffix(".stderr").touch()
        argv = container_command(
            toolchain, source, cache, "fixture", entrypoint, command
        )
        return ContainerRun(command=tuple(argv), returncode=int(neighbor == "fail"))

    monkeypatch.setattr(judge, "run_container", execute)
    verdict = oracle.evaluate(
        tmp_path, case, make_patch(before, after), tmp_path / "cache", tmp_path / "logs"
    )
    assert verdict.status == "public_failure"
    assert verdict.public is not None and verdict.public.failed_leaves == 1
    assert verdict.hidden is None and stages == ["public"]


def test_candidate_stages_receive_independent_copies_of_trusted_cache(
    tmp_path, monkeypatch
):
    case = fake_case(tmp_path)
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "marker").write_bytes(b"trusted")
    stages = []

    def execute(toolchain, source, cache, group, log):
        assert (cache / "marker").read_bytes() == b"trusted"
        (cache / "marker").write_bytes(b"candidate")
        stages.append(cache.name)
        return GroupResult("passed", expected=1)

    monkeypatch.setattr(oracle, "run_tests", execute)
    result = oracle.evaluate(
        tmp_path, case, PATCH, tmp_path / "used", tmp_path / "logs", seed=seed
    )
    assert result.status == "passed"
    assert stages == ["public", "hidden"]
    assert (seed / "marker").read_bytes() == b"trusted"


def test_solver_export_contains_source_and_prompt_only(tmp_path):
    bank = tmp_path / "bank"
    bank.mkdir()
    case = fake_case(bank)
    output = tmp_path / "solver"
    oracle._export(bank, case, output)
    assert {file.name for file in output.iterdir()} == {"source", "task.md"}
    assert {file.name for file in (output / "source").iterdir()} == {GO_FILE, ".git"}
    assert not (output / "source" / ".git/objects/info/alternates").exists()


def test_docker_uses_immutable_image_and_separate_caches(tmp_path):
    source = tmp_path / "source"
    cache = tmp_path / "judge" / TOOLCHAIN.cache_path
    argv = container_command(TOOLCHAIN, source, cache, "temporary", "go", ["version"])
    assert "--network=none" in argv and "--pull=never" in argv and "--read-only" in argv
    assert argv[-2:] == [TOOLCHAIN.image, "version"]
    mounting = [
        argv[index + 1] for index, value in enumerate(argv) if value == "--mount"
    ]
    assert mounting == [
        f"type=bind,source={source},target=/workspace,readonly",
        f"type=bind,source={cache / 'go-build'},target=/gocache",
        f"type=bind,source={cache / 'go-mod'},target=/gomodcache",
    ]


def test_sealed_artifact_detects_changed_bytes(tmp_path):
    file = tmp_path / "input"
    file.write_bytes(b"before")
    sealed = artifact(tmp_path, file)
    file.write_bytes(b"after")
    with pytest.raises(ValueError, match="digest"):
        sealed.verified(tmp_path)


def fixture_bank(root: Path) -> Bank:
    root.mkdir(mode=0o700)
    case = fake_case(root)
    reference = root / "reference.diff"
    wrong = root / "wrong.diff"
    reference.write_bytes(PATCH)
    wrong.write_bytes(PATCH.replace(b"+const decision = 1", b"+const decision = 2"))
    bank = Bank(
        version=2,
        cases=tuple(
            case.model_copy(
                update={
                    "id": f"Q{index}",
                    "category": category,
                    "reference_patch": artifact(root, reference),
                    "wrong_patch": artifact(root, wrong),
                }
            )
            for index, category in enumerate(("A", "B", "C"), start=91)
        ),
    )
    (root / "bank.json").write_text(bank.model_dump_json(), encoding="utf-8")
    return bank


def test_fifo_rejected_quickly_and_next_cli_job_acquires_bank_lock(tmp_path):
    bank = tmp_path / "bank"
    fixture_bank(bank)
    queue = tmp_path / "no-writer.patch"
    os.mkfifo(queue)
    cli = [sys.executable, "-m", "eval.oracle", "--bank", bank]
    response = subprocess.run(
        [*cli, "judge", "Q91", queue],
        text=True,
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert response.returncode == 1
    result = json.loads(response.stdout)
    assert result["status"] == "patch_rejected"
    verified = subprocess.run(
        [*cli, "verify"], text=True, capture_output=True, timeout=5, check=True
    )
    assert json.loads(verified.stdout) == {"verified_cases": 3}
    receipt = audit_receipt(bank, result["receipt"], result["receipt_sha256"])
    assert receipt.trials[0].patch is None


def fake_test_process(toolchain, source, cache, entrypoint, command, log):
    hidden = (source / HIDDEN).exists()
    assert ("-run" in command) == hidden
    after = (source / GO_FILE).read_bytes()
    terminal = "fail" if hidden and b"decision = 1" not in after else "pass"
    log.write_bytes(
        b"".join(
            [
                event("run", "TestBehavior"),
                event(terminal, "TestBehavior"),
                event(terminal),
            ]
        )
    )
    log.with_suffix(".stderr").write_bytes(b"fixture stderr\n")
    argv = container_command(toolchain, source, cache, "fixture", entrypoint, command)
    return ContainerRun(command=tuple(argv), returncode=int(terminal == "fail"))


def run_cli(bank: Path, *args: str) -> int:
    mask = os.umask(0o077)
    try:
        return oracle.main(["--bank", str(bank), *args])
    finally:
        os.umask(mask)


def test_receipts_bind_patch_bytes_even_if_path_and_active_manifest_change(
    tmp_path, monkeypatch, capsys
):
    bank = tmp_path / "bank"
    fixture_bank(bank)
    monkeypatch.setattr(judge, "run_container", fake_test_process)
    candidate = tmp_path / "candidate.patch"
    first_bytes = PATCH
    second_bytes = PATCH.replace(b"+const decision = 1", b"+const decision = 2")
    rows = []
    for data, code in ((first_bytes, 0), (second_bytes, 1)):
        candidate.write_bytes(data)
        assert run_cli(bank, "judge", "Q91", str(candidate)) == code
        rows.append(json.loads(capsys.readouterr().out))

    (bank / "bank.json").unlink()
    for row, actual in zip(rows, (first_bytes, second_bytes), strict=True):
        receipt = audit_receipt(bank, row["receipt"], row["receipt_sha256"])
        (trial,) = receipt.trials
        assert trial.patch is not None
        output = bank / "results" / row["receipt"] / trial.key.directory
        assert trial.patch.verified(output).read_bytes() == actual
        assert trial.patch.sha256 == hashlib.sha256(actual).hexdigest()
    assert rows[0]["status"] == "passed" and rows[1]["status"] == "contract_failure"


@pytest.mark.parametrize("filename", ["public.jsonl", "public.stderr", "patch.diff"])
def test_audit_refuses_replaced_run_attachments(
    tmp_path, monkeypatch, capsys, filename
):
    bank = tmp_path / "bank"
    fixture_bank(bank)
    monkeypatch.setattr(judge, "run_container", fake_test_process)
    candidate = tmp_path / "candidate.patch"
    candidate.write_bytes(PATCH)
    assert run_cli(bank, "judge", "Q91", str(candidate)) == 0
    row = json.loads(capsys.readouterr().out)
    receipt = audit_receipt(bank, row["receipt"], row["receipt_sha256"])
    (trial,) = receipt.trials
    changed = bank / "results" / row["receipt"] / trial.key.directory / filename
    changed.write_bytes(changed.read_bytes() + b"replaced\n")
    with pytest.raises(ValueError, match="artifact digest"):
        audit_receipt(bank, row["receipt"], row["receipt_sha256"])


def test_audit_refuses_repeated_trial_in_place_of_required_variant(
    tmp_path, monkeypatch, capsys
):
    bank = tmp_path / "bank"
    fixture_bank(bank)
    monkeypatch.setattr(judge, "run_container", fake_test_process)
    assert run_cli(bank, "calibrate", "--case", "Q91") == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [row["variant"] for row in lines[:-1]] == [
        "baseline",
        "wrong",
        "reference",
        "reference",
    ]
    summary = lines[-1]
    audit_receipt(bank, summary["receipt"], summary["receipt_sha256"])
    receipt_file = bank / "results" / summary["receipt"] / "receipt.json"
    receipt = json.loads(receipt_file.read_bytes())
    receipt["trials"][1] = receipt["trials"][0]
    receipt_file.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ValueError, match="receipt digest"):
        audit_receipt(bank, summary["receipt"], summary["receipt_sha256"])
    with pytest.raises(ValueError, match="exact run plan"):
        audit_receipt(bank, summary["receipt"])
