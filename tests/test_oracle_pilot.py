"""Offline regressions for the paired pilot, with no bank or model access."""

from __future__ import annotations

import errno
import json
import subprocess
import tomllib
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from eval.oracle.bank import TestGroup as GoTestGroup
from eval.oracle.judge import judge_events
from eval.oracle.receipt import Verdict
from eval.oracle.receipt import test_verdict as recompute_verdict
from eval.oracle.workspace import make_solver_commit
from eval.pilot import entry, experiment, preflight, protocol
from eval.pilot.experiment import _candidate, _git_output, decision, inspect_turn
from eval.pilot.gateway import (
    exact_first_prompt,
    strip_interactive_namespace,
    validate_request,
)
from eval.pilot.protocol import schedule
from eval.pilot.runtime import EFFORT, MODEL, client_config, write_json

_CASES = ("Q01", "Q02", "Q03", "Q04")
_PROMPT = "Use the local unit tests."


def _request() -> dict[str, object]:
    return {
        "model": MODEL,
        "reasoning": {"effort": EFFORT},
        "stream": True,
        "store": False,
        "tools": [{"type": "function", "name": "exec_command"}],
        "input": [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": _PROMPT}],
            }
        ],
    }


def test_schedule_inverts_each_pair_and_has_no_duplicate_trials() -> None:
    slots = schedule(_CASES)
    assert [slot.order for slot in slots] == list(range(1, 17))
    assert len({(slot.case, slot.round, slot.arm) for slot in slots}) == 16
    for round_number in (1, 2):
        group = [slot for slot in slots if slot.round == round_number]
        assert sum(slot.arm == "native" for slot in group[::2]) == 2
    for case in _CASES:
        first, second = [
            tuple(
                slot.arm for slot in slots if slot.case == case and slot.round == number
            )
            for number in (1, 2)
        ]
        assert first == tuple(reversed(second))


@pytest.mark.parametrize(
    "fields",
    [
        {"previous_response_id": "other"},
        {"model": "different"},
        {"reasoning": {"effort": "low"}},
        {"store": True},
        {"tools": [{"type": "web_search", "name": "web_search"}]},
        {"tools": [{"type": "namespace", "name": "mcp"}]},
    ],
)
def test_gateway_rejects_unsealed_model_session_and_tool_controls(
    fields: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        validate_request(json.dumps({**_request(), **fields}).encode(), MODEL, EFFORT)


def test_gateway_only_removes_headless_ui_and_requires_exact_prompt() -> None:
    data = _request()
    data["tools"] = [
        {"type": "function", "name": "exec_command"},
        {"type": "namespace", "name": "message_user"},
        {"type": "custom", "name": "apply_patch"},
    ]
    filtered, names = validate_request(
        strip_interactive_namespace(json.dumps(data).encode()), MODEL, EFFORT
    )
    assert names == ["apply_patch", "exec_command"]
    assert exact_first_prompt(filtered, _PROMPT)
    assert not exact_first_prompt(filtered, _PROMPT + " Extra hint.")
    filtered["input"].append(
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "A different task"}],
        }
    )
    assert not exact_first_prompt(filtered, _PROMPT)


def test_generated_config_keeps_state_and_relay_outside_shell() -> None:
    config = tomllib.loads(client_config())
    profile = config["permissions"][config["default_permissions"]]
    assert profile["network"]["enabled"] is False
    assert all(
        profile["filesystem"][path] == "deny"
        for path in (":root", "/control", "/relay", "/state")
    )
    assert profile["filesystem"]["/workspace/.git"] == "read"
    assert config["web_search"] == "disabled"
    assert config["agents"]["enabled"] is False
    assert config["features"]["plugins"] is False
    assert config["skills"]["bundled"]["enabled"] is False
    assert config["shell_environment_policy"]["inherit"] == "none"
    assert config["shell_environment_policy"]["set"]["GOPROXY"] == "off"


