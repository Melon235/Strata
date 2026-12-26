"""P2.4 fail-closed paths without Docker, credentials or a native subprocess."""

from __future__ import annotations

import json
import shutil
import time
from contextlib import nullcontext
from dataclasses import asdict, replace
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from eval.flash import transport
from eval.flash.budget import (
    CAP,
    OUTPUT_LIMIT,
    POLICY_SHA,
    REQUEST_LIMIT,
    RESERVATION,
    Ledger,
    Usage,
)
from eval.flash.provider import EFFORT, MODEL
from eval.flash24 import protocol, runner
from eval.flash24.bank import (
    CASE_IDS,
    Materials,
    Profile,
    ReceiptPin,
    authorized_inputs,
)
from eval.oracle.bank import Artifact, Bank, Case
from eval.oracle.workspace import make_solver_commit
from eval.pilot.protocol import Slot, checksum

_DIGEST = "1" * 64


def _profile() -> Profile:
    return Profile(
        format="strata-p24-bank-1",
        material_sha256=_DIGEST,
        blind_sha256=_DIGEST,
        evidence_sha256=_DIGEST,
        cold=ReceiptPin(id="a" * 32, sha256=_DIGEST),
        warm=ReceiptPin(id="b" * 32, sha256=_DIGEST),
        target_leaves={},
    )


def _cases() -> list[Case]:
    result = []
    for order, case_id in enumerate(CASE_IDS):
        stub = Artifact(path=f"cases/{case_id}/stub", sha256=_DIGEST)
        result.append(
            Case.model_validate(
                {
                    "id": case_id,
                    "category": "B" if order % 2 == 0 else "C",
                    "toolchain": {
                        "image": f"sha256:{_DIGEST}",
                        "platform": "linux/amd64",
                        "go_version": "go1.26.2",
                    },
                    "snapshot": stub,
                    "prompt": stub,
                    "provenance": stub,
                    "evidence_files": [stub, stub],
                    "reference_patch": stub,
                    "wrong_patch": stub,
                    "allowed": ["decision.go"],
                    "public": {
                        "package": "example.local/fixture",
                        "run": None,
                        "expected": ["TestPublic"],
                    },
                    "hidden": {
                        "package": "example.local/fixture",
                        "run": "^TestHidden$",
                        "expected": [
                            "TestHidden",
                            "TestHidden/boundary",
                        ],
                    },
                    "hidden_files": [
                        {"destination": "private_test.go", "artifact": stub}
                    ],
                }
            )
        )
    return result


def test_p24_profile_is_explicit_and_historical_bank_contract_is_preserved():
    cases = _cases()
    modern = Materials(version=2, cases=tuple(cases))
    assert tuple(case.id for case in modern.cases) == CASE_IDS
    with pytest.raises(ValidationError, match="all three categories"):
        Bank.model_validate_json(modern.model_dump_json())
    old = Bank(
        version=2, cases=(cases[0].model_copy(update={"category": "A"}), *cases[1:])
    )
    with pytest.raises(ValidationError, match="exact 2B2C"):
        Materials.model_validate_json(old.model_dump_json())
    with pytest.raises(ValidationError, match="fixed four cases"):
        Materials(version=2, cases=tuple(reversed(cases)))
    unversioned = _profile().model_dump(exclude={"format"})
    with pytest.raises(ValidationError, match="format"):
        Profile.model_validate(unversioned)


def test_frozen_crossover_has_sixteen_unique_slots():
    expected = [
        (f"Q{q:02d}", r, arm)
        for r in (1, 2)
        for q in (1, 2, 3, 4)
        for arm in (("native", "oracle") if q % 2 == r % 2 else ("oracle", "native"))
    ]
    assert [(slot.case, slot.round, slot.arm) for slot in protocol.SLOTS] == expected
    assert [slot.order for slot in protocol.SLOTS] == list(range(1, 17))
    assert len({slot.slug for slot in protocol.SLOTS}) == 16


