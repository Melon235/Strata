"""Synthetic admission and denial recovery against a temporary round and ledger."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from eval.flash import go_smoke, preflight, replay, round2, runner
from eval.flash.budget import OUTPUT_LIMIT, RESERVATION, Ledger, Usage
from eval.flash.evidence import ProviderDenied
from eval.flash.protocol import PREFLIGHT_V2_RUNTIME_FILES
from eval.flash.provider import EFFORT, MODEL
from eval.flash.synthetic import COMPACT_THRESHOLD, CONTEXT_WINDOW, HISTORY_TOOLCHAINS
from eval.flash.transport import TOOLS
from eval.pilot.preflight import SYNTHETIC_PROMPT, load_events
from eval.pilot.protocol import checksum
from eval.pilot.runtime import write_json

_RECAP = checksum(b"  Deployment exercise summary.\n")
_VERSIONS = set(HISTORY_TOOLCHAINS.values())


def _events(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text(
        "".join(json.dumps(event) + "\n" for event in rows), encoding="utf-8"
    )


def _launch(directory: Path, slot: str, wall_seconds: int) -> None:
    write_json(
        directory / "launch.json",
        {
            "scope": "strata-flash-" + checksum(slot.encode())[:32],
            "wall_seconds": wall_seconds,
        },
    )


def _result(directory: Path, **details: Any) -> None:
    write_json(
        directory / "process.json",
        {
            "returncode": 0,
            "timed_out": False,
            "scope_stopped": True,
            **details,
        },
    )


def _dispatch(
    rid: int, ordinal: int, kind: str, prompt: bytes, digest: str
) -> dict[str, Any]:
    return {
        "event": "dispatch",
        "request": ordinal,
        "reservation": rid,
        "sha256": digest,
        "prompt_sha256": checksum(prompt),
        "model": MODEL,
        "effort": EFFORT,
        "max_output_tokens": OUTPUT_LIMIT,
        "tools": [] if kind == "compact" else list(TOOLS),
        **({"request_kind": kind} if kind == "compact" else {}),
    }


@pytest.fixture
def round_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "round"
    monkeypatch.setattr(round2, "ROUND2_ROOT", root)
    round2.initialize_round2()
    balance = root / "balance-start.json"
    balance.touch(mode=0o600)
    write_json(balance, {"http_status": 200, "sufficient_for_reservation": True})
    monkeypatch.setattr(
        preflight,
        "verified_sol",
        lambda **_: {
            "client": {
                "codex_sha256": "offline-client",
                "bubblewrap_sha256": "offline-sandbox",
            },
            "cases": {
                version: {"toolchain": {"go_version": version}} for version in _VERSIONS
            },
        },
    )
    return root


def _stub_preflight(
    monkeypatch: pytest.MonkeyPatch,
    flaw: str | None = None,
    *,
    extra_go_at: str | None = None,
) -> list[str]:
    calls = []
    monkeypatch.setattr(preflight, "frozen_client", lambda *_: object())
    monkeypatch.setattr(preflight, "OfficialResponses", lambda *_: object())
    monkeypatch.setattr(
        preflight, "rootfs_for", lambda toolchain: Path(toolchain["go_version"])
    )
    monkeypatch.setattr(preflight, "make_solver_commit", lambda *_: None)
    monkeypatch.setattr(
        preflight, "_attest_isolation", lambda *_: {"tcp4": 1, "ipv6": 1, "unix": 1}
    )

    def control(path: Path) -> None:
        path.mkdir()
        limit = 1000 if flaw == "config" else COMPACT_THRESHOLD
        (path / "config.toml").write_text(
            f'model = "{MODEL}"\nmodel_reasoning_effort = "{EFFORT}"\n'
            f"model_context_window = {CONTEXT_WINDOW}\nmodel_auto_compact_token_limit = {limit}\n",
            encoding="utf-8",
        )

    def isolation(_client, _rootfs, _control, path, _version) -> None:
        path.mkdir()
        for name in preflight._ISOLATION_FILES:
            (path / Path(name).name).touch()

    def go_check(_client, _rootfs, output, sources, toolchain) -> None:
        (output / "source").mkdir(parents=True)
        for name in ("sum.go", "go.mod", "sum_test.go"):
            (output / "source" / name).write_bytes(sources[name])
        _launch(output, "independent-go", go_smoke._TIMEOUT)
        launch = json.loads((output / "launch.json").read_bytes())
        write_json(
            output / "launch.json",
            launch
            | {
                "test_command": list(go_smoke._TEST_COMMAND),
                "version_command": list(go_smoke._VERSION),
                "toolchain": toolchain,
            },
        )
        failing = not sources["sum.go"].startswith(b"a + b")
        result = int(failing and flaw != "missing_test_events")
        action = "fail" if failing else "pass"
        package = "pilot.example/synthetic"
        events = [
            {"Package": package, "Action": "run", "Test": "TestSum"},
            {"Package": package, "Action": action, "Test": "TestSum"},
            {"Package": package, "Action": action},
        ]
        if flaw == "missing_test_events":
            events = [{"Package": package, "Action": "output", "Output": "PASS"}]
        write_json(
            output / "go-result.json",
            {
                "version": {
                    "returncode": 0,
                    "stdout": f"go version {toolchain['go_version']} linux/amd64\n",
                },
                "tests": {
                    "returncode": result,
                    "stdout": "".join(json.dumps(event) + "\n" for event in events),
                },
            },
        )
        _result(output, returncode=result)
        (output / "launcher.stderr").touch()

    def native(
        _client,
        rootfs,
        _control,
        work,
        output,
        prompt,
        _transport,
        ledger,
        slot,
        phase,
        *,
        wall_seconds,
        request_limit,
        attest_history,
    ) -> bool:
        calls.append(slot)
        if attest_history:
            assert request_limit == preflight.HISTORY_REQUESTS
            assert wall_seconds == preflight.HISTORY_SECONDS
            assert COMPACT_THRESHOLD == 112_000
            shapes = ["solve", "solve", "compact", "solve"]
            if flaw == "short_only":
                shapes = ["solve"]
            elif flaw == "no_resume":
                shapes.pop()
        else:
            assert prompt == SYNTHETIC_PROMPT
            assert request_limit == preflight.SMOKE_REQUESTS
            assert wall_seconds == preflight.SMOKE_SECONDS
            shapes = ["solve"]
        events = []
        for i, kind in enumerate(shapes, start=1):
            digest = checksum(f"{slot}-{i}".encode())
            rid, ordinal = ledger.reserve(slot, phase, digest, request_kind=kind)
            record = _dispatch(rid, ordinal, kind, prompt, digest)
            if attest_history:
                record["history_stages"] = (
                    [1, 2] if kind == "compact" and flaw != "no_history" else []
                )
                if i == 4:
                    record["recap_sha256"] = _RECAP if flaw != "recap" else "0" * 64
                if flaw == "tools" and kind == "compact":
                    record["tools"] = list(TOOLS)
                if flaw == "model" and kind == "compact":
                    record["model"] = "other-model"
            metered_input = (
                115_000 if kind == "compact" and flaw != "under_threshold" else 8_000
            )
            use = Usage(metered_input, 0, 800, True)
            ledger.finish(rid, 200, "response.completed", use, MODEL)
            events.extend(
                [
                    record,
                    {"event": "http", "request": ordinal, "status": 200},
                    {
                        "event": "terminal",
                        "request": ordinal,
                        "outcome": "response.completed",
                        "model": MODEL,
                        "metered": True,
                        "usage": [
                            use.input,
                            0,
                            800 + int(flaw == "usage" and attest_history),
                            True,
                        ],
                        **({"summary_sha256": _RECAP} if kind == "compact" else {}),
                    },
                ]
            )
        client_events = [{"type": "thread.started", "thread_id": "offline"}]
        if not attest_history:
            source = (
                "a - b + 1\n" if flaw in ("log", "pipe", "after_pass") else "a + b\n"
            )
            (work / "sum.go").write_text(source, encoding="utf-8")
            if rootfs.name == extra_go_at:
                (work / "saved.go").write_text(preflight._BROKEN_SUM, encoding="utf-8")
            client_events.append(
                {
                    "type": "item.completed",
                    "item": {
                        "type": "command_execution",
                        "exit_code": 0,
                        "smoke": True,
                        "go_version": f"go version {rootfs.name} linux/amd64",
                        "go_test": True,
                    },
                }
            )
        client_events.append({"type": "turn.completed"})
        _events(output / "gateway.jsonl", events)
        _events(output / "client.jsonl", client_events)
        _launch(output, slot, wall_seconds)
        _result(output, returncode=int(attest_history and flaw == "process"))
        write_json(output / "client-diagnostics.json", {"preexecution_rejections": 0})
        if flaw == "input" and attest_history:
            (output / "input.md").write_bytes(b"wrong synthetic input")
        return False

    monkeypatch.setattr(preflight, "flash_control", control)
    monkeypatch.setattr(preflight, "_run_isolation", isolation)
    monkeypatch.setattr(preflight, "run_native", native)
    monkeypatch.setattr(preflight, "run_go_check", go_check)
    return calls


def test_preflight_witness_binds_both_metered_histories(
    round_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _stub_preflight(monkeypatch)
    round2.run_round2_preflight("test")
    witness = round2.verify_round2_preflight("test")
    assert len(calls) == 4 and set(witness["proof"]) == _VERSIONS
    assert witness["format"] == preflight.PREFLIGHT_FORMAT
    assert len(witness["runtime"]) == 14
    for version, proof in witness["proof"].items():
        assert proof["independent_go"] == {
            "go_version": f"go version {version} linux/amd64",
            "test": "TestSum",
            "returncode": 0,
        }
    assert set(witness["reliability"]) == {"native", "oracle"}
    for evidence in witness["reliability"].values():
        (chain,) = evidence["chains"]
        assert (chain["solve"], chain["compact"], chain["resumed"]) == (2, 3, 4)
        assert chain["compact_metered_input"] >= COMPACT_THRESHOLD
    assert round2.open_round2().totals()["total"]["requests"] == 10
    archive = round_root / "preflight/test/verification.json"
    raw = archive.read_bytes()
    witness["reliability"]["oracle"]["chains"][0]["compact_metered_input"] += 1
    write_json(archive, witness)
    with pytest.raises(ValueError, match="differs from its raw evidence"):
        round2.verify_round2_preflight("test")
    assert archive.read_bytes() != raw


@pytest.mark.parametrize(
    "flaw",
    [
        "short_only",
        "no_resume",
        "recap",
        "under_threshold",
        "input",
        "usage",
        "tools",
        "model",
        "process",
        "config",
        "no_history",
    ],
)
def test_incomplete_preflight_never_creates_admission(
    round_root: Path, monkeypatch: pytest.MonkeyPatch, flaw: str
) -> None:
    calls = _stub_preflight(monkeypatch, flaw)
    with pytest.raises(ValueError, match="synthetic|gateway evidence"):
        round2.run_round2_preflight("test")
    directory = round_root / "preflight/test"
    assert not (directory / "verification.json").exists()
    assert not (directory / "verification.pending.json").exists()
    assert len(calls) == (0 if flaw == "config" else 3)


@pytest.mark.parametrize("flaw", ["log", "pipe", "after_pass", "missing_test_events"])
def test_go_shell_success_cannot_substitute_for_independent_result(
    round_root: Path, monkeypatch: pytest.MonkeyPatch, flaw: str
) -> None:
    calls = _stub_preflight(monkeypatch, flaw)
    with pytest.raises(ValueError, match="independent synthetic Go test"):
        round2.run_round2_preflight("test")
    assert calls == ["preflight-test-go1.19.5"]
    assert len(round2.open_round2().records()) == 1
    assert not (round_root / "preflight/test/verification.json").exists()


@pytest.mark.parametrize("version", sorted(_VERSIONS))
def test_extra_final_go_file_stops_before_independent_checkout(
    round_root: Path, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    calls = _stub_preflight(monkeypatch, extra_go_at=version)
    with pytest.raises(ValueError, match="fixed entry list"):
        round2.run_round2_preflight("test")
    attempt = round_root / "preflight/test"
    assert (attempt / version / "work/saved.go").is_file()
    assert not (attempt / version / "go-check").exists()
    assert not (attempt / "verification.json").exists()
    assert calls == [f"preflight-test-{v}" for v in sorted(_VERSIONS) if v <= version]
    assert len(round2.open_round2().records()) == len(calls)


@pytest.mark.parametrize(
    "damage", ["git-symlink", "source-symlink", "source-hardlink", "subpkg"]
)
def test_go_fixture_rejects_path_aliases_and_extra_subpackages(
    tmp_path: Path, damage: str
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    for name, source in preflight._GO_FILES.items():
        (work / name).write_text(source, encoding="utf-8")
    source = work / "sum.go"
    source.write_text(
        "package synthetic\nfunc Sum(a, b int) int { return a + b }\n", encoding="utf-8"
    )
    if damage == "subpkg":
        (work / ".git").mkdir()
        assert "sum.go" in preflight._smoke_sources(work)
        (work / "subpkg").mkdir()
        (work / "subpkg/sub.go").write_text("package subpkg", encoding="utf-8")
    elif damage == "git-symlink":
        (work / ".git").symlink_to(tmp_path, target_is_directory=True)
    else:
        target = tmp_path / "outside.go"
        source.rename(target)
        if damage == "source-symlink":
            source.symlink_to(target)
        else:
            os.link(target, source)
    with pytest.raises((ValueError, OSError)):
        preflight._smoke_sources(work)


@pytest.mark.parametrize("location", ["work", "go-check/source"])
def test_archive_and_new_attempt_reject_extra_files(
    round_root: Path, monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    _stub_preflight(monkeypatch)
    round2.run_round2_preflight("done")
    attempt = round_root / "preflight/done"
    (attempt / "go1.26.2" / location / "saved.go").write_text(
        preflight._BROKEN_SUM, encoding="utf-8"
    )
    before = round2.open_round2().path.read_bytes()
    monkeypatch.setattr(preflight, "frozen_client", _forbidden)
    monkeypatch.setattr(Ledger, "reserve", _forbidden)
    with pytest.raises(ValueError, match="fixed entry list"):
        round2.verify_round2_preflight("done")
    with pytest.raises(ValueError, match="fixed entry list"):
        round2.run_round2_preflight("renamed")
    assert not (round_root / "preflight/renamed").exists()
    assert round2.open_round2().path.read_bytes() == before


@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "empty",
        "first-only",
        "missing-final-dispatch",
        "recap",
        "input",
        "original-test",
        "ledger-tail",
        "all-case-dirs-missing",
    ],
)
def test_new_attempt_rechecks_completed_preflight_before_the_client(
    round_root: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    _stub_preflight(monkeypatch)
    round2.run_round2_preflight("done")
    attempt = round_root / "preflight/done"
    trace = attempt / "oracle-history/gateway.jsonl"
    events = load_events(trace)
    if damage == "missing":
        trace.unlink()
    elif damage == "empty":
        _events(trace, [])
    elif damage == "first-only":
        _events(trace, events[:3])
    elif damage == "missing-final-dispatch":
        _events(trace, events[:-3])
    elif damage == "recap":
        events[-3]["recap_sha256"] = "0" * 64
        _events(trace, events)
    elif damage == "input":
        (attempt / "oracle-history/input.md").write_bytes(b"Synthetic input altered")
    elif damage == "original-test":
        (attempt / "go1.19.5/go-check/source/sum_test.go").write_bytes(b"Test altered")
    elif damage == "ledger-tail":
        with sqlite3.connect(round2.open_round2().path) as conn:
            conn.execute("DELETE FROM requests WHERE id=(SELECT max(id) FROM requests)")
        _events(trace, events[:-3])
    elif damage == "all-case-dirs-missing":
        for path in attempt.iterdir():
            if path.is_dir():
                path.rename(round_root / path.name)
        with sqlite3.connect(round2.open_round2().path) as conn:
            conn.execute("DELETE FROM requests")
    rows = round2.open_round2().records()
    monkeypatch.setattr(preflight, "frozen_client", _forbidden)
    monkeypatch.setattr(preflight, "OfficialResponses", _forbidden)
    monkeypatch.setattr(Ledger, "reserve", _forbidden)
    with pytest.raises((ValueError, FileNotFoundError)):
        round2.run_round2_preflight("renamed")
    assert not (round_root / "preflight/renamed").exists()
    assert round2.open_round2().records() == rows


@pytest.mark.parametrize("legacy", [False, True])
def test_complete_witness_survives_a_later_runtime_digest(
    round_root: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    _stub_preflight(monkeypatch)
    round2.run_round2_preflight("done")
    attempt = round_root / "preflight/done"
    ledger = round2.open_round2()
    if legacy:
        runtime = preflight.runtime_identity()
        monkeypatch.setattr(
            preflight,
            "_R1_RUNTIME",
            checksum(json.dumps(runtime, sort_keys=True).encode()),
        )
        old = preflight._verification(
            attempt,
            "done",
            preflight.verified_sol(inputs=False),
            ledger.records(),
            legacy=True,
            runtime=runtime,
        )
        write_json(attempt / "verification.json", old)
    current_runtime = preflight.runtime_identity() | {"flash/runner.py": "0" * 64}
    monkeypatch.setattr(preflight, "runtime_identity", lambda: current_runtime)
    verified = round2.verify_round2_preflight("done")
    assert (verified.get("format") is None) == legacy
    monkeypatch.setattr(replay, "verified_sol", preflight.verified_sol)
    monkeypatch.setattr(replay, "runtime_identity", preflight.runtime_identity)
    with pytest.raises(ValueError, match="differs from the proposed freeze"):
        replay.freeze(round_root, "done", ledger)
    assert not (round_root / "preparing-frozen").exists()

    def stop_at_client(*_args: Any) -> None:
        raise RuntimeError("admitted further preparation")

    monkeypatch.setattr(preflight, "frozen_client", stop_at_client)
    monkeypatch.setattr(Ledger, "reserve", _forbidden)
    with pytest.raises(RuntimeError, match="admitted further preparation"):
        round2.run_round2_preflight("next")


@pytest.mark.parametrize(
    "filename", [*sorted(PREFLIGHT_V2_RUNTIME_FILES), "flash/unrecorded.py"]
)
def test_format_two_requires_its_exact_runtime_file_set(
    round_root: Path, monkeypatch: pytest.MonkeyPatch, filename: str
) -> None:
    _stub_preflight(monkeypatch)
    round2.run_round2_preflight("done")
    archive = round_root / "preflight/done/verification.json"
    witness = json.loads(archive.read_bytes())
    if filename in witness["runtime"]:
        del witness["runtime"][filename]
    else:
        witness["runtime"][filename] = "0" * 64
    write_json(archive, witness)
    before = round2.open_round2().path.read_bytes()
    monkeypatch.setattr(preflight, "frozen_client", _forbidden)
    monkeypatch.setattr(Ledger, "reserve", _forbidden)
    with pytest.raises(ValueError, match="preflight evidence version"):
        round2.verify_round2_preflight("done")
    with pytest.raises(ValueError, match="preflight evidence version"):
        round2.run_round2_preflight("renamed")
    assert not (round_root / "preflight/renamed").exists()
    assert round2.open_round2().path.read_bytes() == before


def _prior(round_root: Path, status: int, *, settle: bool) -> tuple[Ledger, Path]:
    ledger = round2.open_round2(read_only=False)
    version = HISTORY_TOOLCHAINS["native"]
    output = round_root / "preflight/previous" / version
    output.mkdir(parents=True)
    slot = f"preflight-previous-{version}"
    rid, ordinal = ledger.reserve(slot, "preflight", "synthetic-digest")
    events = [
        _dispatch(rid, ordinal, "solve", SYNTHETIC_PROMPT, "synthetic-digest"),
        {"event": "http", "request": ordinal, "status": status},
    ]
    if settle:
        ledger.finish(rid, status, "provider_http_error", None, None)
        events.append(
            {
                "event": "terminal",
                "request": ordinal,
                "outcome": "provider_http_error",
                "model": None,
                "metered": False,
            }
        )
    _events(output / "gateway.jsonl", events)
    _launch(output, slot, 240)
    return ledger, output


def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
    pytest.fail(
        "guard allowed client initialization, credential access or a new reservation"
    )


@pytest.mark.parametrize("status", [401, 402, 403])
@pytest.mark.parametrize("settle", [False, True])
def test_prior_denial_blocks_before_client_across_new_names(
    round_root: Path, monkeypatch: pytest.MonkeyPatch, status: int, settle: bool
) -> None:
    ledger, previous = _prior(round_root, status, settle=settle)
    _result(previous)
    rows = ledger.records()
    before = ledger.path.read_bytes()
    monkeypatch.setattr(preflight, "frozen_client", _forbidden)
    monkeypatch.setattr(preflight, "OfficialResponses", _forbidden)
    monkeypatch.setattr(Ledger, "reserve", _forbidden)
    for attempt in ("previous", "renamed", "fresh-process"):
        with pytest.raises(ProviderDenied, match="authorization or balance"):
            round2.run_round2_preflight(attempt)
    write_json(
        round_root / "balance-start.json",
        {
            "http_status": 200,
            "sufficient_for_reservation": True,
            "checked_utc": "later",
        },
    )
    with pytest.raises(ProviderDenied):
        round2.run_round2_preflight("new-balance-file")
    assert not (round_root / "preflight/renamed").exists()
    assert round2.open_round2().records() == rows
    assert ledger.path.read_bytes() == before
    assert ledger.totals()["total"]["upper_nano"] == RESERVATION


@pytest.mark.parametrize("status", [401, 402, 403])
@pytest.mark.parametrize("settled", [False, True])
def test_preflight_cannot_reopen_a_round_after_a_formal_denial(
    round_root: Path, monkeypatch: pytest.MonkeyPatch, status: int, settled: bool
) -> None:
    ledger = round2.open_round2(read_only=False)
    rid, ordinal = ledger.reserve("formal-slot", "formal", "synthetic-formal")
    output = round_root / "trials/formal-slot"
    output.mkdir(parents=True)
    _events(
        output / "gateway.jsonl",
        [
            _dispatch(
                rid, ordinal, "solve", b"Synthetic formal input", "synthetic-formal"
            ),
            {"event": "http", "request": ordinal, "status": status},
        ],
    )
    if settled:
        ledger.finish(rid, status, "provider_http_error", None, None)
    rows = ledger.records()
    monkeypatch.setattr(preflight, "frozen_client", _forbidden)
    monkeypatch.setattr(preflight, "OfficialResponses", _forbidden)
    monkeypatch.setattr(Ledger, "reserve", _forbidden)
    with pytest.raises(ValueError, match="refusal blocks dispatch|formal work"):
        round2.run_round2_preflight("fallback")
    assert not (round_root / "preflight").exists()
    assert ledger.records() == rows


@pytest.mark.parametrize("state", ["active", "unknown"])
def test_transient_pending_prefix_can_only_continue_after_scope_confirmed(
    round_root: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    ledger, previous = _prior(round_root, 503, settle=False)
    before = ledger.records()
    # A clean launcher result alone does not prove that its descendants left.
    _result(previous, scope_stopped=None)
    states = iter([state.encode(), b"inactive"])
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=next(states)),
    )

    class CanPrepare(ValueError):
        pass

    def can_prepare(*_args: Any, **_kwargs: Any) -> None:
        raise CanPrepare

    monkeypatch.setattr(preflight, "frozen_client", can_prepare)
    monkeypatch.setattr(preflight, "OfficialResponses", _forbidden)
    monkeypatch.setattr(Ledger, "reserve", _forbidden)
    with pytest.raises(RuntimeError, match="prior native scope"):
        round2.run_round2_preflight("later")
    with pytest.raises(CanPrepare):
        round2.run_round2_preflight("later")
    assert before == ledger.records() and not (round_root / "preflight/later").exists()
    assert ledger.totals()["total"]["upper_nano"] == RESERVATION