def test_candidate_capture_records_ignored_files_and_distinguishes_empty(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "main.go").write_text("package pilot\n")
    (work / ".gitignore").write_text("ignored.log\n")
    make_solver_commit(work)
    head = _git_output(work, "rev-parse", "HEAD").strip().decode()
    output = tmp_path / "output"
    output.mkdir()
    assert _candidate(work, output, head)["empty"]
    (work / "ignored.log").write_text("unexpected")
    (work / "main.go").write_text(
        "package pilot\n\nfunc Sum(a, b int) int { return a + b }\n"
    )
    result = _candidate(work, output, head)
    assert result["empty"] is False
    assert result["untracked"] == ["ignored.log"]
    assert result["changed"] == ["main.go"]
    assert b"func Sum(a, b int)" in (output / "candidate.diff").read_bytes()


def test_client_error_does_not_count_as_a_completed_turn(tmp_path: Path) -> None:
    write_json(
        tmp_path / "process.json",
        {"returncode": 1, "timed_out": False, "elapsed_sec": 4.0},
    )
    (tmp_path / "client.jsonl").write_text(
        '{"type":"thread.started","thread_id":"unrelated"}\n{"type":"turn.failed"}\n',
        encoding="utf-8",
    )
    result = inspect_turn(tmp_path, _PROMPT.encode(), ("exec_command",))
    assert result["status"] == "tool_or_environment_error"
    assert result["requests"] == 0


def test_shell_statistics_keep_recovered_rejections_separate(tmp_path: Path) -> None:
    request = json.dumps(_request()).encode()
    (tmp_path / "first-request.json").write_bytes(request)
    write_json(tmp_path / "process.json", {"returncode": 0, "timed_out": False})
    _write_events(
        tmp_path / "gateway.jsonl",
        [
            {
                "event": "dispatch",
                "request": 1,
                "model": MODEL,
                "effort": EFFORT,
                "tools": ["exec_command"],
                "sha256": protocol.checksum(request),
            },
            {"event": "http", "request": 1, "status": 200},
            {"event": "response.completed", "request": 1, "model": MODEL},
        ],
    )
    _write_events(
        tmp_path / "client.jsonl",
        [
            {"type": "thread.started", "thread_id": "synthetic"},
            {
                "type": "item.completed",
                "item": {"type": "command_execution", "exit_code": 1},
            },
            {"type": "item.started", "item": {"type": "command_execution"}},
            {
                "type": "item.completed",
                "item": {"type": "command_execution", "exit_code": 0},
            },
            {"type": "turn.completed", "usage": {}},
        ],
    )
    (tmp_path / "client.stderr").write_text(
        "\x1b[31mERROR\x1b[0m codex_core::tools::router: error=exec_command failed: "
        'CreateProcess { message: "Rejected(synthetic policy)" }\n'
        "ERROR another_component: Rejected(unrelated)\n",
        encoding="utf-8",
    )
    result = inspect_turn(tmp_path, _PROMPT.encode(), ("exec_command",))
    assert result["status"] == "solved"
    assert result["tool_calls"] == 2
    assert experiment.shell_statistics(tmp_path) == {
        "completed_shell_commands": 2,
        "completed_nonzero_exits": 1,
        "preexecution_rejections": 1,
    }


def _write_events(path: Path, events: list[dict[str, object]]) -> None:
    path.write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )


@pytest.mark.parametrize("offline_at", ["before", "after", None])
def test_sandbox_probe_requires_live_loopback_before_and_after(
    offline_at: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class Connection:
        def __init__(self, address: str, port: int, timeout: int) -> None:
            assert (address, port, timeout) == ("127.0.0.1", 8765, 3)

        def request(self, method: str, target: str, body: bytes) -> None:
            assert (method, target, body) == (
                "POST",
                "/v1/responses",
                entry.CONTROL_REQUEST,
            )
            phase = "after" if "shell" in calls else "before"
            calls.append(phase)
            if phase == offline_at:
                raise ConnectionRefusedError(errno.ECONNREFUSED, "no listener")

        def getresponse(self) -> nullcontext[SimpleNamespace]:
            return nullcontext(
                SimpleNamespace(status=200, read=lambda _: entry.CONTROL_RESPONSE)
            )

        def close(self) -> None:
            pass

    def run_shell(command: list[str]) -> int:
        assert command[1:4] == ["sandbox", "--permission-profile", "pilot"]
        calls.append("shell")
        return 0

    monkeypatch.setattr(entry.http.client, "HTTPConnection", Connection)
    monkeypatch.setattr(entry.subprocess, "call", run_shell)
    if offline_at is None:
        assert entry._checked_sandbox_shell() == 0
    else:
        with pytest.raises(ValueError, match="could not reach the local fixture"):
            entry._checked_sandbox_shell()
    assert calls == (
        ["before"] if offline_at == "before" else ["before", "shell", "after"]
    )


@pytest.mark.parametrize(
    "invalid", [None, "no_listener", "probe_exit", "probe_timeout", "no_tcp_probe"]
)
def test_isolation_witness_needs_real_controls_and_a_successful_probe(
    invalid: str | None,
    tmp_path: Path,
) -> None:
    lines = [
        entry.CONTROL_BEFORE,
        f"PILOT_RELAY_BLOCKED tcp4 {errno.ECONNREFUSED}",
        f"PILOT_RELAY_BLOCKED tcp6 {errno.EPERM}",
        f"PILOT_RELAY_BLOCKED unix {errno.ENOENT}",
        "PILOT_SYNTHETIC_ISOLATION_OK",
        "go version go1.19.5 linux/amd64",
        entry.CONTROL_AFTER,
    ]
    if invalid == "no_tcp_probe":
        del lines[1]
    (tmp_path / "client.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if invalid != "no_listener":
        (tmp_path / "local-control.log").write_bytes(b"served synthetic control\n" * 2)
    write_json(
        tmp_path / "process.json",
        {
            "returncode": int(invalid == "probe_exit"),
            "timed_out": invalid == "probe_timeout",
        },
    )
    if invalid is None:
        assert (
            preflight._attest_isolation(tmp_path, "go1.19.5")["tcp4"]
            == errno.ECONNREFUSED
        )
    else:
        with pytest.raises(ValueError):
            preflight._attest_isolation(tmp_path, "go1.19.5")


def test_score_can_authenticate_the_original_solver_revision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "eval/pilot/protocol.py"
    source.parent.mkdir(parents=True)
    source.write_text('"""Frozen synthetic solver."""\n')
    monkeypatch.setattr(protocol, "__file__", str(source))
    make_solver_commit(tmp_path)
    revision = _git_output(tmp_path, "rev-parse", "HEAD").strip().decode()
    frozen = protocol.source_digest()
    source.write_text('"""Later scoring adapter."""\n')
    assert protocol.source_digest(revision) == frozen
    assert protocol.source_digest() != frozen
    with pytest.raises(ValueError, match="full Git SHA"):
        protocol.source_digest("HEAD")


@pytest.mark.parametrize("untracked", [[], ["ignored.log"]])
def test_score_uses_the_frozen_judge_cli(
    untracked: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot = schedule(_CASES)[0]
    output = tmp_path / "trials" / slot.slug
    output.mkdir(parents=True)
    write_json(output / "run.json", {})
    target = tmp_path / "private-copy"
    manifest = "a" * 64
    monkeypatch.setattr(
        experiment,
        "read_protocol",
        lambda *args, **kwargs: {
            "schedule": [asdict(slot)],
            "bank_sha256": manifest,
        },
    )
    monkeypatch.setattr(experiment, "verified_bank", lambda path: (path, None, b""))
    monkeypatch.setattr(experiment, "prepare_judge", lambda *args: target)
    monkeypatch.setattr(
        experiment,
        "_read_run",
        lambda *args: {
            "turn": {"status": "solved"},
            "candidate": {
                "untracked": untracked,
                "empty": False,
                "patch_sha256": "d" * 64,
            },
        },
    )
    monkeypatch.setattr(experiment, "_MIN_FREE", 0)
    verdict = Verdict("patch_rejected" if untracked else "passed")
    expected_patch = output if untracked else output / "candidate.diff"
    expected_returncode = int(bool(untracked))
    monkeypatch.setattr(
        experiment,
        "audit_receipt",
        lambda *args: SimpleNamespace(
            manifest=SimpleNamespace(sha256=manifest),
            plan=SimpleNamespace(case=slot.case, kind="judge"),
            trials=[
                SimpleNamespace(
                    verdict=verdict,
                    patch=None,
                    key=SimpleNamespace(variant="candidate"),
                )
            ],
        ),
    )

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert command[1:] == [
            "-m",
            "eval.oracle",
            "--bank",
            str(target),
            "judge",
            slot.case,
            str(expected_patch),
        ]
        assert kwargs == {"capture_output": True, "check": False}
        receipt = json.dumps(
            {
                "case": slot.case,
                "receipt": "private",
                "receipt_sha256": "b" * 64,
                **asdict(verdict),
            }
        ).encode()
        return subprocess.CompletedProcess(command, expected_returncode, receipt, b"")

    monkeypatch.setattr(experiment.subprocess, "run", run)
    experiment.score(tmp_path, tmp_path, "example")
    linked = json.loads((output / "score.json").read_bytes())
    assert linked["receipt"] == "private"
    assert linked["judge_cli_sha256"] == experiment.sha_file(output / "judge-cli.json")


def test_audit_rejects_exchanging_same_case_same_patch_receipts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slots = [
        slot for slot in schedule(_CASES) if slot.case == "Q01" and slot.arm == "native"
    ]
    manifest = "a" * 64
    patch = protocol.checksum(b"")
    verdict = Verdict("passed")
    monkeypatch.setattr(
        experiment,
        "read_protocol",
        lambda *args, **kwargs: {
            "schedule": [asdict(slot) for slot in slots],
            "bank_sha256": manifest,
            "cases": {"Q01": {"category": "A"}},
        },
    )
    monkeypatch.setattr(
        experiment,
        "_read_run",
        lambda output, *args: {
            "turn": {"status": "solved", "thread": output.name},
            "candidate": {"empty": True, "patch_sha256": patch},
        },
    )
    monkeypatch.setattr(
        experiment,
        "audit_receipt",
        lambda *args: SimpleNamespace(
            manifest=SimpleNamespace(sha256=manifest),
            plan=SimpleNamespace(case="Q01", kind="judge"),
            trials=[
                SimpleNamespace(
                    verdict=verdict,
                    patch=SimpleNamespace(sha256=patch),
                    key=SimpleNamespace(variant="candidate"),
                )
            ],
        ),
    )
    links = []
    for slot, char in zip(slots, "bc", strict=True):
        output = tmp_path / "trials" / slot.slug
        output.mkdir(parents=True)
        write_json(output / "run.json", {"synthetic_round": slot.round})
        link = {"receipt": char * 32, "receipt_sha256": char * 64}
        write_json(
            output / "judge-cli.json", {"case": slot.case, **link, **asdict(verdict)}
        )
        link.update(
            judge_cli_sha256=experiment.sha_file(output / "judge-cli.json"),
            run_sha256=experiment.sha_file(output / "run.json"),
        )
        score = output / "score.json"
        write_json(score, link)
        links.append((score, link))
    assert [r["status"] for r in experiment.audit(tmp_path, "synthetic")["trials"]] == [
        "empty_submission",
        "empty_submission",
    ]
    first, second = links
    for (score, own), (_, other) in ((first, second), (second, first)):
        write_json(
            score,
            {
                **own,
                "receipt": other["receipt"],
                "receipt_sha256": other["receipt_sha256"],
            },
        )
    with pytest.raises(ValueError, match="CLI output does not match"):
        experiment.audit(tmp_path, "synthetic")

    score, own = first
    write_json(second[0], second[1])
    cli = score.with_name("judge-cli.json")
    record = json.loads(cli.read_bytes())
    record["status"] = "contract_failure"
    write_json(cli, record)
    write_json(score, {**own, "judge_cli_sha256": experiment.sha_file(cli)})
    with pytest.raises(
        ValueError, match="verdict does not match the recomputed receipt"
    ):
        experiment.audit(tmp_path, "synthetic")


def _gate_rows() -> list[dict[str, object]]:
    judge = {
        "public": {"status": "passed"},
        "hidden": {
            "status": "failed",
            "reason": "test_failure",
            "failed_leaves": 1,
            "skipped": 0,
            "expected": 2,
            "executed": 2,
            "completed": 2,
        },
    }
    return [
        {
            **asdict(slot),
            "category": "C" if slot.case == "Q04" else "A",
            "status": "passed"
            if slot.arm == "oracle" or slot.case == "Q01"
            else "contract_failure",
            "judge": judge,
        }
        for slot in schedule(_CASES)
    ]


def test_stop_loss_requires_nonempty_real_leaf_failures_and_private_coverage() -> None:
    rows = _gate_rows()
    result = decision(rows)
    assert result["qualifying_cases"] == ["Q02", "Q03", "Q04"]
    assert result["recommend_stage_3"]
    next(row for row in rows if row["case"] == "Q04" and row["arm"] == "native")[
        "status"
    ] = "empty_submission"
    result = decision(rows)
    assert result["arms"]["native"]["empty"] == 1
    assert result["arms"]["native"]["valid"] == 7
    assert not result["recommend_stage_3"]


@pytest.mark.parametrize(
    ("scenario", "status", "leaves"),
    [
        ("parent", "public_failure", 0),
        ("leaf", "public_failure", 1),
        ("package", "infrastructure_error", 0),
        ("missing", "incomplete_evidence", 1),
        ("skipped", "incomplete_evidence", 0),
    ],
)
def test_public_failure_requires_full_evidence_but_not_a_failed_leaf(
    scenario: str,
    status: str,
    leaves: int,
) -> None:
    parent, child = "TestParent", "TestParent/child"
    group = GoTestGroup(
        package="pilot.example/tests", run=None, expected=(parent, child)
    )
    events = [("start", None), ("run", parent)]
    if scenario != "missing":
        child_action = {"leaf": "fail", "skipped": "skip"}.get(scenario, "pass")
        events.extend([("run", child), (child_action, child)])
    events.extend(
        [("pass" if scenario == "package" else "fail", parent), ("fail", None)]
    )
    raw = [
        json.dumps(
            {
                "Action": action,
                "Package": group.package,
                **({"Test": name} if name else {}),
            }
        ).encode()
        for action, name in events
    ]
    public = judge_events(raw, 1, group)
    assert public.failed_leaves == leaves
    verdict = asdict(recompute_verdict(public))
    outcome = experiment._evidence_status(verdict, empty=False)
    assert outcome == status
    rows = _gate_rows()
    row = next(row for row in rows if row["case"] == "Q01" and row["arm"] == "oracle")
    row.update(status=outcome, judge=verdict)
    result = decision(rows)
    valid = status == "public_failure"
    assert result["arms"]["oracle"]["valid"] == (8 if valid else 7)
    assert result["unresolved_runs"] == (0 if valid else 1)
    assert result["recommend_stage_3"] is valid
    if scenario == "parent":
        # The same failed parent gives no qualifying hidden leaf.
        assert (
            experiment._evidence_status(
                {"status": "contract_failure", "hidden": asdict(public)},
                empty=False,
            )
            == "incomplete_evidence"
        )


def test_missing_or_skipped_hidden_events_are_incomplete_evidence() -> None:
    verdict = {
        "status": "contract_failure",
        "hidden": {
            "status": "failed",
            "reason": "missing_tests",
            "failed_leaves": 1,
            "skipped": 0,
            "expected": 2,
            "executed": 1,
            "completed": 1,
        },
    }
    assert experiment._evidence_status(verdict, empty=False) == "incomplete_evidence"
    verdict["hidden"].update(reason="skipped_tests", executed=2, completed=2, skipped=1)
    assert experiment._evidence_status(verdict, empty=False) == "incomplete_evidence"
    verdict["hidden"].update(reason="test_failure", skipped=0)
    assert experiment._evidence_status(verdict, empty=False) == "contract_failure"
    assert experiment._evidence_status(verdict, empty=True) == "empty_submission"
    assert (
        experiment._evidence_status({"status": "infrastructure_error"}, empty=True)
        == "infrastructure_error"
    )