def test_ledger_prefix_checks_actual_rows_and_refuses_new_preflights(monkeypatch):
    initial = [{"phase": "preflight", "charge": 5, "detail": "original"}]
    monkeypatch.setattr(protocol, "BASELINE_COUNT", 1)
    monkeypatch.setattr(protocol, "BASELINE_USED", 5)
    monkeypatch.setattr(protocol, "PREFIX", checksum(protocol.canonical(initial)))
    protocol.check_prefix([*initial, {"phase": "formal", "charge": RESERVATION}])
    with pytest.raises(ValueError, match="ledger prefix"):
        protocol.check_prefix([{**initial[0], "detail": "changed with same charge"}])
    with pytest.raises(ValueError, match="ledger prefix"):
        protocol.check_prefix([*initial, {"phase": "preflight", "charge": 0}])
    with pytest.raises(ValueError, match="ledger prefix"):
        protocol.check_prefix([*initial, {"phase": "formal", "charge": protocol.CAP}])


@pytest.fixture
def dry_run(tmp_path: Path, monkeypatch) -> protocol.Run:
    monkeypatch.setattr(protocol, "BASELINE_COUNT", 0)
    monkeypatch.setattr(protocol, "BASELINE_USED", 0)
    monkeypatch.setattr(protocol, "PREFIX", checksum(protocol.canonical([])))
    monkeypatch.setattr(runner, "BASELINE_COUNT", 0)
    ledger = Ledger.initialize(tmp_path / "budget.sqlite3", POLICY_SHA)
    inputs = tmp_path / "frozen/inputs"
    inputs.mkdir(parents=True)
    files = {}
    for slot in protocol.SLOTS[:8]:
        payload = f"offline test {slot.case}-{slot.arm}\n".encode()
        (tmp_path / "frozen" / slot.input_path).write_bytes(payload)
        files[slot.input_path] = checksum(payload)
    freeze = protocol.Protocol(
        format="strata-p24-run-1",
        purpose="rehearsal",
        bank_path=str(tmp_path),
        blind_path=str(tmp_path),
        profile=_profile(),
        round_sha256=_DIGEST,
        admission=protocol.admission(),
        runtime={},
        entry_sources={},
        execution=protocol.execution(),
        client={},
        schedule=tuple(asdict(slot) for slot in protocol.SLOTS),
        start_heads=dict.fromkeys(CASE_IDS, "a" * 40),
        attachments=files,
    )
    return protocol.Run(
        tmp_path, _DIGEST, ledger, freeze, Materials(version=2, cases=tuple(_cases()))
    )


def _start(run: protocol.Run, position: int) -> Path:
    path = run.root / "trials" / protocol.SLOTS[position].slug
    path.mkdir(parents=True)
    return path


def test_incomplete_started_slot_is_archived_once_and_only_explicitly_closed(dry_run):
    factory = Mock()
    output = _start(dry_run, 0)
    stopped = runner.solve(dry_run, factory)
    assert stopped["state"] == "paused" and stopped["started"] == 1
    original = (output / "run.json").read_bytes()
    assert runner.solve(dry_run, factory) == stopped
    assert (output / "run.json").read_bytes() == original
    assert not (dry_run.root / "trials" / protocol.SLOTS[1].slug).exists()
    with pytest.raises(ValueError, match="resume must"):
        runner.solve(dry_run, factory, resume="2" * 64)
    with pytest.raises(ValueError, match="before judge access"):
        runner.score(dry_run)
    with pytest.raises(ValueError, match="exact paused run digest"):
        runner.close_paused(dry_run, "3" * 64)
    assert (
        runner.close_paused(dry_run, stopped["acknowledge"])["reason"]
        == "operator_closed"
    )
    assert runner.solve(dry_run, factory)["state"] == "closed"
    factory.assert_not_called()
    result = runner.audit(dry_run)
    assert result["trials"][0]["status"] == "tool_or_environment_error"
    assert all(row["status"] == "missing" for row in result["trials"][1:])
    assert result["decision"]["unresolved_runs"] == 16


def test_prefix_hole_never_authenticates(dry_run):
    _start(dry_run, 1)
    factory, approval = Mock(), Mock()
    with pytest.raises(ValueError, match="not a prefix"):
        runner.solve(dry_run, factory, authorize=approval)
    factory.assert_not_called()
    approval.assert_not_called()


