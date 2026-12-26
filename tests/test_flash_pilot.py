"""Offline charge, transport, and trace regressions for the Flash replay."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from io import BytesIO
from pathlib import Path
from threading import Event, Thread
from types import MethodType, SimpleNamespace

import pytest

from eval.flash import budget
from eval.flash import transport as flash_transport
from eval.flash.budget import (
    CANCELLED_UNSENT,
    CAP,
    OUTPUT_LIMIT,
    POLICY_SHA,
    RESERVATION,
    BudgetExhausted,
    Ledger,
    Usage,
)
from eval.flash.evidence import verify_gateway
from eval.flash.provider import (
    EFFORT,
    HOST,
    MODEL,
    OfficialResponses,
    _DispatchConnection,
)
from eval.flash.runner import sanitize_event
from eval.flash.transport import TOOLS, _Handler, prepare_request
from eval.pilot.protocol import checksum


def test_unknown_charge_survives_restart_and_prevents_over_budget(
    tmp_path: Path,
) -> None:
    path = tmp_path / "replay.sqlite3"
    ledger = Ledger.initialize(path, POLICY_SHA)
    count = CAP // RESERVATION
    for index in range(count):
        ledger.reserve(str(index), "preflight", "request")
    restarted = Ledger(path, POLICY_SHA)
    assert restarted.totals()["total"]["upper_nano"] == count * RESERVATION
    assert restarted.totals()["total"]["unknown"] == count
    with pytest.raises(BudgetExhausted):
        restarted.reserve("new-slot", "formal", "request")
    with pytest.raises(FileExistsError):
        Ledger.initialize(path, POLICY_SHA)
    with pytest.raises(ValueError, match="policy"):
        Ledger(path, "different").reserve("new-slot", "formal", "request")


def test_settlement_releases_only_verified_usage(tmp_path: Path) -> None:
    ledger = Ledger.initialize(tmp_path / "billing.sqlite3", POLICY_SHA)
    measured, _ = ledger.reserve("a", "preflight", "request")
    unknown, _ = ledger.reserve("b", "formal", "request")
    usage = Usage.from_terminal(
        {
            "input_tokens": 1000,
            "output_tokens": 500,
            "total_tokens": 1500,
            "input_tokens_details": {"cached_tokens": 100},
        }
    )
    ledger.finish(measured, 200, "response.completed", usage, MODEL)
    ledger.finish(unknown, 503, "provider_http_error", None, None)
    stats = ledger.totals()["total"]
    assert stats["upper_nano"] == RESERVATION + 5_804_000
    assert stats["unknown"] == stats["measured"] == 1
    with pytest.raises(ValueError, match="already finalized"):
        ledger.finish(measured, 200, "response.completed", usage, MODEL)


def test_exact_cap_is_allowed_and_frozen_request_count_is_enforced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(budget, "CAP", RESERVATION)
    monkeypatch.setattr(budget, "REQUEST_LIMIT", 1)
    ledger = Ledger.initialize(tmp_path / "billing.sqlite3", POLICY_SHA)
    record, _ = ledger.reserve("one", "formal", "first")
    ledger.finish(record, 200, "response.completed", Usage(10, 0, 5, False), MODEL)
    with pytest.raises(BudgetExhausted, match="request limit"):
        ledger.reserve("one", "formal", "second")
    with pytest.raises(BudgetExhausted, match="exceed"):
        ledger.reserve("another", "formal", "second")


@pytest.mark.parametrize(
    "data",
    [
        {"input_tokens": 5, "output_tokens": 6, "total_tokens": 10},
        {"input_tokens": True, "output_tokens": 6, "total_tokens": 7},
        {"input_tokens": 4, "output_tokens": 16_385, "total_tokens": 16_389},
        {
            "input_tokens": 4,
            "output_tokens": 6,
            "total_tokens": 10,
            "server_tool_use": {"tool_fetch": 1},
        },
    ],
)
def test_unverifiable_usage_cannot_release_a_reservation(
    data: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        Usage.from_terminal(data)


def test_missing_cache_is_charged_as_uncached_input() -> None:
    usage = Usage.from_terminal(
        {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    )
    assert usage == Usage(100, 0, 20, False)
    assert usage.peak_charge == 360_000


def _request(text: str = "Synthetic task") -> dict[str, object]:
    return {
        "model": MODEL,
        "reasoning": {"effort": EFFORT},
        "stream": True,
        "store": False,
        "tools": [
            {"name": name, "type": "custom" if name == "apply_patch" else "function"}
            for name in TOOLS
        ],
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": text}],
            }
        ],
    }


def _history_for(*items: dict[str, object]) -> flash_transport._History:
    history = flash_transport._History()
    turn = flash_transport._attest_items({}, list(items))
    history.identifiers = history.next_identifiers(turn)
    history.turns.append(turn)
    return history


def test_proxy_imposes_output_limit_and_disables_server_history_fields() -> None:
    raw = _request() | {
        "max_output_tokens": 1_000_000,
        "include": ["encrypted"],
        "prompt_cache_key": "local",
    }
    outgoing = json.loads(
        prepare_request(json.dumps(raw).encode(), "Synthetic task", True)
    )
    assert outgoing["max_output_tokens"] == budget.OUTPUT_LIMIT
    assert outgoing["reasoning"] == {"effort": "high"}
    assert "include" not in outgoing and "prompt_cache_key" not in outgoing


@pytest.mark.parametrize(
    "mutation",
    [
        {"tools": [{"type": "tool_search", "name": "tool_search"}]},
        {"tool_choice": "required"},
        {"previous_response_id": "earlier"},
        {
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "Synthetic task"},
                        {"type": "input_file", "file_id": "prior"},
                    ],
                }
            ]
        },
    ],
)
def test_proxy_rejects_unapproved_tools_history_and_file_blocks(
    mutation: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        prepare_request(
            json.dumps(_request() | mutation).encode(),
            "Synthetic task",
            True,
        )
    with pytest.raises(ValueError):
        prepare_request(
            json.dumps(_request("wrong arm")).encode(),
            "Synthetic task",
            True,
        )


def test_archival_trace_drops_reasoning_and_digests_visible_output() -> None:
    assert (
        sanitize_event(
            {
                "type": "item.completed",
                "item": {
                    "type": "reasoning",
                    "text": "synthetic internal analysis",
                },
            },
            False,
        )
        is None
    )
    visible = sanitize_event(
        {
            "type": "item.completed",
            "item": {
                "type": "agent_message",
                "text": "Could you provide the missing rule?",
            },
        },
        False,
    )
    assert visible is not None
    assert visible["item"]["clarification_signal"]
    assert "missing rule" not in json.dumps(visible)


def test_failed_tls_preconnect_never_dispatches_or_reserves(tmp_path: Path) -> None:
    ledger = Ledger.initialize(tmp_path / "billing.sqlite3", POLICY_SHA)
    observations: list[object] = []

    @contextmanager
    def failed_connection(deadline: float) -> Iterator[None]:
        assert deadline > time.monotonic()
        raise ConnectionError("synthetic connection failure")
        yield

    handler = object.__new__(_Handler)
    raw = json.dumps(_request()).encode()
    handler.path = "/v1/responses"
    handler.headers = {"Content-Length": str(len(raw))}
    handler.rfile = BytesIO(raw)
    handler.server = SimpleNamespace(
        prompt="Synthetic task",
        count=0,
        provider_denied=False,
        provider_stream_failed=False,
        request_limit=8,
        cancelled=lambda: False,
        compaction=None,
        deadline=time.monotonic() + 10,
        bytes=0,
        history=flash_transport._History(),
        client=SimpleNamespace(connection=failed_connection),
        ledger=ledger,
        append=lambda **entry: observations.append(entry),
    )
    handler.send_error = lambda status, message: observations.append(status)
    handler.do_POST()
    assert observations == [
        {
            "event": "local_rejection",
            "reason": "official_tls_preconnect",
            "error": "ConnectionError",
        },
        502,
    ]
    assert ledger.records() == []


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("length", "request_size"),
        ("deadline", "request_deadline"),
        ("short_read", "request_body_read"),
        ("json", "request_json"),
        ("structure", "input_structure"),
        ("role_shape", "input_structure"),
        ("session", "model_or_session"),
        ("tools", "tool_inventory"),
        ("prompt", "authorized_prompt"),
        ("history", "prior_context"),
        ("translated", "translated_size"),
        ("cumulative", "trial_byte_budget"),
    ],
)
def test_local_request_failure_has_only_a_fixed_redacted_reason(
    case: str, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    canary = "synthetic-private-canary"
    data = _request()
    inputs = data["input"]
    assert isinstance(inputs, list)
    count = 0
    history = flash_transport._History()
    if case == "structure":
        data["input"] = canary
    elif case == "role_shape":
        inputs.append({"role": "user", "content": canary})
    elif case == "session":
        data["previous_response_id"] = canary
    elif case == "tools":
        data["tools"] = [{"type": "function", "name": canary}]
    elif case == "prompt":
        data = _request(canary)
    elif case == "history":
        inputs.append({"type": "function_call_output", "output": canary})
    elif case == "translated":
        count = 1
        history = _history_for(
            {
                "type": "reasoning",
                "id": canary,
                "content": [{"type": "reasoning_text", "text": canary * 100}],
            }
        )
        inputs.append({"type": "reasoning", "id": canary})

    raw = b"[" + canary.encode() if case == "json" else json.dumps(data).encode()
    size = canary if case == "length" else str(len(raw) + (case == "short_read"))
    if case == "translated":
        monkeypatch.setattr(flash_transport, "MAX_BODY", len(raw) + 512)
    if case == "cumulative":
        monkeypatch.setattr(flash_transport, "MAX_TOTAL_BODY", 1)
    observations = []
    handler = object.__new__(_Handler)
    handler.path = "/v1/responses"
    handler.headers = {"Content-Length": size}
    handler.rfile = BytesIO(raw)

    def forbidden(*args: object) -> None:
        pytest.fail("a locally rejected request reached the connection or the ledger")

    handler.server = SimpleNamespace(
        prompt="Synthetic task",
        count=count,
        provider_denied=False,
        provider_stream_failed=False,
        request_limit=8,
        cancelled=lambda: False,
        compaction=None,
        bytes=0,
        history=history,
        deadline=time.monotonic() + (-1 if case == "deadline" else 30),
        client=SimpleNamespace(connection=forbidden),
        ledger=SimpleNamespace(reserve=forbidden),
        append=lambda **entry: observations.append(entry),
    )
    handler.send_error = lambda status, message: observations.append((status, message))
    handler.do_POST()
    event = {"event": "local_rejection", "reason": reason}
    if case == "history":
        event |= {
            "history_issue": "missing_evidence",
            "history_counts": {"turns": 0, "items": 0},
        }
    assert observations == [
        event,
        (400, "Flash request did not match the frozen contract"),
    ]


def test_large_text_request_passes_the_same_local_rules(tmp_path: Path) -> None:
    data = _request()
    inputs = data["input"]
    assert isinstance(inputs, list)
    tool_output = "synthetic tool output " * 24_000
    call = {
        "type": "function_call",
        "name": "exec_command",
        "call_id": "mock-call",
        "arguments": '{"cmd":"printf local"}',
    }
    inputs.extend(
        (
            call,
            {
                "type": "function_call_output",
                "call_id": "mock-call",
                "output": tool_output,
            },
        )
    )
    raw = json.dumps(data).encode()
    observations = []
    recorded = []
    ledger = Ledger.initialize(tmp_path / "local-only.sqlite3", POLICY_SHA)

    @contextmanager
    def connection(deadline: float) -> Iterator[object]:
        yield object()

    def send(_conn: object, body: bytes, *, before_send: Callable[[], None]):
        before_send()
        recorded.append(body)
        return nullcontext(
            SimpleNamespace(
                status=200,
                getheader=lambda *_: "text/event-stream",
                readline=lambda *_: b"",
            )
        )

    handler = object.__new__(_Handler)
    handler.path = "/v1/responses"
    handler.headers = {"Content-Length": str(len(raw))}
    handler.rfile = BytesIO(raw)
    handler.server = SimpleNamespace(
        prompt="Synthetic task",
        count=1,
        provider_denied=False,
        provider_stream_failed=False,
        request_limit=8,
        attest_history=False,
        cancelled=lambda: False,
        compaction=None,
        bytes=0,
        history=_history_for(call),
        deadline=time.monotonic() + 15,
        client=SimpleNamespace(connection=connection, send=send),
        ledger=ledger,
        slot="synthetic",
        phase="preflight",
        append=lambda **entry: observations.append(entry),
    )
    handler.wfile = BytesIO()
    handler.send_response = handler.send_header = handler.end_headers = lambda *_: None
    handler.send_error = lambda status, message: pytest.fail(
        f"unexpected error {status}"
    )
    handler.do_POST()
    (outgoing,) = recorded
    assert json.loads(outgoing)["input"][-1]["output"] == tool_output
    assert [e["event"] for e in observations] == ["dispatch", "http", "terminal"]
    assert len(ledger.records()) == 1


def _user(text: str) -> dict[str, object]:
    return {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text}],
    }


@pytest.fixture
def compact_frames(monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    instruction = "Synthetic compaction instruction"
    prefix = "Synthetic recap prefix\n\n"
    monkeypatch.setattr(
        flash_transport, "_COMPACT_INSTRUCTION_SHA", checksum(instruction.encode())
    )
    monkeypatch.setattr(flash_transport, "_SUMMARY_PREFIX_SIZE", len(prefix.encode()))
    monkeypatch.setattr(
        flash_transport, "_SUMMARY_PREFIX_SHA", checksum(prefix.encode())
    )
    return instruction, prefix


def test_tool_less_compaction_requires_the_exact_task_and_fixed_instruction(
    compact_frames: tuple[str, str],
) -> None:
    instruction, _ = compact_frames
    task = "Synthetic task\n\nComplete Oracle clause with Unicode: π"
    request = _request(task) | {"tools": [], "input": [_user(task), _user(instruction)]}
    raw = json.dumps(request).encode()
    outgoing = json.loads(prepare_request(raw, task, False))
    assert outgoing["tools"] == [] and "tool_choice" not in outgoing
    assert outgoing["input"] == [_user(task), _user(instruction)]
    assert outgoing["max_output_tokens"] == budget.OUTPUT_LIMIT
    with pytest.raises(ValueError, match="tool_inventory"):
        prepare_request(raw, task, True)
    with pytest.raises(ValueError, match="authorized_prompt"):
        prepare_request(raw, "Wrong group task", False)
    extra = request | {
        "input": [_user(task), _user("Unauthorized user text"), _user(instruction)]
    }
    with pytest.raises(ValueError, match="authorized_prompt"):
        prepare_request(json.dumps(extra).encode(), task, False)
    forged = request | {"input": [_user(task), _user(instruction + "!")]}
    with pytest.raises(ValueError, match="tool_inventory"):
        prepare_request(json.dumps(forged).encode(), task, False)


def _compacted_items(
    summary: str, suffix: str = "synthetic"
) -> tuple[dict[str, object], ...]:
    return (
        {
            "type": "reasoning",
            "id": f"rs-{suffix}",
            "summary": [],
            "content": [{"type": "reasoning_text", "text": "synthetic opaque item"}],
        },
        {
            "type": "message",
            "id": f"msg-{suffix}",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": summary, "annotations": []}],
        },
    )


def test_recap_is_bound_to_the_same_compaction_and_resumes_as_user(
    compact_frames: tuple[str, str],
) -> None:
    instruction, prefix = compact_frames
    task = "Synthetic task\n\nComplete approved group specification"
    summary = "Verified synthetic provider output"
    items = _compacted_items(summary)
    compaction = flash_transport._Compaction(summary, items)
    recap = _user(prefix + summary)
    data = _request(task) | {"input": [_user(task), recap]}
    raw = json.dumps(data).encode()
    outgoing = json.loads(prepare_request(raw, task, False, compaction=compaction))
    assert outgoing["input"][0] == _user(task)
    assert outgoing["input"][1:3] == list(items)
    assert outgoing["input"][3] == _user(flash_transport._CONTINUE_TASK)
    assert [t["name"] for t in outgoing["tools"]] == list(TOOLS)
    with pytest.raises(ValueError, match="authorized_prompt"):
        prepare_request(raw, task, False)
    with pytest.raises(ValueError, match="authorized_prompt"):
        prepare_request(
            raw,
            task,
            False,
            compaction=flash_transport._Compaction(
                "Other session", _compacted_items("Other session")
            ),
        )
    forged = data | {"input": [_user(task), recap, recap]}
    with pytest.raises(ValueError, match="authorized_prompt"):
        prepare_request(
            json.dumps(forged).encode(),
            task,
            False,
            compaction=compaction,
        )
    next_compaction = data | {
        "tools": [],
        "input": [_user(task), recap, _user(instruction)],
    }
    outgoing = json.loads(
        prepare_request(
            json.dumps(next_compaction).encode(),
            task,
            False,
            compaction=compaction,
        )
    )
    assert outgoing["input"][0] == _user(task)
    assert outgoing["input"][1:3] == list(items)
    assert outgoing["input"][-2:] == [
        _user(flash_transport._CONTINUE_TASK),
        _user(instruction),
    ]
    assert outgoing["tools"] == []


@pytest.mark.parametrize("with_history", [False, True])
@pytest.mark.parametrize("with_user_tail", [False, True])
def test_resume_contract_checks_history_and_order_independently(
    compact_frames: tuple[str, str], with_history: bool, with_user_tail: bool
) -> None:
    _, prefix = compact_frames
    task = "Synthetic resume contract fixture"
    summary = "Synthetic recap"
    items = _compacted_items(summary)
    compaction = flash_transport._Compaction(summary, items)
    raw = json.dumps(_request(task) | {"input": [_user(task), _user(prefix + summary)]})
    body = json.loads(prepare_request(raw.encode(), task, False, compaction=compaction))
    assert body["input"].count(_user(task)) == 1
    if not with_history:
        body["input"].remove(items[0])
    if not with_user_tail:
        body["input"].pop()
    failures = set()
    if not any(
        body["input"][i : i + len(items)] == list(items)
        for i in range(len(body["input"]))
    ):
        failures.add("history")
    if body["input"][-1].get("role") != "user":
        failures.add("order")
    assert failures == (
        (set() if with_history else {"history"})
        | (set() if with_user_tail else {"order"})
    )


@pytest.mark.parametrize("kind", ["function_call", "custom_tool_call"])
def test_tool_continuation_restores_original_response_items(
    compact_frames: tuple[str, str],
    kind: str,
) -> None:
    _, prefix = compact_frames
    task = "Synthetic tools fixture\n\nComplete synthetic Oracle clause."
    summary = "Synthetic recap"
    compacted = _compacted_items(summary)
    history = flash_transport._Compaction(summary, compacted)
    reasoning, _ = _compacted_items("", "tool")
    tool = {"name": "exec_command", "arguments": '{"cmd":"printf local"}'}
    if kind == "custom_tool_call":
        tool = {"name": "apply_patch", "input": "synthetic patch"}
    call = {
        "type": kind,
        "id": "fc-original",
        "call_id": "call-original",
        "status": "completed",
        **tool,
    }
    result = {
        "type": kind + "_output",
        "call_id": "call-original",
        "output": "local",
    }
    inputs = [
        _user(task),
        _user(prefix + summary),
        {"type": "reasoning", "id": "rs-tool", "summary": []},
        {"type": kind, "call_id": "call-original", "name": tool["name"]},
        result,
    ]
    owned = _history_for(reasoning, call)
    data = _request(task)
    raw = json.dumps(data | {"input": inputs}).encode()
    translated = json.loads(
        prepare_request(raw, task, False, history=owned, compaction=history)
    )
    assert translated["input"] == [
        _user(task),
        *compacted,
        _user(flash_transport._CONTINUE_TASK),
        reasoning,
        call,
        result,
    ]
    with pytest.raises(ValueError, match="prior_context"):
        prepare_request(raw, task, False, compaction=history)
    for tail in (result | {"call_id": "unpaired"}, compacted[1]):
        with pytest.raises(ValueError, match="prior_context"):
            prepare_request(
                json.dumps(data | {"input": [*inputs[:-1], tail]}).encode(),
                task,
                False,
                history=owned,
                compaction=history,
            )


def _call(identifier: str, args: str = '{"cmd":"printf synthetic","n":1}'):
    return {
        "type": "function_call",
        "id": "item-" + identifier,
        "call_id": identifier,
        "name": "exec_command",
        "arguments": args,
    }


def _result(identifier: str, text: str = "synthetic local output"):
    return {"type": "function_call_output", "call_id": identifier, "output": text}


@pytest.mark.parametrize(
    "shape", ["complete", "no_reasoning", "no_tool", "relabeled", "thin_tool"]
)
def test_attests_stream_when_terminal_is_a_different_view(shape: str) -> None:
    reasoning, assistant = _compacted_items("Synthetic visible output")
    first, second = _call("first"), _call("second", '{"cmd":"printf other"}')
    original = [reasoning, assistant, first, second]
    terminal = original.copy()
    if shape == "no_reasoning":
        terminal.pop(0)
    elif shape == "no_tool":
        terminal.pop()
    elif shape == "relabeled":
        terminal[0] = reasoning | {"id": "terminal-reasoning-id"}
    elif shape == "thin_tool":
        terminal[3] = {k: v for k, v in second.items() if k != "arguments"}
    # Indices, not the order async events happen to arrive, order the tools.
    stream = dict(reversed(list(enumerate(original))))
    items = flash_transport._attest_items(stream, terminal)
    assert [entry.item for entry in items] == original
    if shape == "relabeled":
        assert items[0].identifiers == {"rs-synthetic", "terminal-reasoning-id"}


@pytest.mark.parametrize(
    "omitted",
    [("id",), ("content",), ("id", "content"), ("summary",), ("encrypted_content",)],
)
@pytest.mark.parametrize("complete_view", ["stream", "terminal", "both"])
def test_attests_the_complete_reasoning_item(
    omitted: tuple[str, ...], complete_view: str
) -> None:
    reasoning, _ = _compacted_items("Synthetic visible output")
    full = reasoning | {
        "summary": [{"type": "summary_text", "text": "Synthetic supplemental field"}],
        "encrypted_content": "synthetic-opaque-field",
    }
    partial = {key: value for key, value in full.items() if key not in omitted}
    streamed = partial if complete_view == "terminal" else full
    terminal = partial if complete_view == "stream" else full
    (entry,) = flash_transport._attest_items({0: streamed}, [terminal])
    assert entry.item is full
    assert entry.identifiers == {"rs-synthetic"}


@pytest.mark.parametrize("shared", ["summary", "encrypted_content"])
@pytest.mark.parametrize("reverse", [False, True])
def test_attestation_links_complementary_id_and_body(
    shared: str, reverse: bool
) -> None:
    basic, _ = _compacted_items("Synthetic visible output")
    evidence = {
        "summary": [{"type": "summary_text", "text": "Synthetic common field"}],
        "encrypted_content": "synthetic-common-field",
    }
    full = basic | {shared: evidence[shared]}
    without_id = {key: value for key, value in full.items() if key != "id"}
    without_body = {key: value for key, value in full.items() if key != "content"}
    streamed, terminal = (
        (without_body, without_id) if reverse else (without_id, without_body)
    )
    (entry,) = flash_transport._attest_items({0: streamed}, [terminal])
    assert entry.item == full
    assert entry.identifiers == {"rs-synthetic"}


@pytest.mark.parametrize("changed", [False, True])
def test_sparse_client_projection_uses_only_proven_fields(changed: bool) -> None:
    basic, _ = _compacted_items("Synthetic visible output")
    sparse = {
        "type": "reasoning",
        "summary": [{"type": "summary_text", "text": "Synthetic common field"}],
        "encrypted_content": "synthetic-common-field",
    }
    full = basic | sparse
    history = _history_for(full)
    if changed:
        sparse["encrypted_content"] = "synthetic-inconsistent-projection"
    request = _request() | {"input": [_user("Synthetic task"), sparse]}
    raw = json.dumps(request).encode()
    if changed:
        with pytest.raises(flash_transport._HistoryRejected) as error:
            prepare_request(raw, "Synthetic task", False, history=history)
        assert error.value.issue == "content_mismatch"
    else:
        prepared = json.loads(
            prepare_request(raw, "Synthetic task", False, history=history)
        )
        assert prepared["input"] == [_user("Synthetic task"), full]


def test_sparse_reasoning_with_shared_status_has_no_proof() -> None:
    basic, _ = _compacted_items("Synthetic visible output")
    full = basic | {"status": "completed"}
    sparse = {
        "type": "reasoning",
        "status": "completed",
        "summary": [],
        "encrypted_content": "",
    }
    with pytest.raises(flash_transport._HistoryRejected) as error:
        flash_transport._attest_items({0: full}, [sparse])
    assert error.value.issue == "stream_missing_evidence"


def test_sparse_conflict_is_rejected_despite_equal_encrypted_content() -> None:
    basic, _ = _compacted_items("Synthetic visible output")
    sparse = {"type": "reasoning", "encrypted_content": "synthetic-common-field"}
    full = (
        basic
        | sparse
        | {"summary": [{"type": "summary_text", "text": "Synthetic expected field"}]}
    )
    sparse["summary"] = [
        {"type": "summary_text", "text": "Conflicting synthetic field"}
    ]
    with pytest.raises(flash_transport._HistoryRejected) as error:
        flash_transport._attest_items({0: full}, [sparse])
    assert error.value.issue == "stream_conflict"


def test_checked_fields_do_not_bind_an_ambiguous_sparse_reasoning_item() -> None:
    basic, _ = _compacted_items("Synthetic visible output")
    sparse = {"type": "reasoning", "encrypted_content": "synthetic-common-field"}
    first = basic | sparse
    second = first | {"id": "another-synthetic-item"}
    with pytest.raises(flash_transport._HistoryRejected) as error:
        flash_transport._attest_items({0: first, 1: second}, [sparse])
    assert error.value.issue == "stream_conflict"


@pytest.mark.parametrize("content_in_terminal", [False, True])
def test_replays_complementary_reasoning_and_pairs_the_original_call(
    content_in_terminal: bool,
) -> None:
    reasoning, _ = _compacted_items("Synthetic visible output")
    fully_projected = reasoning | {"encrypted_content": "synthetic-opaque-field"}
    partial = {
        "type": "reasoning",
        "id": reasoning["id"],
        "summary": [{"type": "summary_text", "text": "Synthetic supplemental field"}],
    }
    streamed, terminal = (
        (partial, fully_projected)
        if content_in_terminal
        else (fully_projected, partial)
    )
    call = _call("combined-view")
    turn = flash_transport._attest_items({0: streamed, 1: call}, [terminal, call])
    history = flash_transport._History()
    history.identifiers = history.next_identifiers(turn)
    history.turns.append(turn)
    result = _result("combined-view")
    # Submit the exact projection the tool client saw in item.done.
    request = _request() | {"input": [_user("Synthetic task"), streamed, call, result]}
    replayed = json.loads(
        prepare_request(
            json.dumps(request).encode(), "Synthetic task", False, history=history
        )
    )
    assert replayed["input"] == [
        _user("Synthetic task"),
        fully_projected | {"summary": partial["summary"]},
        call,
        result,
    ]
    assert turn[0].payload == ("synthetic opaque item",)
    assert streamed.get("summary") != terminal.get("summary")
    assert streamed.get("content") != terminal.get("content")


@pytest.mark.parametrize("field", ["content", "summary", "encrypted_content", "status"])
def test_attestation_rejects_conflicting_reasoning_fields(field: str) -> None:
    reasoning, _ = _compacted_items("Synthetic visible output")
    before = reasoning | {
        "summary": [{"type": "summary_text", "text": "Synthetic supplemental field"}],
        "encrypted_content": "synthetic-opaque-field",
        "status": "completed",
    }
    changed = {
        "content": [{"type": "reasoning_text", "text": "Conflicting synthetic text"}],
        "summary": [{"type": "summary_text", "text": "Conflicting synthetic summary"}],
        "encrypted_content": "conflicting-synthetic-opaque-field",
        "status": "incomplete",
    }
    with pytest.raises(flash_transport._HistoryRejected) as error:
        flash_transport._attest_items({0: before}, [before | {field: changed[field]}])
    assert error.value.issue == "stream_conflict"


@pytest.mark.parametrize("reverse", [False, True])
def test_attestation_requires_shared_evidence_for_complementary_fields(
    reverse: bool,
) -> None:
    summary = {
        "type": "reasoning",
        "summary": [{"type": "summary_text", "text": "Synthetic supplemental field"}],
    }
    encrypted = {"type": "reasoning", "encrypted_content": "synthetic-opaque-field"}
    streamed, terminal = (encrypted, summary) if reverse else (summary, encrypted)
    with pytest.raises(flash_transport._HistoryRejected) as error:
        flash_transport._attest_items({0: streamed}, [terminal])
    assert error.value.issue == "stream_missing_evidence"


def test_attestation_does_not_create_aliases_for_unproven_empty_items() -> None:
    streamed = {"type": "reasoning", "id": "synthetic-old"}
    terminal = {"type": "reasoning", "id": "synthetic-other"}
    with pytest.raises(flash_transport._HistoryRejected) as error:
        flash_transport._attest_items({0: streamed}, [terminal])
    assert error.value.issue == "stream_missing_evidence"


def test_attestation_rejects_a_reasoning_alias_owned_by_another_position() -> None:
    first, _ = _compacted_items("First synthetic visible output", "first")
    second, _ = _compacted_items("Second synthetic visible output", "second")
    with pytest.raises(flash_transport._HistoryRejected) as error:
        flash_transport._attest_items({0: first, 1: second}, [second, first])
    assert error.value.issue == "stream_conflict"


def test_replays_multiple_tool_turns_with_projected_ids_and_anonymous_reasoning() -> (
    None
):
    reasoning, assistant = _compacted_items("Synthetic visible output")
    first, next_call = _call("first"), _call("next", '{"cmd":"printf next"}')
    custom = {
        "type": "custom_tool_call",
        "name": "apply_patch",
        "call_id": "patch",
        "input": "Synthetic exact patch input",
    }
    history = _history_for(reasoning, assistant, first, custom)
    original = _request()["input"]
    assert isinstance(original, list)
    local_call = first | {
        "id": None,
        "call_id": "local-one",
        "arguments": '{ "n":1, "cmd":"printf synthetic" }',
    }
    local_custom = custom | {"call_id": "local-two"}
    prefix = original + [
        {"type": "reasoning"},
        assistant | {"id": None},
        local_call,
        local_custom,
        {
            "type": "custom_tool_call_output",
            "call_id": "local-two",
            "output": "patch output",
        },
        _result("local-one"),
    ]
    prepare = flash_transport._prepare_request
    first_retry = prepare(
        json.dumps(_request() | {"input": prefix}).encode(),
        "Synthetic task",
        False,
        history,
        None,
    )
    forwarded = [
        *original,
        reasoning,
        assistant,
        first,
        custom,
        {
            "type": "custom_tool_call_output",
            "call_id": "patch",
            "output": "patch output",
        },
        _result("first"),
    ]
    assert json.loads(first_retry.body)["input"] == forwarded
    assert (
        first_retry.replay.projected_items == 4 and first_retry.replay.tool_results == 2
    )
    assert "local-one" not in history.identifiers and not history.results
    history.identifiers = first_retry.replay.identifiers
    history.results = first_retry.replay.results
    later_reasoning, _ = _compacted_items("", "later")
    later = flash_transport._attest_items({}, [later_reasoning, next_call])
    history.identifiers = history.next_identifiers(later)
    history.turns.append(later)
    later_input = prefix + [next_call | {"call_id": None, "id": None}, _result("next")]
    later_retry = prepare(
        json.dumps(_request() | {"input": later_input}).encode(),
        "Synthetic task",
        False,
        history,
        None,
    )
    assert json.loads(later_retry.body)["input"] == [
        *forwarded,
        later_reasoning,
        next_call,
        _result("next"),
    ]


@pytest.mark.parametrize(
    ("variant", "issue"),
    [
        ("foreign_history", "missing_evidence"),
        ("missing_result", "missing_evidence"),
        ("no_anchor", "missing_evidence"),
        ("unproven_alias", "missing_evidence"),
        ("wrong_tool_arguments", "content_mismatch"),
        ("wrong_reasoning", "content_mismatch"),
        ("replaced_result", "content_mismatch"),
        ("wrong_id", "identifier_mismatch"),
        ("duplicate_alias", "identifier_mismatch"),
        ("ambiguous_alias", "identifier_mismatch"),
        ("different_order", "order_mismatch"),
        ("unpaired_result", "tool_pair_mismatch"),
        ("wrong_result_kind", "tool_pair_mismatch"),
    ],
)
def test_rejects_unproven_or_conflicting_tool_history(variant: str, issue: str) -> None:
    reasoning, _ = _compacted_items("Synthetic recap")
    first, second = _call("call-a"), _call("call-b", '{"cmd":"printf other"}')
    original = [reasoning, first, second]
    history = _history_for(*original)
    local = [
        {"type": "reasoning", "id": "rs-synthetic"},
        first,
        second,
        _result("call-a"),
        _result("call-b"),
    ]
    if variant == "foreign_history":
        history = flash_transport._History()
    elif variant == "missing_result":
        local.pop()
    elif variant == "no_anchor":
        history = _history_for(reasoning)
        local = [{"type": "reasoning", "id": "foreign-placeholder"}]
    elif variant == "unproven_alias":
        local[1] = {
            "type": "function_call",
            "name": "exec_command",
            "call_id": "foreign-id",
        }
    elif variant == "wrong_tool_arguments":
        local[1] = first | {"arguments": '{"cmd":"substituted local text"}'}
    elif variant == "wrong_reasoning":
        local[0] |= {
            "content": [
                {"type": "reasoning_text", "text": "substituted synthetic reasoning"}
            ]
        }
    elif variant == "replaced_result":
        history.results["call-a"] = checksum(json.dumps(local[3]["output"]).encode())
        local[3] = _result("call-a", "substituted synthetic output")
    elif variant == "wrong_id":
        local[1] = first | {"id": second["id"]}
    elif variant == "duplicate_alias":
        local[1] = first | {"call_id": "alias"}
        local[2] = second | {"call_id": "alias"}
    elif variant == "ambiguous_alias":
        second = _call("call-b")
        history = _history_for(reasoning, first, second)
        local[1] = first | {"id": None, "call_id": "alias-a"}
        local[2] = second | {"id": None, "call_id": "alias-b"}
    elif variant == "different_order":
        local[0], local[1] = local[1], local[0]
    elif variant == "unpaired_result":
        local[3] = _result("unowned-call")
    elif variant == "wrong_result_kind":
        local[3] |= {"type": "custom_tool_call_output"}
    request = _request() | {"input": [_user("Synthetic task"), *local]}
    with pytest.raises(
        flash_transport._HistoryRejected, match="prior_context"
    ) as error:
        prepare_request(
            json.dumps(request).encode(), "Synthetic task", False, history=history
        )
    assert error.value.issue == issue


@pytest.mark.parametrize(
    "bad_stream", ["changed_args", "gap", "incomplete", "lost_delivery"]
)
def test_never_commits_unverified_stream_items_for_later_replay(
    tmp_path: Path,
    bad_stream: str,
) -> None:
    ledger = Ledger.initialize(tmp_path / "ephemeral.sqlite3", POLICY_SHA)
    events = []
    errors = []
    call = _call("synthetic")
    extra = _call("other", '{"cmd":"printf other"}')
    done = [{"type": "response.output_item.done", "output_index": 0, "item": call}]
    output = [call]
    if bad_stream == "changed_args":
        output = [call | {"arguments": '{"cmd":"substituted synthetic tool"}'}]
    elif bad_stream == "gap":
        done.append(
            {"type": "response.output_item.done", "output_index": 2, "item": extra}
        )
        output = []
    terminal = {
        "type": "response.incomplete"
        if bad_stream == "incomplete"
        else "response.completed",
        "response": {
            "model": MODEL,
            "reasoning": {"effort": EFFORT},
            "max_output_tokens": OUTPUT_LIMIT,
            "output": output,
            "usage": {"input_tokens": 123, "output_tokens": 1, "total_tokens": 124},
        },
    }

    class Stream(BytesIO):
        status = 200

        def getheader(self, *_):
            return "text/event-stream"

    class ClosingClient(BytesIO):
        def write(self, data):
            if b'"type": "response.completed"' in data:
                raise BrokenPipeError
            return super().write(data)

    def send(*_args, before_send):
        before_send()
        return Stream(
            "".join(
                "data: " + json.dumps(event) + "\n\n" for event in [*done, terminal]
            ).encode()
        )

    relay = SimpleNamespace(
        prompt="Synthetic task",
        count=0,
        bytes=0,
        history=flash_transport._History(),
        compaction=None,
        deadline=time.monotonic() + 10,
        cancelled=lambda: False,
        provider_denied=False,
        provider_stream_failed=False,
        request_limit=8,
        attest_history=False,
        client=SimpleNamespace(connection=lambda _: nullcontext(None), send=send),
        ledger=ledger,
        slot="synthetic",
        phase="preflight",
        append=lambda **event: events.append(event),
    )
    relay.verify_item = MethodType(flash_transport._Relay.verify_item, relay)
    handler = _handler_for(relay, _request(), errors=errors)
    if bad_stream == "lost_delivery":
        handler.wfile = ClosingClient()
    handler.do_POST()
    assert relay.provider_stream_failed and not relay.history.turns
    assert not relay.history.identifiers
    _handler_for(
        relay,
        _request() | {"input": [_user("Synthetic task"), call, _result("synthetic")]},
        errors=errors,
    ).do_POST()
    assert errors == [400]
    assert [row["input_tokens"] for row in ledger.records()] == [123]
    row = next(e for e in events if e["event"] == "terminal")
    assert row["history_counts"]["retained"] == 0
    if bad_stream in {"changed_args", "gap"}:
        assert row["outcome"] == "provider_history_rejected"
        assert row["history_issue"] == (
            "stream_conflict"
            if bad_stream == "changed_args"
            else "stream_missing_evidence"
        )
    assert "substituted synthetic tool" not in json.dumps(events)


def test_compaction_reservation_uses_the_same_budget_and_is_bound_to_toolless_trace(
    tmp_path: Path,
) -> None:
    ledger = Ledger.initialize(tmp_path / "local.sqlite3", POLICY_SHA)
    reservation, _ = ledger.reserve(
        "synthetic", "preflight", "body", request_kind="compact"
    )
    trace = {
        "event": "dispatch",
        "request": 1,
        "reservation": reservation,
        "sha256": "body",
        "prompt_sha256": "task",
        "model": MODEL,
        "effort": EFFORT,
        "tools": [],
        "max_output_tokens": budget.OUTPUT_LIMIT,
        "request_kind": "compact",
    }
    rows = ledger.records()
    assert rows[0]["charge"] == RESERVATION
    assert verify_gateway([trace], rows, "task").dispatches == 1
    with pytest.raises(ValueError, match="gateway evidence differs"):
        verify_gateway([trace | {"tools": list(TOOLS)}], rows, "task")
    with pytest.raises(ValueError, match="gateway evidence differs"):
        verify_gateway([trace | {"request_kind": "solve"}], rows, "task")
    relay = object.__new__(flash_transport._Relay)
    with pytest.raises(ValueError, match="outside the allowed local surface"):
        relay.verify_item({"type": "function_call", "name": "exec_command"}, "compact")


def test_peer_disconnect_during_headers_preserves_charge_without_second_reply(
    tmp_path: Path,
) -> None:
    ledger = Ledger.initialize(tmp_path / "local.sqlite3", POLICY_SHA)
    reservation, ordinal = ledger.reserve("synthetic", "preflight", "body")
    events = []

    def upstream(*args: object, before_send: Callable[[], None]):
        before_send()
        return nullcontext(
            SimpleNamespace(status=200, getheader=lambda *_: "text/event-stream")
        )

    def disconnect() -> None:
        raise BrokenPipeError("synthetic peer closed before headers")

    handler = object.__new__(_Handler)
    handler.send_response = lambda *_: None
    handler.send_header = lambda *_: None
    handler.end_headers = disconnect
    handler.send_error = lambda *_: pytest.fail("disconnect attempted a second reply")
    relay = SimpleNamespace(
        ledger=ledger,
        prompt="Synthetic task",
        count=0,
        bytes=0,
        provider_denied=False,
        provider_stream_failed=False,
        compaction=None,
        attest_history=False,
        cancelled=lambda: False,
        deadline=time.monotonic() + 10,
        client=SimpleNamespace(send=upstream),
        append=lambda **e: events.append(e),
    )
    handler._send(None, reservation, b"body", relay, ordinal, "solve", "body")
    assert [(e["event"], e.get("outcome")) for e in events] == [
        ("dispatch", None),
        ("http", None),
        ("terminal", "BrokenPipeError"),
    ]
    (record,) = ledger.records()
    assert record["http"] == 200 and record["charge"] == RESERVATION


@pytest.mark.parametrize("after_handshake", [False, True])
def test_caller_cancel_never_reserves_another_request(
    tmp_path: Path, after_handshake: bool
) -> None:
    ledger = Ledger.initialize(tmp_path / "local.sqlite3", POLICY_SHA)
    cancelled = iter((False, True) if after_handshake else (True,))
    events = []

    @contextmanager
    def connection(deadline: float) -> Iterator[None]:
        assert after_handshake
        yield None

    handler = object.__new__(_Handler)
    raw = json.dumps(_request()).encode()
    handler.path = "/v1/responses"
    handler.headers = {"Content-Length": str(len(raw))}
    handler.rfile = BytesIO(raw)
    handler.server = SimpleNamespace(
        prompt="Synthetic task",
        count=0,
        provider_denied=False,
        provider_stream_failed=False,
        request_limit=8,
        deadline=time.monotonic() + 10,
        bytes=0,
        history=flash_transport._History(),
        compaction=None,
        cancelled=lambda: next(cancelled),
        client=SimpleNamespace(connection=connection),
        ledger=ledger,
        append=lambda **entry: events.append(entry),
    )
    handler.send_error = lambda status, _message: events.append(status)
    handler.do_POST()
    assert events == [{"event": "local_rejection", "reason": "caller_interrupted"}, 409]
    assert not ledger.records()


def _handler_for(
    relay: SimpleNamespace, data: dict[str, object], *, errors: list[int] | None = None
) -> _Handler:
    handler = object.__new__(_Handler)
    raw = json.dumps(data).encode()
    handler.path = "/v1/responses"
    handler.headers = {"Content-Length": str(len(raw))}
    handler.rfile = BytesIO(raw)
    handler.server = relay
    handler.wfile = BytesIO()
    handler.send_response = handler.send_header = handler.end_headers = lambda *_: None
    if errors is not None:
        handler.send_error = lambda status, *_: errors.append(status)
    else:
        handler.send_error = lambda status, *_: pytest.fail(f"unexpected HTTP {status}")
    return handler


@pytest.mark.parametrize("window", ["handshake", "ledger_lock", "after_reserve"])
@pytest.mark.parametrize("condition", ["stop", "deadline"])
def test_no_new_send_across_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, window: str, condition: str
) -> None:
    ledger = Ledger.initialize(tmp_path / "local.sqlite3", POLICY_SHA)
    waiting = Event()
    resume = Event()
    entered_send = []
    events = []
    errors = []
    stopped = False

    @contextmanager
    def connection(_deadline: float):
        if window == "handshake":
            waiting.set()
            assert resume.wait(5)
        yield None

    def send(*_args: object, before_send: Callable[[], None]):
        if window == "after_reserve":
            waiting.set()
            assert resume.wait(5)
        before_send()
        entered_send.append(True)
        pytest.fail("a withdrawn request reached the synthetic provider")

    reserve = ledger.reserve

    def tracked_reserve(*args, **kwargs):
        waiting.set()
        return reserve(*args, **kwargs)

    if window == "ledger_lock":
        monkeypatch.setattr(ledger, "reserve", tracked_reserve)
    relay = SimpleNamespace(
        prompt="Synthetic task",
        count=0,
        bytes=0,
        history=flash_transport._History(),
        compaction=None,
        provider_denied=False,
        provider_stream_failed=False,
        request_limit=8,
        attest_history=False,
        deadline=time.monotonic() + 10,
        cancelled=lambda: stopped,
        client=SimpleNamespace(connection=connection, send=send),
        ledger=ledger,
        slot="synthetic",
        phase="preflight",
        append=lambda **event: events.append(event),
    )
    handler = _handler_for(relay, _request(), errors=errors)
    client = Thread(target=handler.do_POST)
    with sqlite3.connect(ledger.path) as conn:
        if window == "ledger_lock":
            conn.execute("BEGIN IMMEDIATE")
        client.start()
        try:
            assert waiting.wait(5)
            if condition == "deadline":
                relay.deadline = time.monotonic() - 1
            else:
                stopped = True
        finally:
            conn.rollback()
            resume.set()
            client.join(5)
    assert not client.is_alive()
    assert not entered_send and relay.count == 0
    assert errors == [409 if condition == "stop" else 400]
    rows = ledger.records()
    if window == "after_reserve":
        (row,) = rows
        assert row["outcome"] == CANCELLED_UNSENT and row["charge"] == 0
        assert [event["event"] for event in events] == [
            "local_cancellation",
            "local_rejection",
        ]
        assert ledger.totals()["total"]["cancelled_unsent"] == 1
        assert ledger.totals()["total"]["unknown"] == 0
        dispatch = events[0] | {
            "event": "dispatch",
            "model": MODEL,
            "effort": EFFORT,
            "tools": list(TOOLS),
            "max_output_tokens": OUTPUT_LIMIT,
        }
        with pytest.raises(ValueError, match="gateway evidence differs"):
            verify_gateway([dispatch], rows, checksum(b"Synthetic task"))
    else:
        assert not rows
        assert [event["event"] for event in events] == ["local_rejection"]
    evidence = verify_gateway(events, rows, checksum(b"Synthetic task"))
    assert evidence.dispatches == evidence.terminals == 0


def test_official_transport_rechecks_at_first_socket_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Stopped(Exception):
        pass

    wire = []
    closing = False
    provider = object.__new__(OfficialResponses)
    provider._headers = {"Content-Type": "application/json"}
    channel = _DispatchConnection(HOST)
    channel.sock = SimpleNamespace(sendall=wire.append)
    channel.auto_open = 0
    put = channel.putheader

    def putheader(*args, **kwargs):
        nonlocal closing
        put(*args, **kwargs)
        if args[0] == "Content-Type":
            closing = True

    def before_send() -> None:
        assert closing
        raise Stopped

    monkeypatch.setattr(channel, "putheader", putheader)
    with pytest.raises(Stopped):
        provider.send(channel, b"{}", before_send=before_send)
    assert wire == []


@pytest.mark.parametrize(
    ("server_detail", "category"),
    [
        ({"param": "reasoning_content"}, "reasoning_history"),
        ({"message": "The last message must be from user."}, "continuation_order"),
        ({"message": "Unknown call_id in function_call_output"}, "tool_pair"),
        ({"code": "context_length_exceeded"}, "context_length"),
        ({"code": "arbitrary_untrusted_code", "param": "other"}, "invalid_request"),
    ],
)
def test_http_400_diagnostic_is_a_fixed_category(
    server_detail: dict[str, str], category: str
) -> None:
    events = []

    class Rejection(BytesIO):
        status = 400

    data = {
        "message": "synthetic-private-error",
        "type": "private-tag",
        **server_detail,
    }
    response = Rejection(json.dumps({"error": data}).encode())
    _Handler._error_metadata(
        SimpleNamespace(append=lambda **event: events.append(event)), response, 1
    )
    assert events == [{"event": "provider_error", "request": 1, "category": category}]


@pytest.mark.parametrize(
    ("event_type", "data_prefix", "metered"),
    [
        ("error", b"data: ", False),
        ("error", b"event: error\ndata:", False),
        ("response.failed", b"data:", False),
        ("response.failed", b"data: ", True),
    ],
)
def test_provider_stream_error_is_never_forwarded_or_retried(
    tmp_path: Path, event_type: str, data_prefix: bytes, metered: bool
) -> None:
    ledger = Ledger.initialize(tmp_path / "stream-failure.sqlite3", POLICY_SHA)
    events = []
    errors = []
    sent = []

    @contextmanager
    def connection(_deadline: float):
        yield None

    class Stream(BytesIO):
        status = 200

        def getheader(self, *_):
            return "text/event-stream"

    def send(*_args, before_send):
        before_send()
        sent.append(True)
        error = {"message": "synthetic-private-error-canary"}
        event = {"type": event_type}
        if event_type == "response.failed":
            event["response"] = {
                "model": MODEL,
                "reasoning": {"effort": EFFORT},
                "max_output_tokens": OUTPUT_LIMIT,
                "error": error,
            }
            if metered:
                event["response"]["usage"] = {
                    "input_tokens": 123,
                    "output_tokens": 1,
                    "total_tokens": 124,
                }
        else:
            event["error"] = error
        return Stream(data_prefix + json.dumps(event).encode() + b"\n\n")

    relay = SimpleNamespace(
        prompt="Synthetic task",
        count=0,
        bytes=0,
        history=flash_transport._History(),
        compaction=None,
        deadline=time.monotonic() + 10,
        cancelled=lambda: False,
        provider_denied=False,
        provider_stream_failed=False,
        request_limit=8,
        attest_history=False,
        client=SimpleNamespace(connection=connection, send=send),
        ledger=ledger,
        slot="synthetic",
        phase="preflight",
        append=lambda **event: events.append(event),
    )
    handler = _handler_for(relay, _request(), errors=errors)
    handler.do_POST()
    assert not handler.wfile.getvalue()
    _handler_for(relay, _request(), errors=errors).do_POST()
    assert errors == [400] and len(sent) == 1
    assert {
        "event": "provider_error",
        "request": 1,
        "category": "stream_error",
    } in events
    assert "synthetic-private-error-canary" not in json.dumps(events)
    totals = ledger.totals()["total"]
    assert totals["unknown"] == int(not metered)
    if metered:
        assert totals["measured"] == 1 and totals["input"] == 123
    else:
        assert totals["upper_nano"] == RESERVATION


@pytest.mark.parametrize(
    "task", ["Synthetic task", "Synthetic task\n\nComplete Oracle clause π.\n"]
)
@pytest.mark.parametrize("continuation", ["valid", "stale", "mutated", "blank"])
def test_compaction_preserves_exact_summary_bytes(
    tmp_path: Path, compact_frames: tuple[str, str], task: str, continuation: str
) -> None:
    instruction, prefix = compact_frames
    events = []
    forwarded = []
    compacted = []
    errors = []
    first = "  First synthetic recap.\nMore text.  \n"
    second = " \n\t " if continuation == "blank" else "\n Second recap.\nLast line.  "
    recaps = iter([first, second])
    ledger = Ledger.initialize(tmp_path / "local.sqlite3", POLICY_SHA)

    @contextmanager
    def connection(_deadline: float):
        yield None

    class Stream(BytesIO):
        status = 200

        def getheader(self, *_):
            return "text/event-stream"

    def send(*args, before_send: Callable[[], None]):
        before_send()
        body = json.loads(args[-1])
        forwarded.append(body)
        items = (
            []
            if body["tools"]
            else list(_compacted_items(next(recaps), str(len(forwarded))))
        )
        if items:
            compacted.append(items)
        done = [
            {"type": "response.output_item.done", "output_index": index, "item": item}
            for index, item in enumerate(items)
        ]
        event = {
            "type": "response.completed",
            "response": {
                "model": MODEL,
                "reasoning": {"effort": EFFORT},
                "max_output_tokens": OUTPUT_LIMIT,
                "output": items[-1:],
                "usage": {"input_tokens": 123, "output_tokens": 1, "total_tokens": 124},
            },
        }
        return Stream(
            "".join(
                "data: " + json.dumps(frame) + "\n\n" for frame in [*done, event]
            ).encode()
        )

    relay = SimpleNamespace(
        prompt=task,
        count=0,
        bytes=0,
        history=flash_transport._History(),
        compaction=None,
        deadline=time.monotonic() + 10,
        cancelled=lambda: False,
        provider_denied=False,
        provider_stream_failed=False,
        request_limit=8,
        attest_history=False,
        client=SimpleNamespace(connection=connection, send=send),
        ledger=ledger,
        slot="synthetic",
        phase="preflight",
        append=lambda **event: events.append(event),
    )

    relay.verify_item = MethodType(flash_transport._Relay.verify_item, relay)

    def post(recap: str | None = None, *, compact: bool = False) -> None:
        request = _request(task)
        inputs = [_user(task)]
        if recap is not None:
            inputs.append(_user(prefix + recap))
        if compact:
            request["tools"] = []
            inputs.append(_user(instruction))
        request["input"] = inputs
        _handler_for(relay, request, errors=errors).do_POST()

    post()
    post(compact=True)
    assert relay.compaction.summary == first
    post(first)
    post(first, compact=True)
    if continuation == "blank":
        assert relay.compaction is None
        post(first)
        assert ledger.records()[-1]["outcome"] == "invalid_compaction_summary"
    elif continuation == "stale":
        post(first)
    elif continuation == "mutated":
        post(second + " ")
    else:
        post(second)
        outgoing = forwarded[-1]["input"]
        assert outgoing == [
            _user(task),
            *compacted[1],
            _user(flash_transport._CONTINUE_TASK),
        ]
    assert forwarded[2]["input"] == [
        _user(task),
        *compacted[0],
        _user(flash_transport._CONTINUE_TASK),
    ]
    assert errors == ([] if continuation == "valid" else [400])
    assert len(forwarded) == (5 if continuation == "valid" else 4)
    assert events[5]["summary_sha256"] == checksum(first.encode())
    assert first not in json.dumps(events) and second not in json.dumps(events)
    assert verify_gateway(
        events, ledger.records(), checksum(task.encode())
    ).terminals == len(forwarded)
