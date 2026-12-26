from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from eval.flash import runner as old_runner
from eval.flash import transport as old
from eval.flash.provider import EFFORT, MODEL
from eval.flash_supplement import native
from eval.pilot.protocol import checksum

TASK = "Synthetic isolated task."


def _call(
    label: str, name: str = "exec_command", **arguments: object
) -> dict[str, Any]:
    return {
        "type": "function_call",
        "id": f"item-{label}",
        "call_id": f"call-{label}",
        "name": name,
        "arguments": json.dumps(arguments or {"cmd": "printf synthetic"}),
    }


def _result(label: str, session: int | None = None) -> dict[str, Any]:
    status = (
        "Process exited with code 0"
        if session is None
        else f"Process running with session ID {session}"
    )
    return {
        "type": "function_call_output",
        "call_id": f"call-{label}",
        "output": f"Chunk ID: 63ad1\nWall time: 1.011 seconds\n{status}\nOutput:\n  synthetic\n\n",
    }


def _edit() -> dict[str, Any]:
    call = _call("edit", "apply_patch")
    del call["arguments"]
    return call | {
        "type": "custom_tool_call",
        "input": "*** Begin Patch\n*** Add File: fixture\n+synthetic\n*** End Patch\n",
    }


def _notice(body: str, label: str = "note") -> dict[str, Any]:
    return {
        "type": "message",
        "role": "developer",
        "id": label,
        "content": [{"type": "input_text", "text": body}],
    }


def _request(*items: dict[str, Any]) -> bytes:
    task = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": TASK}],
    }
    return json.dumps(
        {
            "model": MODEL,
            "reasoning": {"effort": EFFORT},
            "stream": True,
            "store": False,
            "tools": [
                {
                    "name": name,
                    "type": "custom" if name == "apply_patch" else "function",
                }
                for name in old.TOOLS
            ],
            "input": [task, *items],
        }
    ).encode()


def _attest(history: old._History, *items: dict[str, Any]) -> None:
    turn = old._attest_items({}, list(items))
    history.identifiers = history.next_identifiers(turn)
    history.turns.append(turn)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("second_running", [False, True])
def test_known_status_projects_without_touching_results(
    tmp_path: Path, reverse: bool, second_running: bool
) -> None:
    calls = [_call("first"), _call("second")]
    results = [_result("first", 73), _result("second", 81 if second_running else None)]
    if reverse:
        results.reverse()
    numbers = "73 81" if second_running else "73"
    notification = _notice(f"<command_sessions>running {numbers}</command_sessions>")
    history = old._History()
    _attest(history, *calls)
    raw = _request(*calls, *results, notification)
    with pytest.raises(old._HistoryRejected) as refused:
        old._prepare_request(raw, TASK, False, history, None)
    assert refused.value.issue is old._HistoryIssue.ORDER

    trace = tmp_path / "native.jsonl"
    actual = native.NativeProjection(trace).prepare(raw, TASK, False, history, None)
    reference = old._prepare_request(
        _request(*calls, *results), TASK, False, history, None
    )
    assert actual.body == reference.body
    assert (
        actual.replay.results == reference.replay.results
        and actual.replay.tool_results == 2
    )
    assert json.loads(trace.read_bytes()) == {
        "event": "projected",
        "request_kind": "solve",
        "running": 1,
        "completed": 0,
    }