def test_out_of_order_reservation_never_authenticates(dry_run):
    for position in (0, 1):
        _start(dry_run, position)
    dry_run.ledger.reserve(protocol.SLOTS[1].slug, "formal", _DIGEST)
    dry_run.ledger.reserve(protocol.SLOTS[0].slug, "formal", _DIGEST)
    factory, approval = Mock(), Mock()
    with pytest.raises(ValueError, match="original slot order"):
        runner.solve(dry_run, factory, authorize=approval)
    factory.assert_not_called()
    approval.assert_not_called()


def test_budget_stop_requires_no_client_or_service(dry_run, monkeypatch):
    monkeypatch.setattr(runner, "CAP", RESERVATION - 1)
    client, factory, approval = Mock(), Mock(), Mock()
    monkeypatch.setattr(runner, "frozen_client", client)
    assert runner.solve(dry_run, factory, authorize=approval) == {
        "state": "closed",
        "reason": "budget",
        "started": 0,
    }
    assert dry_run.ledger.records() == []
    for callback in (client, factory, approval):
        callback.assert_not_called()


def test_pending_reservation_is_conservative_and_missing_settlement_trace_stops(
    dry_run,
):
    output = _start(dry_run, 0)
    slot = protocol.SLOTS[0]
    row, _ = dry_run.ledger.reserve(slot.slug, "formal", _DIGEST)
    with pytest.raises(ValueError, match="no recoverable gateway"):
        runner._trace(dry_run, slot, dry_run.ledger.records())
    protocol.write_record(output / "launch.json", {"scope": "strata-flash-" + "a" * 32})
    assert runner._trace(dry_run, slot, dry_run.ledger.records()) == (0, 0, None)
    assert dry_run.ledger.totals()["total"]["upper_nano"] == RESERVATION
    dry_run.ledger.finish(
        row, 200, "response.completed", Usage(10, 0, 10, True), "deepseek-flash"
    )
    with pytest.raises(ValueError, match="no recoverable gateway"):
        runner._trace(dry_run, slot, dry_run.ledger.records())


def test_gateway_mismatch_stops_before_checking_capacity(dry_run, monkeypatch):
    output = _start(dry_run, 0)
    slot = protocol.SLOTS[0]
    dry_run.ledger.reserve(slot.slug, "formal", _DIGEST)
    (output / "gateway.jsonl").write_text('{"event":"http","request":1,"status":200}\n')
    monkeypatch.setattr(runner, "CAP", RESERVATION - 1)
    factory = Mock()
    with pytest.raises(ValueError, match="gateway evidence differs"):
        runner.solve(dry_run, factory)
    factory.assert_not_called()
    assert not (dry_run.root / "solve-closed.json").exists()


def test_contract_error_permanently_closes_without_more_requests(dry_run):
    output = _start(dry_run, 0)
    protocol.write_record(output / "launch.json", {"scope": "strata-flash-" + "a" * 32})
    protocol.write_record(output / "process.json", {"scope_stopped": True})
    (output / "gateway.jsonl").write_text(
        '{"event":"local_rejection","reason":"prior_context"}\n'
    )
    factory = Mock()
    assert runner.solve(dry_run, factory)["reason"] == "request_contract"
    assert runner.solve(dry_run, factory)["state"] == "closed"
    factory.assert_not_called()


def test_pending_active_scope_stops_before_any_new_dispatch(dry_run, monkeypatch):
    output = _start(dry_run, 0)
    protocol.write_record(output / "launch.json", {"scope": "strata-flash-" + "a" * 32})
    active = Mock(side_effect=RuntimeError("native scope is still active"))
    monkeypatch.setattr(runner, "require_inactive_scope", active)
    factory = Mock()
    with pytest.raises(RuntimeError, match="still active"):
        runner.solve(dry_run, factory)
    active.assert_called_once_with(output, confirm=True)
    factory.assert_not_called()


def test_formal_entry_rejects_rehearsal_root_before_reading_its_bundle(dry_run):
    with pytest.raises(ValueError, match="singleton Round 2 root"):
        protocol.open_run(
            dry_run.root, dry_run.digest, dry_run.ledger, purpose="formal"
        )


