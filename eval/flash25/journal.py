"""Durable batch state, checked before opening a new model transport."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from eval.flash.budget import CANCELLED_UNSENT, CAP, REQUEST_LIMIT, RESERVATION, Ledger
from eval.flash.evidence import verify_gateway
from eval.flash24.protocol import canonical, write_record
from eval.flash24.runner import _KNOWN_PROVIDER, _TRANSIENT
from eval.flash25.design import Slot, preflight_schedule
from eval.flash25.proposal import CaseInputs, Protocol, read
from eval.oracle.bank import regular_file
from eval.pilot.preflight import load_events
from eval.pilot.protocol import checksum

CloseReason = Literal["complete", "budget", "provider_denied", "request_contract", "preflight_failed", "review_closed"]
_CLOSED = {"complete", "budget", "provider_denied", "request_contract", "preflight_failed", "review_closed"}


def present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def digest(record: object) -> str:
    return checksum(canonical(record))


@dataclass(frozen=True)
class Batch:
    root: Path
    protocol: Protocol
    protocol_sha: str
    ledger: Ledger

    def output(self, slot: Slot) -> Path:
        return self.root / "trials" / slot.key

    def prompt(self, slot: Slot) -> tuple[CaseInputs, str]:
        case, = (row for row in self.protocol.cases if row.case == slot.case)
        return case, (case.native if slot.arm == "native" else case.oracle).sha256


@dataclass(frozen=True)
class State:
    started: tuple[Slot, ...]
    records_by_slot: dict[str, list[dict[str, Any]]]
    earlier: list[dict[str, Any]]

    def binding(self) -> dict[str, Any]:
        return {
            "earlier_records_sha256": digest(self.earlier),
            "phase_records_sha256": digest(self.records_by_slot),
            "started": [slot.key for slot in self.started],
        }


def state(batch: Batch) -> State:
    slots = batch.protocol.schedule
    keys = {slot.key for slot in slots}
    phase = batch.protocol.phase
    preflight = {slot.key for slot in preflight_schedule()}
    earlier: list[dict[str, Any]] = []
    batches: dict[str, list[dict[str, Any]]] = {slot.key: [] for slot in slots}
    order = []
    for row in batch.ledger.records():
        key = row["slot"]
        if row["phase"] == phase and key in keys:
            batches[key].append(row)
            order.append(key)
        elif phase == "formal" and row["phase"] == "preflight" and key in preflight and not order:
            earlier.append(row)
        elif phase == "preflight" and row["phase"] == "formal" and present(batch.root / "solve-closed.json"):
            continue
        else:
            raise ValueError("accounting contains an unexpected slot, phase or dispatch order")
    if order != sorted(order):
        raise ValueError("dispatch order differs from the frozen phase")
    if earlier and [row["slot"] for row in earlier] != sorted(row["slot"] for row in earlier):
        raise ValueError("earlier preflight ledger differs from its order")
    folder = batch.root / "trials"
    if present(folder):
        if folder.resolve() != folder or not folder.is_dir():
            raise ValueError("invalid trial root")
        for entry in folder.iterdir():
            if entry.name not in keys or entry.is_symlink() or not entry.is_dir():
                raise ValueError("trial directory lies outside the frozen phase")
    started = tuple(slot for slot in slots if batch.output(slot).is_dir() or batches[slot.key])
    if started != slots[: len(started)] or any(not batch.output(slot).is_dir() for slot in started):
        raise ValueError("started positions must have their original prefix directories")
    return State(started, batches, earlier)


def trace(
    batch: Batch, slot: Slot, snapshot: State
) -> tuple[dict[str, int], CloseReason | None, bool]:
    rows = snapshot.records_by_slot[slot.key]
    if len(rows) > REQUEST_LIMIT:
        raise ValueError("a slot exceeds its reservation limit")
    path = batch.output(slot) / "gateway.jsonl"
    _, prompt_sha = batch.prompt(slot)
    records = snapshot.earlier + [
        row for entry in snapshot.started
        if entry.number <= slot.number for row in snapshot.records_by_slot[entry.key]
    ]
    if present(path):
        events = load_events(regular_file(path.parent, path.name))
    else:
        if rows and (
            len(rows) != 1
            or not (path.parent / "launch.json").is_file()
            or rows[0]["outcome"] not in (None, CANCELLED_UNSENT)
        ):
            raise ValueError("missing gateway evidence cannot explain the charge history")
        events = []
    proof = verify_gateway(events, rows, prompt_sha, recoverable_prefix=True)

    counts: Counter[str] = Counter(
        reservations=len(rows), dispatches=proof.dispatches, terminals=proof.terminals,
        compact_reservations=sum(row["request_kind"] == "compact" for row in rows),
    )
    recap = None
    awaiting = False
    for event in events:
        kind = event["event"]
        if kind not in {"dispatch", "http", "terminal"}:
            continue
        row = rows[event["request"] - 1]
        compact = row["request_kind"] == "compact"
        if kind == "dispatch":
            if event.get("recap_sha256") != recap:
                raise ValueError("dispatched history differs from the delivered compaction summary")
            if compact:
                counts["compact_dispatches"] += 1
            elif awaiting:
                counts["compact_continuations"] += 1
                awaiting = False
        elif kind == "http" and compact:
            recap, awaiting = None, False
        elif kind == "terminal":
            summary = event.get("summary_sha256")
            if compact and row["outcome"] == "response.completed":
                if (
                    row["http"] != 200 or not event["metered"]
                    or not isinstance(summary, str) or len(summary) != 64
                    or any(char not in "0123456789abcdef" for char in summary)
                ):
                    raise ValueError("finished compaction lacks a credible delivered summary")
                recap, awaiting = summary, True
                counts["compact_summaries"] += 1
            elif summary is not None:
                raise ValueError("unexpected summary on a noncompleted compaction")

    rejections = {e["reason"] for e in events if e["event"] == "local_rejection"}
    stop: CloseReason | None = None
    slot_limit = False
    if proof.provider_denied or "provider_authorization_or_balance" in rejections:
        stop = "provider_denied"
    elif rejections - _TRANSIENT - {"budget_or_request_limit"} or any(
        e["event"] == "provider_error" and e["category"] in _KNOWN_PROVIDER for e in events
    ):
        stop = "request_contract"
    elif "budget_or_request_limit" in rejections:
        if len(rows) == REQUEST_LIMIT:
            slot_limit = True
        elif sum(row["charge"] for row in records) + RESERVATION > CAP:
            stop = "budget"
        else:
            raise ValueError("gateway limit contradicts its cumulative accounting")
    return dict(counts), stop, slot_limit


def closure(batch: Batch, snapshot: State) -> dict[str, Any] | None:
    names = ("closing.json", "solve-closed.json")
    has_intent, has_closure = (present(batch.root / name) for name in names)
    if has_intent != has_closure:
        raise ValueError("partial closure forbids resumption and scoring")
    if not has_intent:
        if any(present(batch.root / name) for name in ("score-intent.json", "scored.json", "preflight-admitted.json")):
            raise ValueError("score evidence without closure forbids resumption")
        return None
    intent = json.loads(regular_file(batch.root, names[0]).read_bytes())
    sealed = json.loads(regular_file(batch.root, names[1]).read_bytes())
    if (
        intent != {"protocol_sha256": batch.protocol_sha, "closure_sha256": digest(sealed)}
        or sealed.get("protocol_sha256") != batch.protocol_sha
        or sealed.get("reason") not in _CLOSED
        or sealed.get("state") != snapshot.binding()
        or sealed.get("captures") != captures(batch, snapshot)
        or (sealed["reason"] == "complete" and snapshot.started != batch.protocol.schedule)
    ):
        raise ValueError("closed phase no longer matches its original state")
    return sealed


def captures(batch: Batch, snapshot: State) -> dict[str, str]:
    return {
        slot.key: checksum(regular_file(batch.output(slot), "run.json").read_bytes())
        for slot in snapshot.started
    }


def close(batch: Batch, snapshot: State, reason: CloseReason) -> dict[str, Any]:
    payload = {
        "protocol_sha256": batch.protocol_sha, "reason": reason,
        "state": snapshot.binding(), "captures": captures(batch, snapshot),
    }
    write_record(batch.root / "closing.json", {
        "protocol_sha256": batch.protocol_sha,
        "closure_sha256": digest(payload),
    })
    write_record(batch.root / "solve-closed.json", payload)
    return payload


def require_preflight_prefix(batch: Batch, snapshot: State, clearance_sha: str) -> None:
    if (
        batch.protocol.phase != "formal"
        or batch.protocol.preflight_clearance != clearance_sha
        or not snapshot.earlier
    ):
        raise ValueError("formal requires authenticated evidence from its own preflight")
    prior = batch.root.parent / "preflight"
    record = json.loads(regular_file(prior, "preflight-admitted.json").read_bytes())
    sealed = json.loads(regular_file(prior, "solve-closed.json").read_bytes())
    earlier = read(prior / "frozen", sealed["protocol_sha256"])
    prior_batch = Batch(prior, earlier, sealed["protocol_sha256"], batch.ledger)
    if (
        digest(record) != clearance_sha
        or record["closure_sha256"] != digest(sealed)
        or closure(prior_batch, state(prior_batch)) != sealed
        or earlier.phase != "preflight"
        or earlier.mode != batch.protocol.mode
        or earlier.design_sha256 != batch.protocol.design_sha256
        or earlier.study_bank_sha256 != batch.protocol.study_bank_sha256
        or earlier.runtime != batch.protocol.runtime
        or earlier.client != batch.protocol.client
        or earlier.execution != batch.protocol.execution
        or record["records_sha256"] != digest(snapshot.earlier)
        or sealed["reason"] != "complete"
        or record["positions"] != [slot.key for slot in preflight_schedule()]
        or record["verified_count"] != 4
    ):
        raise ValueError("the earlier verified preflight differs from its admitted prefix")