def test_replay_running_and_completed_notices_with_exact_polled_session(
    tmp_path: Path,
) -> None:
    start = _call("start")
    waiting = _result("start", 83)
    running = _notice("<command_sessions>running 83</command_sessions>")
    polling = _call("poll", "write_stdin", session_id=83, chars="")
    ended = _result("poll")
    completion = _notice("<command_sessions>none</command_sessions>", "note-end")
    history = old._History()
    _attest(history, start)
    project = native.NativeProjection(tmp_path / "native.jsonl")
    prepared = project.prepare(
        _request(start, waiting, running), TASK, False, history, None
    )
    history.results = prepared.replay.results
    _attest(history, polling)
    prepared = project.prepare(
        _request(start, waiting, running, polling, ended, completion),
        TASK,
        False,
        history,
        None,
    )
    assert prepared.replay.tool_results == 2
    assert (
        prepared.body
        == old._prepare_request(
            _request(start, waiting, polling, ended), TASK, False, history, None
        ).body
    )

    with pytest.raises(old._HistoryRejected, match="prior_context") as changed:
        project.prepare(
            _request(
                start,
                waiting | {"output": waiting["output"] + "changed"},
                running,
                polling,
                ended,
                completion,
            ),
            TASK,
            False,
            history,
            None,
        )
    assert changed.value.issue is old._HistoryIssue.CONTENT
    assert (
        json.loads(project.log.read_text().splitlines()[-1])["branch"]
        == "content_mismatch"
    )


@pytest.mark.parametrize(
    ("inventory", "category"),
    [
        ("exited; poll to collect 81 73", "exited"),
        ("running 81 | exited; poll to collect 73", "mixed"),
    ],
)
def test_advisory_status_never_collects_unpolled_sessions(
    tmp_path: Path, inventory: str, category: str
) -> None:
    calls = [_call("first"), _call("second")]
    results = [_result("first", 73), _result("second", 81)]
    status = _notice(f"<command_sessions>{inventory}</command_sessions>")
    items = [*calls, *results, status]
    history = old._History()
    _attest(history, *calls)
    project = native.NativeProjection(tmp_path / "native.jsonl")
    prepared = project.prepare(_request(*items), TASK, False, history, None)
    history.results = prepared.replay.results
    assert json.loads(project.log.read_bytes())[category] == 1
    assert (
        prepared.body
        == old._prepare_request(
            _request(*calls, *results), TASK, False, history, None
        ).body
    )

    poll = _call("one", "write_stdin", session_id=73, chars="")
    _attest(history, poll)
    tail = _notice(
        "<command_sessions>exited; poll to collect 81</command_sessions>", "next"
    )
    now = project.prepare(
        _request(*items, poll, _result("one"), tail), TASK, False, history, None
    )
    assert now.replay.tool_results == 3
    _, uncollected, _, verified, _ = native._project(
        [*items, poll, _result("one"), tail], frozenset(), set(), False
    )
    assert uncollected == {81} and verified


@pytest.mark.parametrize(
    ("tool", "payload"),
    [
        ("apply_patch", "Added fixture."),
        ("apply_patch", [{"type": "output_text", "text": "Unable to update fixture."}]),
        ("view_image", [{"type": "input_text", "text": "Fixture image not found."}]),
        ("exec_command", "Failed to create process."),
        ("write_stdin", "Unknown process ID."),
    ],
)
def test_a_paired_text_result_can_precede_notice_without_changing_inventory(
    tmp_path: Path, tool: str, payload: str | list[dict[str, str]]
) -> None:
    history = old._History()
    launch = _call("launch")
    _attest(history, launch)
    call = _edit() if tool == "apply_patch" else _call("read", tool, session_id=123)
    _attest(history, call)
    result_kind = (
        "custom_tool_call_output" if tool == "apply_patch" else "function_call_output"
    )
    output = {"type": result_kind, "call_id": call["call_id"], "output": payload}
    status = _notice("<command_sessions>exited; poll to collect 73</command_sessions>")
    items = [launch, _result("launch", 73), call, output]
    adapter = native.NativeProjection(tmp_path / "trace.jsonl")
    prepared = adapter.prepare(_request(*items, status), TASK, False, history, None)
    reference = old._prepare_request(_request(*items), TASK, False, history, None)
    assert prepared.body == reference.body and prepared.replay == reference.replay
    assert json.loads(adapter.log.read_bytes())["exited"] == 1

    history.results = prepared.replay.results
    poll = _call("poll", "write_stdin", session_id=73, chars="")
    _attest(history, poll)
    reported = _notice("<command_sessions>none</command_sessions>", "collected")
    tail = [poll, _result("poll")]
    finished = adapter.prepare(
        _request(*items, status, *tail, reported), TASK, False, history, None
    )
    assert (
        finished.body
        == old._prepare_request(
            _request(*items, *tail), TASK, False, history, None
        ).body
    )