def test_cancelled_unsent_reservation_is_not_a_dispatch(dry_run):
    output = _start(dry_run, 0)
    slot = protocol.SLOTS[0]
    row, ordinal = dry_run.ledger.reserve(slot.slug, "formal", _DIGEST)
    dry_run.ledger.cancel_unsent(row)
    event = {
        "event": "local_cancellation",
        "request": ordinal,
        "reservation": row,
        "sha256": _DIGEST,
        "prompt_sha256": dry_run.protocol.attachments[slot.input_path],
        "reason": "caller_interrupted",
    }
    (output / "gateway.jsonl").write_text(json.dumps(event) + "\n")
    assert runner._trace(dry_run, slot, dry_run.ledger.records()) == (0, 0, None)
    stats = runner.audit(dry_run)["formal_trace"]
    assert stats == {
        "reservations": 1,
        "requests": 0,
        "cancelled_unsent": 1,
        "unknown": 0,
        "dispatches": 0,
        "terminals": 0,
    }
    assert dry_run.ledger.totals()["total"]["upper_nano"] == 0


class _RequestReader(BytesIO):
    def __init__(self, wire: bytes, fault: str):
        super().__init__(wire)
        self.fault = fault

    def readline(self, size: int = -1) -> bytes:
        if self.fault == "header_reset" and self.tell():
            raise ConnectionResetError
        return super().readline(size)

    def read(self, size: int = -1) -> bytes:
        if self.fault == "body_reset":
            raise ConnectionResetError
        return super().read(size)


class _LocalRequest:
    """StreamRequestHandler socket interface backed entirely by memory."""

    def __init__(self, reader: _RequestReader):
        self.reader = reader

    def makefile(self, _mode: str, _buffering: int) -> _RequestReader:
        return self.reader

    def sendall(self, _payload: bytes) -> None:
        pass

    def settimeout(self, _seconds: float) -> None:
        pass

    def shutdown(self, _direction: int) -> None:
        pass

    def close(self) -> None:
        pass


def _local_request(
    run: protocol.Run, slot: Slot, output: Path, fault: str, *, dispatched: int = 0
) -> list[dict[str, Any]]:
    prompt = (run.root / "frozen" / slot.input_path).read_text()
    payload = json.dumps(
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
                for name in transport.TOOLS
            ],
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "Unapproved fixture text"
                            if fault == "contract"
                            else prompt,
                        }
                    ],
                }
            ],
        }
    ).encode()
    header = (
        "POST /v1/responses HTTP/1.0\r\n"
        f"Content-Length: {len(payload) + (fault == 'short_read')}\r\n\r\n"
    ).encode()
    relay = object.__new__(transport._Relay)
    relay.RequestHandlerClass = transport._Handler
    relay.get_request = lambda: (
        _LocalRequest(_RequestReader(header + payload, fault)),
        None,
    )
    relay.output = output
    relay.prompt = prompt
    relay.count = dispatched
    relay.provider_denied = relay.provider_stream_failed = False
    relay.request_limit = REQUEST_LIMIT
    relay.cancelled = lambda: False
    relay.deadline = time.monotonic() + 20
    relay.history = transport._History()
    relay.compaction = None
    relay.bytes = 0
    relay.slot = slot.slug
    relay.phase = "formal"
    relay.ledger = run.ledger
    relay.client = Mock()
    relay.client.connection.side_effect = (
        (lambda _deadline: nullcontext(object()))
        if fault == "reserve"
        else AssertionError("locally rejected request must stop before connecting")
    )
    relay._handle_request_noblock()
    relay.client.send.assert_not_called()
    assert relay.client.connection.call_count == (fault == "reserve")
    return [
        json.loads(line)
        for line in (output / "gateway.jsonl").read_bytes().splitlines()
    ]


def _failed_process(output: Path, slot: Slot) -> None:
    protocol.write_record(output / "launch.json", {"scope": "strata-flash-" + "a" * 32})
    protocol.write_record(
        output / "process.json",
        {"returncode": 1, "timed_out": False, "scope_stopped": True},
    )
    protocol.write_record(
        output / "client-diagnostics.json", {"preexecution_rejections": 0}
    )
    (output / "client.jsonl").write_text(
        json.dumps({"type": "thread.started", "thread_id": slot.slug})
        + "\n"
        + json.dumps({"type": "turn.failed"})
        + "\n"
    )


