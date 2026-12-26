"""Exercise recovery and archived evidence using only synthetic files and SQLite."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from eval.flash import preflight, replay
from eval.flash.budget import (
    INPUT_BOUND,
    OUTPUT_LIMIT,
    PEAK_CACHED,
    PEAK_INPUT,
    POLICY,
    POLICY_SHA,
    RESERVATION,
    Ledger,
    Usage,
)
from eval.flash.evidence import summarize_traces, verify_gateway
from eval.flash.provider import EFFORT, MODEL, RESPONSES
from eval.flash.transport import TOOLS
from eval.pilot.preflight import SYNTHETIC_PROMPT, load_events
from eval.pilot.protocol import Slot, checksum
from eval.pilot.runtime import sha_file, write_json

_PROMPT = b"Synthetic replay input"
_SEAL = "synthetic-seal"
_VERSION = "go1.19.5"
_PREFLIGHT = f"preflight-synthetic-{_VERSION}"
_USAGE = Usage(100, 64, 20, True)
_READ_FROZEN = replay.read_frozen


@dataclass
class ReplayFixture:
    root: Path
    ledger: Ledger
    slots: list[Slot]
    protocol: dict[str, Any]
    seal: str = _SEAL

    def output(self, slot: Slot) -> Path:
        return self.root / "trials" / slot.slug

    def request(
        self,
        slug: str,
        *,
        phase: str = "formal",
        status: int | None = 200,
        usage: Usage = _USAGE,
    ) -> list[dict[str, Any]]:
        record_id, _ = self.ledger.reserve(slug, phase, checksum(slug.encode()))
        if status is not None:
            self.ledger.finish(
                record_id,
                status,
                "response.completed" if status == 200 else "provider_http_error",
                usage if status == 200 else None,
                MODEL if status == 200 else None,
            )
        return [r for r in self.ledger.records() if r["slot"] == slug]

    def start(
        self, slot: Slot, batch: list[dict[str, Any]], *, completed: bool = True
    ) -> Path:
        output = self.output(slot)
        (output / "export/source").mkdir(parents=True)
        write_json(
            output / "start.json",
            {
                "slot": asdict(slot),
                "protocol_sha256": self.seal,
                "head": "test-head",
                "prompt_sha256": checksum(_PROMPT),
            },
        )
        _log(output / "gateway.jsonl", _gateway(batch, _PROMPT))
        if completed:
            _process(output, slot.slug, success=all(r["http"] == 200 for r in batch))
        return output


def _log(path: Path, events: list[dict[str, Any]]) -> None:
    path.write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )


def _gateway(batch: list[dict[str, Any]], prompt: bytes) -> list[dict[str, Any]]:
    events = []
    for record in batch:
        ordinal = record["ordinal"]
        events.append(
            {
                "event": "dispatch",
                "request": ordinal,
                "reservation": record["id"],
                "sha256": record["digest"],
                "prompt_sha256": checksum(prompt),
                "model": MODEL,
                "effort": EFFORT,
                "tools": list(TOOLS),
                "max_output_tokens": OUTPUT_LIMIT,
            }
        )
        if record["http"] is not None:
            events.append(
                {"event": "http", "request": ordinal, "status": record["http"]}
            )
        if record["finished_ns"] is not None:
            events.append(
                {
                    "event": "terminal",
                    "request": ordinal,
                    "outcome": record["outcome"],
                    "model": record["model"],
                    "metered": record["input_tokens"] is not None,
                }
            )
    return events


def _process(output: Path, slug: str, *, success: bool) -> None:
    write_json(
        output / "process.json", {"returncode": int(not success), "timed_out": False}
    )
    write_json(output / "client-diagnostics.json", {"preexecution_rejections": 0})
    _log(
        output / "client.jsonl",
        [
            {"type": "thread.started", "thread_id": slug},
            {"type": "turn.completed" if success else "turn.failed"},
        ],
    )


@pytest.fixture
def image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ReplayFixture:
    ledger = Ledger.initialize(tmp_path / "budget.sqlite3", POLICY_SHA)
    slots = [Slot(1, "Q01", 1, "native"), Slot(2, "Q01", 1, "oracle")]
    protocol = {
        "schedule": [asdict(slot) for slot in slots],
        "cases": {"Q01": {"category": "A", "toolchain": {"go_version": _VERSION}}},
        "preflight": "synthetic",
    }
    (tmp_path / "frozen/inputs").mkdir(parents=True)
    for slot in slots:
        (tmp_path / "frozen" / slot.input_path).write_bytes(_PROMPT)
    monkeypatch.setattr(replay, "read_frozen", lambda *_: protocol)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("recovery attempted to start a new client or access credentials")

    def fake_candidate(work: Path, output: Path, head: str) -> dict[str, Any]:
        assert head == "test-head" and work.is_dir()
        for name in ("candidate.diff", "changed.bin", "untracked.bin"):
            (output / name).write_bytes(b"")
        return {
            "patch_sha256": checksum(b""),
            "empty": True,
            "changed": [],
            "untracked": [],
        }

    for name in (
        "OfficialResponses",
        "_export",
        "frozen_client",
        "verified_bank",
        "run_native",
    ):
        monkeypatch.setattr(replay, name, forbidden)
    monkeypatch.setattr(replay, "_candidate", fake_candidate)
    return ReplayFixture(tmp_path, ledger, slots, protocol)


def _close(image: ReplayFixture) -> dict[str, Any]:
    return json.loads((image.root / "solve-closed.json").read_bytes())


@pytest.mark.parametrize("status", [200, None, 402])
def test_resume_preserves_billing_when_used_slot_directory_is_missing(
    image: ReplayFixture, status: int | None
) -> None:
    first, second = image.slots
    image.request(first.slug, status=status)
    rows = image.ledger.records()
    replay.solve(image.root, _SEAL, image.ledger)
    replay.solve(image.root, _SEAL, image.ledger)
    assert image.ledger.records() == rows
    assert not image.output(first).exists() and not image.output(second).exists()
    assert _close(image) == {
        "protocol_sha256": _SEAL,
        "reason": "provider_authorization_or_balance"
        if status == 402
        else "missing_evidence",
        "missing_slots": [first.slug],
    }


@pytest.mark.parametrize("status", [401, 402, 403])
def test_resume_replays_archived_provider_stop(
    image: ReplayFixture, status: int
) -> None:
    first, second = image.slots
    output = image.start(first, image.request(first.slug, status=status))
    replay._capture_end(output, first, _SEAL, image.ledger)
    original = (output / "run.json").read_bytes()

    replay.solve(image.root, _SEAL, image.ledger)
    replay.solve(image.root, _SEAL, image.ledger)
    assert (output / "run.json").read_bytes() == original
    assert _close(image)["reason"] == "provider_authorization_or_balance"
    assert not image.output(second).exists()
    assert len(image.ledger.records()) == 1


def test_resume_uses_denial_already_in_gateway_without_settling_pending_charge(
    image: ReplayFixture,
) -> None:
    first, second = image.slots
    rows = image.request(first.slug, status=None)
    output = image.start(first, rows, completed=False)
    _log(
        output / "gateway.jsonl",
        _gateway(rows, _PROMPT)
        + [
            {"event": "http", "request": 1, "status": 402},
        ],
    )
    replay.solve(image.root, _SEAL, image.ledger)
    assert (output / "run.json").is_file()
    assert _close(image)["reason"] == "provider_authorization_or_balance"
    assert not image.output(second).exists()
    assert image.ledger.records() == rows
    assert rows[0]["charge"] == RESERVATION and rows[0]["finished_ns"] is None


@pytest.mark.parametrize("has_next", [False, True])
@pytest.mark.parametrize("complete", [False, True])
def test_resume_captures_started_slot_before_checking_next_reservation(
    image: ReplayFixture,
    monkeypatch: pytest.MonkeyPatch,
    has_next: bool,
    complete: bool,
) -> None:
    first, second = image.slots
    if not has_next:
        image.protocol["schedule"].pop()
    _admit(image)
    rows = image.request(first.slug, status=200 if complete else None)
    output = image.start(first, rows, completed=complete)
    before = image.ledger.records()
    occupied = image.ledger.totals()["total"]["upper_nano"]
    monkeypatch.setattr(replay, "CAP", occupied + RESERVATION - 1)
    replay.solve(image.root, _SEAL, image.ledger)
    record = (output / "run.json").read_bytes()
    turn = json.loads(record)["turn"]
    assert turn["status"] == ("solved" if complete else "tool_or_environment_error")
    assert turn["accounted_nano_cny"] == rows[0]["charge"]
    assert turn["requests"] == 1
    assert _close(image)["reason"] == (
        "budget" if has_next else "scheduled_slots_complete"
    )
    assert _close(image).get("first_unstarted") == (second.slug if has_next else None)

    replay.solve(image.root, _SEAL, image.ledger)
    assert (
        output / "run.json"
    ).read_bytes() == record and image.ledger.records() == before
    assert not image.output(second).exists()


@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("complete_capture", [False, True])
def test_recovery_counts_unsent_dispatch_and_unknown_separately(
    image: ReplayFixture, cancelled: bool, complete_capture: bool
) -> None:
    _admit(image)
    slot = image.slots[0]
    rid, _ = image.ledger.reserve(slot.slug, "formal", "synthetic-body")
    if cancelled:
        image.ledger.cancel_unsent(rid)
    else:
        image.ledger.finish(rid, None, "BrokenPipeError", None, None)
    rows = replay._slot_rows(image.ledger, slot)
    output = image.start(slot, rows, completed=complete_capture)
    if cancelled:
        _log(
            output / "gateway.jsonl",
            [
                {
                    "event": "local_cancellation",
                    "request": 1,
                    "reservation": rid,
                    "sha256": "synthetic-body",
                    "prompt_sha256": checksum(_PROMPT),
                    "reason": "caller_interrupted",
                }
            ],
        )
    expected = {
        "reservations": 1,
        "requests": int(not cancelled),
        "cancelled_unsent": int(cancelled),
        "unknown": int(not cancelled),
        "dispatches": int(not cancelled),
    }
    record = replay._capture_end(output, slot, image.seal, image.ledger)
    turn = record["turn"]
    assert {key: turn[key] for key in expected} == expected
    assert ("capture_error" in turn) == (not complete_capture)
    assert turn["accounted_nano_cny"] == (0 if cancelled else RESERVATION)
    _, archived = replay._read_run(image.root, slot, image.seal, image.ledger)
    assert archived == record
    traces = summarize_traces(image.root, image.protocol, image.ledger.records())[
        "formal"
    ]
    assert {key: traces[key] for key in expected} == expected
    totals = image.ledger.totals()["formal"]
    assert {key: totals[key] for key in expected if key != "dispatches"} == {
        key: val for key, val in expected.items() if key != "dispatches"
    }


def test_recoverable_gateway_prefix_preserves_all_prior_bound_rows(
    image: ReplayFixture,
) -> None:
    slot = image.slots[0]
    image.request(slot.slug)
    rows = image.request(slot.slug, status=None)
    gateway = _gateway(rows, _PROMPT)
    original = checksum(_PROMPT)
    assert (
        verify_gateway(gateway[:-1], rows, original, recoverable_prefix=True).dispatches
        == 1
    )
    assert (
        verify_gateway(gateway, rows, original, recoverable_prefix=True).dispatches == 2
    )
    with pytest.raises(ValueError, match="gateway evidence differs"):
        verify_gateway(gateway[:-2], rows, original, recoverable_prefix=True)
    image.ledger.finish(rows[-1]["id"], 503, "provider_http_error", None, None)
    rows = replay._slot_rows(image.ledger, slot)
    gateway = _gateway(rows, _PROMPT)
    assert not verify_gateway(
        gateway[:-1], rows, original, recoverable_prefix=True
    ).provider_denied
    with pytest.raises(ValueError, match="gateway evidence differs"):
        verify_gateway(gateway[:-2], rows, original, recoverable_prefix=True)


def test_resume_recovers_later_evidence_but_never_fills_an_earlier_gap(
    image: ReplayFixture,
) -> None:
    first, second = image.slots
    rows = image.request(second.slug)
    output = image.start(second, rows)
    replay.solve(image.root, _SEAL, image.ledger)
    assert _close(image)["reason"] == "missing_evidence"
    assert _close(image)["missing_slots"] == [first.slug]
    assert not image.output(first).exists()
    assert json.loads((output / "run.json").read_bytes())["turn"]["status"] == "solved"


def test_resume_recovers_remaining_work_after_an_archived_artifact_goes_missing(
    image: ReplayFixture,
) -> None:
    first, second = image.slots
    rejected = image.start(first, image.request(first.slug, status=403))
    replay._capture_end(rejected, first, _SEAL, image.ledger)
    (rejected / "process.json").unlink()
    sealed = (rejected / "run.json").read_bytes()
    next_output = image.start(
        second, image.request(second.slug, status=None), completed=False
    )
    before = image.ledger.records()

    replay.solve(image.root, _SEAL, image.ledger)
    assert _close(image)["reason"] == "provider_authorization_or_balance"
    assert _close(image)["invalid_archives"] == [first.slug]
    assert (rejected / "run.json").read_bytes() == sealed
    assert (
        json.loads((next_output / "run.json").read_bytes())["turn"]["status"]
        == "tool_or_environment_error"
    )
    assert image.ledger.records() == before


@pytest.mark.parametrize(
    "first_trace", ["complete", "reserve-only", "dispatch", "http"]
)
def test_resume_launches_only_the_unused_slot(
    image: ReplayFixture, monkeypatch: pytest.MonkeyPatch, first_trace: str
) -> None:
    _admit(image)
    first, second = image.slots
    first_status = 200 if first_trace == "complete" else None
    first_rows = image.request(first.slug, status=first_status)
    output = image.start(first, first_rows, completed=first_status is not None)
    if first_status is not None:
        replay._capture_end(output, first, _SEAL, image.ledger)
    elif first_trace == "reserve-only":
        (output / "gateway.jsonl").unlink()
    elif first_trace == "http":
        _log(
            output / "gateway.jsonl",
            _gateway(first_rows, _PROMPT)
            + [
                {"event": "http", "request": 1, "status": 200},
            ],
        )
    sealed = (output / "run.json").read_bytes() if first_status else None
    before = image.ledger.records()
    started = []

    def run(*args: Any) -> None:
        target = args[4]
        slug = args[8]
        started.append(slug)
        _log(target / "gateway.jsonl", _gateway(image.request(slug), _PROMPT))
        _process(target, slug, success=True)

    _stub_solver(image, monkeypatch, run)

    replay.solve(image.root, _SEAL, image.ledger)
    replay.solve(image.root, _SEAL, image.ledger)
    assert started == [second.slug]
    if sealed is not None:
        assert (output / "run.json").read_bytes() == sealed
    else:
        assert (
            json.loads((output / "run.json").read_bytes())["turn"]["status"]
            == "tool_or_environment_error"
        )
        assert first_rows[0]["finished_ns"] is None
        assert first_rows[0]["charge"] == RESERVATION
    assert _close(image)["reason"] == "scheduled_slots_complete"
    assert len(image.ledger.records()) == len(before) + 1
    assert image.ledger.records()[:-1] == before


def _stub_solver(
    image: ReplayFixture, monkeypatch: pytest.MonkeyPatch, run: Callable[..., None]
) -> None:
    case = SimpleNamespace(
        id=image.slots[0].case, toolchain=SimpleNamespace(model_dump=dict)
    )
    monkeypatch.setattr(
        replay,
        "verified_bank",
        lambda *_: (image.root, SimpleNamespace(cases=[case]), None),
    )
    monkeypatch.setattr(replay, "OfficialResponses", lambda *_: object())
    monkeypatch.setattr(replay, "frozen_client", lambda *_: object())
    monkeypatch.setattr(replay, "rootfs_for", lambda *_: image.root)
    monkeypatch.setattr(
        replay,
        "_export",
        lambda _root, _case, path: (path / "source").mkdir(parents=True),
    )
    monkeypatch.setattr(replay, "_git_output", lambda *_: b"test-head\n")
    monkeypatch.setattr(replay, "run_native", run)


def _admit(image: ReplayFixture) -> Path:
    gateway = image.root / "preflight/synthetic" / _VERSION / "gateway.jsonl"
    gateway.parent.mkdir(parents=True)
    records = image.request(_PREFLIGHT, phase="preflight")
    _log(gateway, _gateway(records, SYNTHETIC_PROMPT))
    write_json(
        image.root / "frozen/preflight.json",
        {
            "proof": {
                _VERSION: {
                    "slot": _PREFLIGHT,
                    "attachments": {"gateway.jsonl": sha_file(gateway)},
                },
            }
        },
    )
    return gateway


def _seal_current(image: ReplayFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    frozen = image.root / "frozen"
    attachments = [frozen / "preflight.json", *(frozen / "inputs").glob("*.md")]
    protocol = image.protocol | {
        "model": MODEL,
        "effort": EFFORT,
        "endpoint": RESPONSES,
        "tool_names": list(TOOLS),
        "policy_sha256": POLICY_SHA,
        "budget_policy": POLICY,
        "sol_protocol_sha256": replay.SOL_PROTOCOL,
        "bank_sha256": "synthetic-bank",
        "judge_sha256": "synthetic-judge",
        "sources": replay._sources(),
        "attachments": {
            p.relative_to(frozen).as_posix(): sha_file(p) for p in attachments
        },
    }
    write_json(frozen / "protocol.json", protocol)
    image.seal = sha_file(frozen / "protocol.json")
    (frozen / "protocol.sha256").write_text(image.seal + "\n", encoding="ascii")
    monkeypatch.setattr(replay, "verified_sol", lambda **_: protocol)
    monkeypatch.setattr(replay, "SOL", image.root)
    monkeypatch.setattr(replay, "read_frozen", _READ_FROZEN)


def _change_budget_row(ledger: Ledger, record_id: int, mismatch: str) -> None:
    statements = {
        "missing": "DELETE FROM requests WHERE id=?",
        "http": "UPDATE requests SET http=503 WHERE id=?",
        "digest": "UPDATE requests SET digest='different-digest' WHERE id=?",
    }
    with closing(sqlite3.connect(ledger.path)) as connection, connection:
        assert connection.execute(statements[mismatch], (record_id,)).rowcount == 1
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def _forbid_reservations(image: ReplayFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    def reserve(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("conflicting prior evidence allowed another reservation")

    monkeypatch.setattr(image.ledger, "reserve", reserve)


@pytest.mark.parametrize("mismatch", ["missing", "http", "digest"])
@pytest.mark.parametrize("process_present", [False, True])
@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("prior_settled", [False, True])
def test_resume_stops_conflicting_gateway_before_next_slot(
    image: ReplayFixture,
    monkeypatch: pytest.MonkeyPatch,
    mismatch: str,
    process_present: bool,
    archived: bool,
    prior_settled: bool,
) -> None:
    _admit(image)
    _seal_current(image, monkeypatch)
    first, second = image.slots
    if prior_settled:
        image.request(first.slug)
    rows = image.request(first.slug, status=200 if mismatch == "digest" else 402)
    output = image.start(first, rows, completed=process_present)
    archive = output / "run.json"
    if archived:
        replay._capture_end(output, first, image.seal, image.ledger)
    sealed = archive.read_bytes() if archived else None
    gateway = (output / "gateway.jsonl").read_bytes()
    _change_budget_row(image.ledger, rows[-1]["id"], mismatch)
    before = image.ledger.records()
    _forbid_reservations(image, monkeypatch)

    replay.solve(image.root, image.seal, image.ledger)
    after_recovery = archive.read_bytes()
    replay.solve(image.root, image.seal, image.ledger)
    assert _close(image)["reason"] == "missing_evidence"
    assert _close(image)["invalid_traces"] == [first.slug]
    assert not image.output(second).exists()
    assert image.ledger.records() == before
    assert (output / "gateway.jsonl").read_bytes() == gateway
    assert archive.read_bytes() == after_recovery
    if sealed is not None:
        assert after_recovery == sealed
    else:
        assert (
            json.loads(after_recovery)["turn"]["status"] == "tool_or_environment_error"
        )


@pytest.mark.parametrize("rolled_back", [False, True])
def test_rolled_back_budget_near_cap_cannot_admit_next_slot(
    image: ReplayFixture, monkeypatch: pytest.MonkeyPatch, rolled_back: bool
) -> None:
    _admit(image)
    _seal_current(image, monkeypatch)
    first, second = image.slots
    remaining = 27_750_400_000 - image.ledger.totals()["total"]["upper_nano"]
    full, tail = divmod(remaining, RESERVATION)
    for _ in range(full):
        image.request(first.slug, usage=Usage(INPUT_BOUND, 0, OUTPUT_LIMIT, False))
    uncached, remainder = divmod(tail, PEAK_INPUT)
    cached = remainder // PEAK_CACHED
    image.request(first.slug, usage=Usage(uncached + cached, cached, 0, True))
    assert image.ledger.totals()["total"]["upper_nano"] == 27_750_400_000
    rows = image.request(first.slug, usage=Usage(50_480, 0, 0, False))
    image.start(first, rows)
    assert image.ledger.totals()["total"]["upper_nano"] + RESERVATION == 30_079_584_000
    if rolled_back:
        _change_budget_row(image.ledger, rows[-1]["id"], "missing")
    assert image.ledger.totals()["total"]["upper_nano"] == (
        27_750_400_000 if rolled_back else 27_851_360_000
    )
    before = image.ledger.records()
    _forbid_reservations(image, monkeypatch)

    replay.solve(image.root, image.seal, image.ledger)
    assert _close(image)["reason"] == ("missing_evidence" if rolled_back else "budget")
    if rolled_back:
        assert _close(image)["invalid_traces"] == [first.slug]
    else:
        assert _close(image)["first_unstarted"] == second.slug
    replay.solve(image.root, image.seal, image.ledger)
    assert not image.output(second).exists()
    assert image.ledger.records() == before


@pytest.mark.parametrize("mismatch", ["missing", "http", "digest"])
@pytest.mark.parametrize(
    "capture", ["standard", "no-process", "no-candidate", "last-slot"]
)
def test_new_slot_cannot_admit_another_after_gateway_conflict(
    image: ReplayFixture, monkeypatch: pytest.MonkeyPatch, mismatch: str, capture: str
) -> None:
    _admit(image)
    if capture == "last-slot":
        image.protocol["schedule"].pop()
    _seal_current(image, monkeypatch)
    first, second = image.slots
    initial = image.ledger.records()
    started = []
    reservations = []
    reserve = image.ledger.reserve

    def reserve_local(slug: str, phase: str, digest: str) -> tuple[int, int]:
        reservations.append(slug)
        return reserve(slug, phase, digest)

    def run(*args: Any) -> None:
        output, slug = args[4], args[8]
        started.append(slug)
        assert slug == first.slug
        rows = image.request(slug, status=402 if mismatch == "http" else 200)
        _log(output / "gateway.jsonl", _gateway(rows, _PROMPT))
        if capture != "no-process":
            _process(output, slug, success=mismatch != "http")
        _change_budget_row(image.ledger, rows[-1]["id"], mismatch)

    def no_candidate(*args: Any) -> Any:
        raise ValueError("synthetic candidate recovery failed")

    if capture == "no-candidate":
        monkeypatch.setattr(replay, "_candidate", no_candidate)
    monkeypatch.setattr(image.ledger, "reserve", reserve_local)
    _stub_solver(image, monkeypatch, run)
    replay.solve(image.root, image.seal, image.ledger)
    after = image.ledger.records()
    replay.solve(image.root, image.seal, image.ledger)

    assert (started, reservations) == ([first.slug], [first.slug])
    assert not image.output(second).exists()
    assert image.ledger.records() == after
    assert len(after) == len(initial) + (mismatch != "missing")
    assert after[: len(initial)] == initial
    assert _close(image)["reason"] == "missing_evidence"
    assert _close(image)["invalid_traces"] == [first.slug]
    turn = json.loads((image.output(first) / "run.json").read_bytes())["turn"]
    assert turn["status"] == "tool_or_environment_error"
    assert "capture_error" in turn


@pytest.mark.parametrize("admission", [False, True])
def test_resume_recovers_formal_work_then_blocks_preflight_conflict(
    image: ReplayFixture, monkeypatch: pytest.MonkeyPatch, admission: bool
) -> None:
    _admit(image)
    if admission:
        request = image.ledger.records()[-1]
    else:
        output = image.root / "preflight/older" / _VERSION
        output.mkdir(parents=True)
        rows = image.request(f"preflight-older-{_VERSION}", phase="preflight")
        _log(output / "gateway.jsonl", _gateway(rows, SYNTHETIC_PROMPT))
        request = rows[-1]
    _seal_current(image, monkeypatch)
    first, second = image.slots
    prior = image.start(first, image.request(first.slug))
    _change_budget_row(image.ledger, request["id"], "digest")
    before = image.ledger.records()
    _forbid_reservations(image, monkeypatch)

    replay.solve(image.root, image.seal, image.ledger)
    replay.solve(image.root, image.seal, image.ledger)
    assert _close(image)["reason"] == "missing_evidence"
    assert _close(image)["invalid_preflight"] is True
    assert not image.output(second).exists() and image.ledger.records() == before
    assert json.loads((prior / "run.json").read_bytes())["turn"]["status"] == "solved"


def test_next_preflight_rejects_a_conflicting_shared_ledger(
    image: ReplayFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _admit(image)
    (row,) = image.ledger.records()
    _change_budget_row(image.ledger, row["id"], "missing")
    _forbid_reservations(image, monkeypatch)
    monkeypatch.setattr(preflight, "verify_balance", lambda *_: None)
    monkeypatch.setattr(preflight, "verified_sol", lambda **_: image.protocol)

    def forbidden(*args: Any) -> Any:
        pytest.fail(
            "a conflicting preflight reached client or credential initialization"
        )

    monkeypatch.setattr(preflight, "frozen_client", forbidden)
    monkeypatch.setattr(preflight, "OfficialResponses", forbidden)
    with pytest.raises(ValueError, match="gateway evidence differs"):
        preflight.run_preflight(image.root, "next", image.ledger)
    assert not (image.root / "preflight/next").exists()
    assert not image.ledger.records()


@pytest.mark.parametrize("status", [401, 402, 403])
@pytest.mark.parametrize("settled", [False, True])
def test_formal_resume_cannot_bypass_a_preflight_denial(
    image: ReplayFixture, monkeypatch: pytest.MonkeyPatch, status: int, settled: bool
) -> None:
    _admit(image)
    _seal_current(image, monkeypatch)
    output = image.root / "preflight/older" / _VERSION
    output.mkdir(parents=True)
    rows = image.request(
        f"preflight-older-{_VERSION}",
        phase="preflight",
        status=status if settled else None,
    )
    events = _gateway(rows, SYNTHETIC_PROMPT)
    if not settled:
        events.append({"event": "http", "request": 1, "status": status})
    _log(output / "gateway.jsonl", events)
    before = image.ledger.records()
    _forbid_reservations(image, monkeypatch)
    replay.solve(image.root, image.seal, image.ledger)
    replay.solve(image.root, image.seal, image.ledger)
    assert _close(image)["reason"] == "provider_authorization_or_balance"
    assert image.ledger.records() == before
    assert not (image.root / "trials").exists()


def test_interrupted_launcher_pauses_until_explicit_resume(
    image: ReplayFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _admit(image)
    first, second = image.slots
    calls = []

    def run(*args: Any) -> bool:
        output, slug = args[4], args[8]
        calls.append(slug)
        interrupted = slug == first.slug
        rows = image.request(slug, status=None if interrupted else 200)
        _log(output / "gateway.jsonl", _gateway(rows, _PROMPT))
        _process(output, slug, success=not interrupted)
        return interrupted

    _stub_solver(image, monkeypatch, run)
    replay.solve(image.root, _SEAL, image.ledger)
    assert calls == [first.slug]
    assert not (image.root / "solve-closed.json").exists()
    archive = image.output(first) / "run.json"
    saved = archive.read_bytes()
    rows = image.ledger.records()
    assert rows[-1]["charge"] == RESERVATION and rows[-1]["finished_ns"] is None

    replay.solve(image.root, _SEAL, image.ledger)
    assert calls == [first.slug, second.slug]
    assert archive.read_bytes() == saved
    assert image.ledger.records()[:-1] == rows


@pytest.mark.parametrize("launcher_exited", [False, True])
def test_recovery_waits_for_the_original_cgroup(
    image: ReplayFixture, monkeypatch: pytest.MonkeyPatch, launcher_exited: bool
) -> None:
    _admit(image)
    first, second = image.slots
    started = image.start(
        first, image.request(first.slug, status=None), completed=False
    )
    write_json(started / "launch.json", {"scope": "strata-flash-" + "a" * 32})
    if launcher_exited:
        _process(started, first.slug, success=False)
        write_json(
            started / "process.json",
            {
                "returncode": -15,
                "timed_out": False,
                "launcher_signal": 15,
                "scope_stopped": None,
            },
        )
    states = iter((b"deactivating\n", b"inactive\n"))
    monkeypatch.setattr(
        replay.subprocess,
        "run",
        lambda *_args, **_kw: SimpleNamespace(
            returncode=0,
            stdout=next(states),
        ),
    )
    before = image.ledger.records()
    available = image.ledger.totals()["total"]["upper_nano"]
    monkeypatch.setattr(replay, "CAP", available + RESERVATION - 1)

    with pytest.raises(RuntimeError, match="prior native scope"):
        replay.solve(image.root, _SEAL, image.ledger)
    assert not (started / "run.json").exists()
    replay.solve(image.root, _SEAL, image.ledger)
    assert _close(image)["first_unstarted"] == second.slug
    assert (started / "run.json").is_file() and image.ledger.records() == before


@pytest.mark.parametrize(
    ("kind", "field", "value"),
    [
        ("fault", "digest", "wrong-fault-digest"),
        ("solved", "http", 503),
        ("preflight", "digest", "wrong-preflight-digest"),
        ("solved", "digest", "wrong-solved-digest"),
        ("fault", "outcome", "wrong-terminal-outcome"),
    ],
)
def test_audit_refuses_gateway_ledger_field_mismatches(
    image: ReplayFixture, kind: str, field: str, value: object
) -> None:
    first, second = image.slots
    _admit(image)
    for slot, status in ((first, 200), (second, 503)):
        output = image.start(slot, image.request(slot.slug, status=status))
        replay._capture_end(output, slot, _SEAL, image.ledger)
    assert [
        r["status"] for r in replay.audit(image.root, _SEAL, image.ledger)["trials"]
    ] == [
        "unscored",
        "tool_or_environment_error",
    ]
    slug = {"solved": first.slug, "fault": second.slug, "preflight": _PREFLIGHT}[kind]
    with sqlite3.connect(image.ledger.path) as connection:
        connection.execute(f"UPDATE requests SET {field}=? WHERE slot=?", (value, slug))
    with pytest.raises(ValueError, match="gateway evidence differs"):
        replay.audit(image.root, _SEAL, image.ledger)


def test_supplemental_verifier_checks_earlier_preflight_and_keeps_legacy_gap(
    image: ReplayFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _admit(image)
    early = image.root / "preflight/older" / _VERSION / "gateway.jsonl"
    early.parent.mkdir(parents=True)
    early_records = image.request(
        f"preflight-older-{_VERSION}", phase="preflight", status=503
    )
    _log(early, _gateway(early_records, SYNTHETIC_PROMPT))
    image.request("diagnostic-http1", phase="preflight", status=None)
    image.request(image.slots[0].slug, status=None)
    witness = image.root / "frozen/preflight.json"
    historic = {"flash/runner.py": "older source"}
    frozen = image.protocol | {
        "model": MODEL,
        "effort": EFFORT,
        "endpoint": RESPONSES,
        "tool_names": list(TOOLS),
        "policy_sha256": POLICY_SHA,
        "budget_policy": POLICY,
        "sol_protocol_sha256": replay.SOL_PROTOCOL,
        "bank_sha256": "bank",
        "judge_sha256": "judge",
        "sources": historic,
        "attachments": {"preflight.json": sha_file(witness)},
    }
    write_json(witness.with_name("protocol.json"), frozen)
    seal = sha_file(witness.with_name("protocol.json"))
    witness.with_name("protocol.sha256").write_text(seal + "\n", encoding="ascii")
    monkeypatch.setattr(
        replay, "_sources", lambda: {"flash/runner.py": "current source"}
    )
    monkeypatch.setattr(replay, "_archived_sources", lambda: historic)
    monkeypatch.setattr(replay, "verified_sol", lambda **_: frozen)
    ledger = Ledger(image.ledger.path, POLICY_SHA, read_only=True)

    with pytest.raises(ValueError, match="differs from its freeze"):
        replay.verify_evidence(image.root, seal, ledger)
    result = replay.verify_evidence(image.root, seal, ledger, archived=True)
    assert result["preflight"] == {
        "requests": 3,
        "dispatches": 2,
        "terminals": 2,
        "pending": 1,
        "without_trace": 1,
    }
    assert result["legacy_diagnostic_without_gateway"] == 1
    assert result["formal_without_run_record"] == [image.slots[0].slug]
    assert result["formal"]["pending"] == 1

    events = load_events(early)
    events[0]["prompt_sha256"] = "wrong-sha"
    _log(early, events)
    with pytest.raises(ValueError, match="gateway evidence differs"):
        replay.verify_evidence(image.root, seal, ledger, archived=True)