@pytest.mark.parametrize(
    "fault",
    [
        "wrong-kind",
        "wrong-call-id",
        "wrong-namespace",
        "wrong-tool",
        "duplicate-output",
        "image-block",
        "non-text-value",
        "fake-open",
        "fake-exit",
        "fake-none",
        "unwitnessed-call",
    ],
)
def test_non_session_result_cannot_justify_unpaired_data_or_change_inventory(
    tmp_path: Path, fault: str
) -> None:
    launch, edit = _call("launch"), _edit()
    history = old._History()
    _attest(history, launch)
    if fault != "unwitnessed-call":
        _attest(history, edit)
    result = {
        "type": "custom_tool_call_output",
        "call_id": edit["call_id"],
        "output": "Synthetic fixture.",
    }
    notice = "exited; poll to collect 73"
    if fault == "wrong-kind":
        result["type"] = "function_call_output"
    elif fault == "wrong-call-id":
        result["call_id"] = "fixture-unpaired"
    elif fault == "wrong-namespace":
        edit = edit | {"namespace": "fixture_unapproved"}
    elif fault == "wrong-tool":
        edit = edit | {"name": "fixture_unapproved"}
    elif fault == "image-block":
        result["output"] = [
            {"type": "input_image", "image_url": "data:image/png;base64,AA=="}
        ]
    elif fault == "non-text-value":
        result["output"] = {"unapproved": "fixture"}
    elif fault == "fake-open":
        result["output"] = _result("edit", 81)["output"]
        notice = "running 73 81"
    elif fault == "fake-exit":
        result["output"] = _result("edit")["output"]
        notice = "none"
    elif fault == "fake-none":
        notice = "none"
    items = [launch, _result("launch", 73), edit, result]
    if fault == "duplicate-output":
        items += [result]
    items += [_notice(f"<command_sessions>{notice}</command_sessions>")]
    with pytest.raises(old._RequestRejected):
        native.NativeProjection(tmp_path / "trace.jsonl").prepare(
            _request(*items), TASK, False, history, None
        )


@pytest.mark.parametrize(
    ("inventory", "reason"),
    [
        ("running 73 | exited; poll to collect 73 81", "notice_session_state"),
        ("running 73 73 | exited; poll to collect 81", "notice_session_state"),
        ("running 73 | exited; poll to collect 81 81", "notice_session_state"),
        ("exited; poll to collect 81", "notice_session_state"),
        ("exited; poll to collect 81 93", "notice_session_state"),
        ("running 73|exited; poll to collect 81", "notice_template"),
        ("exited; poll to collect 81 | running 73", "notice_template"),
        ("running 073 | exited; poll to collect 81", "notice_template"),
        ("running 73 | exited; poll to collect 999999999999", "session_identifier"),
    ],
)
def test_mixed_and_exited_notifications_require_exact_disjoint_inventory(
    inventory: str, reason: str
) -> None:
    with pytest.raises(ValueError, match=reason):
        native._Tools({73, 81}, burst=True).approve(
            f"<command_sessions>{inventory}</command_sessions>"
        )