@pytest.fixture
def controlled_start(dry_run, monkeypatch):
    source = dry_run.root / "fixture"
    source.mkdir()
    (source / "decision.go").write_text("package fixture\n")
    make_solver_commit(source)
    head = protocol.clean_head(source)

    def export(_bank, _case, output):
        shutil.copytree(source, output / "source")

    monkeypatch.setattr(runner, "_export", export)
    monkeypatch.setattr(runner, "rootfs_for", lambda _: Path("/synthetic"))
    monkeypatch.setattr(runner, "frozen_client", lambda _: object())
    run = replace(
        dry_run,
        protocol=dry_run.protocol.model_copy(
            update={"start_heads": dict.fromkeys(CASE_IDS, head)}
        ),
    )
    return run, export


@pytest.mark.parametrize(
    "already_started", [False, True], ids=["first-run", "recovery"]
)
@pytest.mark.parametrize(
    ("fault", "event"),
    [
        ("short_read", "request_body_read"),
        ("body_reset", "request_body_read"),
        ("header_reset", "gateway_handler_failure"),
    ],
)
def test_local_disconnect_pauses_then_resumes_only_unused_slot(
    controlled_start, monkeypatch, already_started, fault, event
):
    run, export = controlled_start
    first, second = protocol.SLOTS[:2]
    launched = []
    factory, authorize = Mock(), Mock()

    def fail(output, slot, kind):
        events = _local_request(run, slot, output, kind)
        assert events[-1]["reason"] == (event if kind == fault else "authorized_prompt")
        _failed_process(output, slot)

    def native(
        _client,
        _rootfs,
        _control,
        _work,
        output,
        _prompt,
        _transport,
        _ledger,
        slug,
        _phase,
    ):
        launched.append(slug)
        slot = first if slug == first.slug else second
        fail(output, slot, fault if slot == first else "contract")
        return False

    monkeypatch.setattr(runner, "run_native", native)
    if already_started:
        output = _start(run, 0)
        export(None, None, output / "export")
        fail(output, first, fault)
    paused = runner.solve(run, factory, authorize=authorize)
    assert paused["state"] == "paused" and paused["reason"] == "native_interrupted"
    assert paused["started"] == 1
    assert run.ledger.records() == []
    assert not (run.root / "solve-closed.json").exists()
    assert launched == ([] if already_started else [first.slug])
    output = run.root / "trials" / first.slug
    saved = {
        name: (output / name).read_bytes()
        for name in ("gateway.jsonl", "pause.json", "run.json")
    }
    with pytest.raises(ValueError, match="before judge access"):
        runner.score(run)
    assert runner.solve(run, factory, authorize=authorize) == paused
    with pytest.raises(ValueError, match="resume must"):
        runner.solve(run, factory, resume="0" * 64, authorize=authorize)
    assert factory.call_count == authorize.call_count == int(not already_started)
    resumed = runner.solve(
        run, factory, resume=paused["acknowledge"], authorize=authorize
    )
    assert resumed == {"state": "closed", "reason": "request_contract", "started": 2}
    assert launched == ([second.slug] if already_started else [first.slug, second.slug])
    assert all((output / name).read_bytes() == body for name, body in saved.items())
    assert run.ledger.records() == []
    assert runner.solve(run, factory, authorize=authorize) == resumed
    assert len(launched) == factory.call_count == authorize.call_count


def _settled_dispatches(run, slot, output, count, *, metered):
    prompt_sha = run.protocol.attachments[slot.input_path]
    with (output / "gateway.jsonl").open("a", encoding="utf-8") as stream:

        def append(**event):
            stream.write(json.dumps(event) + "\n")

        for _ in range(count):
            row, ordinal = run.ledger.reserve(slot.slug, "formal", _DIGEST)
            usage = Usage(10, 0, 10, True) if metered else None
            run.ledger.finish(row, 200, "response.completed", usage, MODEL)
            append(
                event="dispatch",
                request=ordinal,
                reservation=row,
                sha256=_DIGEST,
                prompt_sha256=prompt_sha,
                model=MODEL,
                effort=EFFORT,
                max_output_tokens=OUTPUT_LIMIT,
                tools=list(transport.TOOLS),
            )
            append(event="http", request=ordinal, status=200)
            append(
                event="terminal",
                request=ordinal,
                outcome="response.completed",
                model=MODEL,
                metered=metered,
            )


@pytest.mark.parametrize(
    "unsent", [False, True], ids=["96-dispatches", "96-reservations"]
)
def test_local_limit_pauses_with_affordable_round(
    controlled_start, monkeypatch, unsent
):
    run, _ = controlled_start
    first, second = protocol.SLOTS[:2]
    output = _start(run, 0)
    dispatched = REQUEST_LIMIT - int(unsent)
    _settled_dispatches(run, first, output, dispatched, metered=True)
    if unsent:
        row, ordinal = run.ledger.reserve(first.slug, "formal", _DIGEST)
        run.ledger.cancel_unsent(row)
        with (output / "gateway.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    {
                        "event": "local_cancellation",
                        "request": ordinal,
                        "reservation": row,
                        "sha256": _DIGEST,
                        "prompt_sha256": run.protocol.attachments[first.input_path],
                        "reason": "caller_interrupted",
                    }
                )
                + "\n"
            )
    events = _local_request(
        run, first, output, "reserve" if unsent else "count", dispatched=dispatched
    )
    assert events[-1]["reason"] == "budget_or_request_limit"
    assert run.ledger.totals()["total"]["upper_nano"] + RESERVATION <= CAP
    _failed_process(output, first)
    factory = Mock()
    paused = runner.solve(run, factory)
    assert paused["state"] == "paused" and paused["reason"] == "slot_request_limit"
    row = runner.audit(run)["trials"][0]
    assert row["stop_reason"] == "slot_request_limit"
    assert row["runtime"]["dispatches"] == dispatched
    assert row["runtime"]["reservations"] == REQUEST_LIMIT
    assert len(run.ledger.records()) == REQUEST_LIMIT
    with pytest.raises(ValueError, match="before judge access"):
        runner.score(run)
    assert runner.solve(run, factory) == paused
    factory.assert_not_called()

    def native(
        _client,
        _rootfs,
        _control,
        _work,
        next_output,
        _prompt,
        _transport,
        _ledger,
        slug,
        _phase,
    ):
        assert slug == second.slug
        _local_request(run, second, next_output, "contract")
        _failed_process(next_output, second)
        return False

    monkeypatch.setattr(runner, "run_native", native)
    assert (
        runner.solve(run, factory, resume=paused["acknowledge"])["reason"]
        == "request_contract"
    )
    factory.assert_called_once()
    assert len(run.ledger.records()) == REQUEST_LIMIT


def test_round_amount_limit_is_permanent_before_slot_count_is_full(dry_run):
    first = protocol.SLOTS[0]
    output = _start(dry_run, 0)
    dispatched = CAP // RESERVATION
    assert dispatched < REQUEST_LIMIT
    _settled_dispatches(dry_run, first, output, dispatched, metered=False)
    # A transient short read before the real stop must not mask the amount limit.
    _local_request(dry_run, first, output, "short_read", dispatched=dispatched)
    events = _local_request(dry_run, first, output, "reserve", dispatched=dispatched)
    assert events[-1]["reason"] == "budget_or_request_limit"
    _failed_process(output, first)
    factory = Mock()
    assert runner.solve(dry_run, factory) == {
        "state": "closed",
        "reason": "budget",
        "started": 1,
    }
    assert runner.audit(dry_run)["trials"][0]["stop_reason"] == "budget"
    assert len(dry_run.ledger.records()) == dispatched
    factory.assert_not_called()