@pytest.mark.parametrize(
    ("fault", "detail"),
    [
        ("different-session", "notice_session_state"),
        ("duplicate-id", "notice_session_state"),
        ("wrong-position", "notice_position"),
        ("duplicate-item", "notice_identity"),
        ("extra-instruction", "notice_template"),
        ("extra-field", "notice_envelope"),
        ("call-identity", "notice_identity"),
        ("missing-result", "notice_position"),
        ("stdout-spoof", "notice_session_state"),
        ("none-without-exit", "notice_session_state"),
    ],
)
def test_unproven_notice_preserves_refusal(
    tmp_path: Path, fault: str, detail: str
) -> None:
    call = _call("first")
    result = _result("first", 73)
    notification = _notice("<command_sessions>running 73</command_sessions>")
    bits = [call, result, notification]
    if fault == "different-session":
        bits[-1] = _notice("<command_sessions>running 83</command_sessions>")
    elif fault == "duplicate-id":
        bits[-1] = _notice("<command_sessions>running 73 73</command_sessions>")
    elif fault == "wrong-position":
        bits = [call, notification, result]
    elif fault == "duplicate-item":
        bits.append(notification)
    elif fault == "extra-instruction":
        bits[-1] = _notice(
            "<command_sessions>running 73</command_sessions> additional words"
        )
    elif fault == "extra-field":
        bits[-1] = notification | {"metadata": {}}
    elif fault == "call-identity":
        bits[-1] = notification | {"id": call["id"]}
    elif fault == "missing-result":
        bits = [call, notification]
    elif fault == "stdout-spoof":
        bits[1] = result | {"output": "Output:\n" + result["output"]}
    else:
        bits[-1] = _notice("<command_sessions>none</command_sessions>")
    history = old._History()
    _attest(history, call)
    path = tmp_path / "native.jsonl"
    with pytest.raises(old._HistoryRejected) as refused:
        native.NativeProjection(path).prepare(
            _request(*bits), TASK, False, history, None
        )
    assert refused.value.issue is old._HistoryIssue.ORDER
    assert json.loads(path.read_bytes()) == {
        "event": "refused",
        "branch": "late_prompt_role",
        "notice": detail,
    }


def test_adapter_does_not_open_scope_on_unverified_epoch(tmp_path: Path) -> None:
    project = native.NativeProjection(tmp_path / "native.jsonl")
    project.prepare(_request(), TASK, True, old._History(), None)
    with pytest.raises(old._HistoryRejected) as refused:
        project.prepare(_request(), TASK, True, old._History(), None)
    assert refused.value.issue is old._HistoryIssue.STREAM_CONFLICT


def test_status_in_prompt_prefix_requires_a_witnessed_compaction(
    tmp_path: Path,
) -> None:
    original = json.loads(_request())
    original["input"][:0] = [
        _notice("Synthetic initial developer message.", "policy"),
        _notice("<command_sessions>running 73</command_sessions>"),
    ]
    raw = json.dumps(original).encode()
    assert old._prepare_request(raw, TASK, True, old._History(), None)
    trace = tmp_path / "native.jsonl"
    with pytest.raises(old._HistoryRejected):
        native.NativeProjection(trace).prepare(raw, TASK, True, old._History(), None)
    assert json.loads(trace.read_bytes()) == {
        "event": "refused",
        "branch": "notice_conflict",
        "notice": "resume_notice_position",
    }


def test_resume_projection_preserves_the_verified_permission_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    permissions = {"type": "input_text", "text": "Synthetic pinned permissions.\n"}
    monkeypatch.setattr(
        native, "_RESUME_PERMISSIONS", checksum(permissions["text"].encode())
    )
    first = _notice("Synthetic original client policy.", "policy")
    status = _notice("<command_sessions>running 73</command_sessions>")
    status["content"].append(permissions)
    user = json.loads(_request())["input"][0]
    items = [first, status, user]
    projected, active, counts, verified, prefix = native._project(
        items, frozenset({73}), set(), True
    )
    assert projected == [first, status | {"content": [permissions]}, user]
    assert active == {73} and counts["running"] == 1 and verified and prefix
    status["content"][1] = permissions | {"text": "Unexpected instruction."}
    with pytest.raises(ValueError, match="resume_permissions"):
        native._project(items, frozenset({73}), set(), True)


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        ("system", "notice_role"),
        ("assistant", "notice_role"),
        ("prefix", "notice_template"),
        ("suffix", "notice_template"),
        ("permissions", "resume_permissions"),
        ("session", "notice_session_state"),
        ("extra-block", "notice_envelope"),
        ("duplicate-item", "resume_notice_position"),
        ("position", "resume_notice_position"),
        ("missing", "resume_notice_position"),
    ],
)
def test_resume_control_slot_must_match_the_fixed_structure(
    monkeypatch: pytest.MonkeyPatch, mutation: str, reason: str
) -> None:
    permissions = {"type": "input_text", "text": "Synthetic pinned permissions.\n"}
    monkeypatch.setattr(
        native, "_RESUME_PERMISSIONS", checksum(permissions["text"].encode())
    )
    first = _notice("Synthetic original client policy.", "policy")
    status = _notice("<command_sessions>exited; poll to collect 73</command_sessions>")
    status["content"].append(permissions)
    user = json.loads(_request())["input"][0]
    items = [first, status, user]
    if mutation in ("system", "assistant"):
        status["role"] = mutation
    elif mutation == "prefix":
        status["content"][0]["text"] = "Unexpected. " + status["content"][0]["text"]
    elif mutation == "suffix":
        status["content"][0]["text"] += " Unexpected."
    elif mutation == "permissions":
        status["content"][1] = permissions | {"text": "Unexpected permissions."}
    elif mutation == "session":
        status["content"][0]["text"] = status["content"][0]["text"].replace("73", "81")
    elif mutation == "extra-block":
        status["content"].append(status["content"][0])
    elif mutation == "duplicate-item":
        items.insert(1, status)
    elif mutation == "position":
        items = [first, user, status]
    else:
        items.remove(status)
    with pytest.raises(ValueError, match=reason):
        native._project(items, frozenset({73}), set(), True)