def test_unsubstantiated_limit_does_not_borrow_later_slots_charges(dry_run):
    second = protocol.SLOTS[1]
    output = _start(dry_run, 0)
    later = _start(dry_run, 1)
    (output / "gateway.jsonl").write_text(
        '{"event":"local_rejection","reason":"budget_or_request_limit"}\n'
    )
    _settled_dispatches(dry_run, second, later, CAP // RESERVATION, metered=False)
    factory = Mock()
    with pytest.raises(ValueError, match="no matching reservation or budget evidence"):
        runner.solve(dry_run, factory)
    assert not (dry_run.root / "solve-closed.json").exists()
    factory.assert_not_called()


def test_disconnect_does_not_mask_later_contract_rejection(dry_run):
    slot = protocol.SLOTS[0]
    output = _start(dry_run, 0)
    _local_request(dry_run, slot, output, "short_read")
    events = _local_request(dry_run, slot, output, "contract")
    assert [event["reason"] for event in events] == [
        "request_body_read",
        "authorized_prompt",
    ]
    _failed_process(output, slot)
    factory = Mock()
    assert runner.solve(dry_run, factory) == {
        "state": "closed",
        "reason": "request_contract",
        "started": 1,
    }
    assert dry_run.ledger.records() == []
    factory.assert_not_called()


@pytest.mark.parametrize("tamper", ["extra-context", "only-input", "input-and-sidecar"])
def test_oracle_input_recheck_rejects_unapproved_text(tmp_path, tamper):
    (root := tmp_path / "bank").mkdir(mode=0o700)
    (blind := tmp_path / "blind").mkdir(mode=0o700)
    cases = []
    projection: dict[str, Any] = {"format": 1, "cases": []}
    for position, case in enumerate(_cases()):
        folder = root / "cases" / case.id
        folder.mkdir(parents=True)
        mirror = blind / case.id
        mirror.mkdir()
        (folder / "evidence").mkdir()
        task = f"Task {case.id}\n"
        parent = f"### Rule {case.id}\n"
        path = "README.md" if case.category == "B" else "design.md"
        label = (
            f"Kubernetes Enhancements, KEP-99123, Rule {case.id} ({'1' * 12})"
            if case.category == "B"
            else f"Fictional operational design, Design Details, Rule {case.id}"
        )
        prefix = f"cases/{case.id}"
        for name, value in {
            "task.md": task,
            "start.tar.gz": "fixture",
            "native.txt": task,
            "parent.md": parent,
            f"evidence/{path}": parent,
            "oracle.txt": task
            + f"\nDesign reference\n{label}\n\n"
            + parent
            + (
                "extra authorization\n"
                if position == 0 and tamper == "extra-context"
                else ""
            ),
        }.items():
            (folder / name).write_text(value)
        for name in ("task.md", "start.tar.gz"):
            (mirror / name).write_bytes((folder / name).read_bytes())
        construction = {
            "id": case.id,
            "category": case.category,
            "allowed": list(case.allowed),
            "source": {
                "synthetic": case.category == "C",
                "lines": [1, 1],
                "path": "keps/sig-apps/99123-fixture",
                "status": "implemented",
                "repository": "kubernetes/enhancements",
                "commit": "1" * 40,
            },
            "parent": Artifact.capture(root, f"{prefix}/parent.md").model_dump(),
            "inputs": [
                Artifact.capture(root, f"{prefix}/{arm}.txt").model_dump()
                for arm in ("native", "oracle")
            ],
        }
        protocol.write_record(folder / "construction.json", construction)
        protocol.write_record(
            folder / "provenance.json",
            {
                **construction,
                "original_construction": Artifact.capture(
                    root, f"{prefix}/construction.json"
                ).model_dump(),
            },
        )
        if position == 0 and tamper != "extra-context":
            with (folder / "oracle.txt").open("a") as changed:
                changed.write("superfluous alternate instruction\n")
            if tamper == "input-and-sidecar":
                construction["inputs"][1] = Artifact.capture(
                    root, f"{prefix}/oracle.txt"
                ).model_dump()
                (folder / "construction.json").write_text(json.dumps(construction))
        cases.append(
            case.model_copy(
                update={
                    "prompt": Artifact.capture(root, f"{prefix}/task.md"),
                    "snapshot": Artifact.capture(root, f"{prefix}/start.tar.gz"),
                    "provenance": Artifact.capture(root, f"{prefix}/provenance.json"),
                }
            )
        )
        projection["cases"].append(
            {
                "id": case.id,
                "allowed": list(case.allowed),
                "prompt": Artifact.capture(blind, f"{case.id}/task.md").model_dump(),
                "snapshot": Artifact.capture(
                    blind, f"{case.id}/start.tar.gz"
                ).model_dump(),
            }
        )
    raw = json.dumps(projection).encode()
    (blind / "manifest.json").write_bytes(raw)
    with pytest.raises(
        ValueError,
        match="extra context" if tamper == "extra-context" else "artifact digest",
    ):
        authorized_inputs(
            root,
            blind,
            _profile().model_copy(update={"blind_sha256": checksum(raw)}),
            Materials(version=2, cases=tuple(cases)),
        )