@pytest.mark.parametrize("project", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("key", ["input", "model", "store", "output", "text"])
def test_duplicate_json_keys_follow_the_frozen_rejection_before_projection(
    tmp_path: Path, project: bool, reverse: bool, key: str
) -> None:
    call = _call("open")
    result = _result("open", 73)
    notice = _notice("<command_sessions>running 73</command_sessions>")
    raw = _request(call, result, *([notice] if project else []))
    values = json.loads(raw)
    if key == "output":
        original = result[key]
    elif key == "text":
        original = notice["content"][0][key] if project else TASK
    else:
        original = values[key]
    other = {"input": [], "model": "synthetic", "store": True}.get(key, "Unexpected.")
    first, second = (other, original) if reverse else (original, other)

    def field(value: object) -> bytes:
        return f"{json.dumps(key)}: {json.dumps(value)}".encode()

    assert field(original) in raw
    malformed = raw.replace(field(original), field(first) + b", " + field(second), 1)
    history = old._History()
    _attest(history, call)
    adapter = native.NativeProjection(tmp_path / "native.jsonl")
    with pytest.raises(old._RequestRejected) as frozen:
        old._prepare_request(malformed, TASK, False, history, None)
    with pytest.raises(old._RequestRejected) as refused:
        adapter.prepare(malformed, TASK, False, history, None)
    assert refused.value.reason == frozen.value.reason == old._RequestReason.JSON
    assert adapter.history is None and not adapter.log.exists()


def test_user_prompt_and_tool_output_can_contain_literal_status_markup(
    tmp_path: Path,
) -> None:
    status = "<command_sessions>none</command_sessions>"
    prompt = f"{TASK} Discuss the literal {status}."
    call = _call("open")
    result = _result("open")
    result["output"] += status
    raw = _request(call, result).replace(TASK.encode(), prompt.encode())
    history = old._History()
    _attest(history, call)
    adapter = native.NativeProjection(tmp_path / "native.jsonl")
    compiled = adapter.prepare(raw, prompt, False, history, None)
    assert compiled.body == old._prepare_request(raw, prompt, False, history, None).body
    assert not adapter.log.exists()


def test_launcher_restores_legacy_hooks_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def raise_once(*_args, **_kwargs):
        assert old._prepare_request is native._prepare_selected
        assert old_runner.flash_gateway is native._gateway_selected
        raise OSError("synthetic launcher")

    monkeypatch.setattr(native, "_RUN", raise_once)
    with pytest.raises(OSError, match="synthetic launcher"):
        native.run_native(
            object(),
            tmp_path,
            tmp_path,
            tmp_path,
            tmp_path,
            b"x",
            object(),
            object(),
            "synthetic",
            "formal",
        )
    assert old._prepare_request is native._PREPARE
    assert old_runner.flash_gateway is native._GATEWAY
