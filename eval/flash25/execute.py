"""Drive one frozen phase. Recovery only inspects positions already started."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from eval.flash.budget import CAP, RESERVATION
from eval.flash.protocol import frozen_client, rootfs_for
from eval.flash.provider import OfficialResponses
from eval.flash.runner import inspect_turn, require_inactive_scope
from eval.flash24.protocol import clean_head, sync_directory, write_record
from eval.flash25.design import Slot
from eval.flash25.journal import (
    Batch,
    State,
    close,
    closure,
    digest,
    present,
    require_preflight_prefix,
    state,
    trace,
)
from eval.flash25.proposal import read
from eval.flash_supplement.native import run_native
from eval.oracle.bank import regular_file
from eval.oracle.workspace import make_solver_commit, unpack_snapshot
from eval.pilot.experiment import _candidate
from eval.pilot.protocol import checksum
from eval.pilot.runtime import sha_file

ProviderFactory = Callable[[Slot], OfficialResponses]
Launcher = Callable[[Batch, Slot, Path, Path, bytes, ProviderFactory], bool]
_NATIVE_FILES = frozenset({
    "start.json", "launch.json", "gateway.jsonl", "native-projection.jsonl",
    "process.json", "client.jsonl", "client-diagnostics.json", "candidate.diff",
    "changed.bin", "untracked.bin",
})


def _frozen(batch: Batch) -> Path:
    return batch.root / "frozen"


def _prompt(batch: Batch, slot: Slot) -> bytes:
    case, expected = batch.prompt(slot)
    artifact = case.native if slot.arm == "native" else case.oracle
    raw = artifact.verified(_frozen(batch)).read_bytes()
    scope = case.scope.verified(_frozen(batch)).read_bytes()
    if checksum(raw) != expected or not raw.startswith(scope) or raw.count(scope) != 1:
        raise ValueError("the approved editable scope did not survive intact")
    return raw


def _start(batch: Batch, slot: Slot) -> tuple[Path, Path, bytes]:
    output = batch.output(slot)
    trials = output.parent
    if not trials.exists():
        trials.mkdir(mode=0o700)
        sync_directory(batch.root)
    output.mkdir(mode=0o700)
    sync_directory(trials)
    prompt = _prompt(batch, slot)
    case, _ = batch.prompt(slot)
    work = output / "source"
    unpack_snapshot(case.snapshot.verified(_frozen(batch)), work)
    make_solver_commit(work)
    write_record(output / "start.json", {
        "slot": slot.key,
        "protocol_sha256": batch.protocol_sha,
        "source_sha256": case.snapshot.sha256,
        "prompt_sha256": checksum(prompt),
        "head": clean_head(work),
    })
    return output, work, prompt


def native(
    batch: Batch, slot: Slot, output: Path, work: Path, prompt: bytes, factory: ProviderFactory
) -> bool:
    case, _ = batch.prompt(slot)
    return run_native(
        frozen_client({"client": batch.protocol.client}),
        rootfs_for(case.toolchain.model_dump()),
        _frozen(batch) / "control",
        work,
        output,
        prompt,
        factory(slot),
        batch.ledger,
        slot.key,
        slot.phase,
        attest_history=True,
    )


def _artifacts(output: Path) -> dict[str, str]:
    return {
        name: sha_file(regular_file(output, name))
        for name in sorted(_NATIVE_FILES) if present(output / name)
    }


def _turn(batch: Batch, slot: Slot, snapshot: State) -> dict[str, Any] | None:
    output = batch.output(slot)
    _, expected = batch.prompt(slot)
    needed = {"start.json", "launch.json", "process.json", "gateway.jsonl", "client.jsonl", "client-diagnostics.json"}
    if not all(present(output / name) for name in needed):
        return None
    start = json.loads(regular_file(output, "start.json").read_bytes())
    case, _ = batch.prompt(slot)
    if start != {
        "slot": slot.key,
        "protocol_sha256": batch.protocol_sha,
        "source_sha256": case.snapshot.sha256,
        "prompt_sha256": expected,
        "head": start.get("head"),
    }:
        raise ValueError("start record differs from its immutable case and prompt")
    return inspect_turn(output, snapshot.records_by_slot[slot.key], expected)


def recover(batch: Batch, slot: Slot, snapshot: State) -> dict[str, Any]:
    output = batch.output(slot)
    if present(output / "launch.json"):
        regular_file(output, "launch.json")
    require_inactive_scope(output, confirm=batch.protocol.mode == "official")
    existing = output / "run.json"
    turn = _turn(batch, slot, snapshot)
    if present(existing):
        record = json.loads(regular_file(output, "run.json").read_bytes())
        if record["turn"] != turn:
            raise ValueError("captured turn differs from its native evidence")
        verify_capture(batch, slot, record)
        return record
    candidate = None
    start_file = output / "start.json"
    if present(start_file):
        raw = json.loads(regular_file(output, start_file.name).read_bytes())
        if (output / "source").is_dir():
            candidate = _candidate(output / "source", output, raw["head"])
    record = {
        "slot": slot.key,
        "protocol_sha256": batch.protocol_sha,
        "turn": turn,
        "candidate": candidate,
        "artifacts": _artifacts(output),
    }
    verify_capture(batch, slot, record)
    write_record(existing, record)
    return record


def verify_capture(batch: Batch, slot: Slot, record: dict[str, Any]) -> None:
    output = batch.output(slot)
    if (
        record["slot"] != slot.key or record["protocol_sha256"] != batch.protocol_sha
        or record["artifacts"] != _artifacts(output)
    ):
        raise ValueError("captured run or one of its raw attachments differs")
    candidate = record["candidate"]
    if candidate is None:
        if record["turn"] and record["turn"]["status"] == "solved":
            raise ValueError("a solved run must have a candidate capture")
        return
    patch = regular_file(output, "candidate.diff")
    changed = regular_file(output, "changed.bin").read_bytes()
    untracked = regular_file(output, "untracked.bin").read_bytes()
    if (
        checksum(patch.read_bytes()) != candidate["patch_sha256"]
        or candidate["changed"] != [p.decode("utf-8", "surrogateescape") for p in changed.split(b"\0") if p]
        or candidate["untracked"] != [p.decode("utf-8", "surrogateescape") for p in untracked.split(b"\0") if p]
        or candidate["empty"] != (patch.stat().st_size == 0 and not untracked)
    ):
        raise ValueError("candidate differs from the original content or file inventory")


def _paused(batch: Batch, slot: Slot, label: str, snapshot: State) -> dict[str, Any]:
    output = batch.output(slot)
    seal = {
        "protocol_sha256": batch.protocol_sha, "slot": slot.key, "reason": label,
        "capture_sha256": sha_file(regular_file(output, "run.json")),
        "accounting": snapshot.binding(),
    }
    path = output / "pause.json"
    if present(path):
        original = json.loads(regular_file(output, path.name).read_bytes())
        # A previous, acknowledged pause is historical. Only its own original
        # capture and reason can be rediscovered after later positions start.
        if {k: original[k] for k in seal if k != "accounting"} != {k: seal[k] for k in seal if k != "accounting"}:
            raise ValueError("the original pause no longer describes this run")
        if slot == snapshot.started[-1] and original != seal:
            raise ValueError("the current pause has a different ledger prefix")
        seal = original
    else:
        write_record(path, seal)
    return {"state": "paused", "reason": label, "acknowledge": digest(seal), "started": slot.number}


def _budget_available(batch: Batch) -> bool:
    return batch.ledger.totals()["total"]["upper_nano"] + RESERVATION <= CAP


def solve(
    batch: Batch,
    factory: ProviderFactory,
    *,
    authorize: Callable[[], None],
    launcher: Launcher = native,
    resume: str | None = None,
) -> dict[str, Any]:
    if batch.ledger.read_only or read(_frozen(batch), batch.protocol_sha) != batch.protocol:
        raise ValueError("dispatch requires the bound ledger and installed protocol")
    snapshot = state(batch)
    if sealed := closure(batch, snapshot):
        return sealed
    if batch.protocol.phase == "formal":
        assert batch.protocol.preflight_clearance is not None
        require_preflight_prefix(batch, snapshot, batch.protocol.preflight_clearance)
    pause = None
    session_ids: set[str] = set()

    def result(slot: Slot, current: State) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        _, stop, slot_limit = trace(batch, slot, current)
        observed = recover(batch, slot, current)
        turn = observed["turn"] or {}
        thread = turn.get("thread")
        if thread is not None:
            if thread in session_ids:
                raise ValueError("a native conversation was reused across independent slots")
            session_ids.add(thread)
        if stop is not None:
            return close(batch, current, stop), None
        if turn.get("status") != "solved" or slot_limit:
            if batch.protocol.phase == "preflight":
                return close(batch, current, "preflight_failed"), None
            return None, _paused(batch, slot, "slot_request_limit" if slot_limit else "native_interrupted", current)
        return None, None

    for slot in snapshot.started:
        terminal, interrupted = result(slot, snapshot)
        if terminal is not None:
            return terminal
        if interrupted is not None and slot == snapshot.started[-1]:
            pause = interrupted
    if resume is not None and (pause is None or pause["acknowledge"] != resume):
        raise ValueError("resume must authorize the current original interruption")
    if pause is not None and resume is None:
        return pause
    remaining = batch.protocol.schedule[len(snapshot.started):]
    if not remaining:
        return close(batch, snapshot, "complete")
    if not _budget_available(batch):
        return close(batch, snapshot, "budget")
    authorize()
    for slot in remaining:
        if not _budget_available(batch):
            return close(batch, state(batch), "budget")
        try:
            output, work, prompt = _start(batch, slot)
            launcher(batch, slot, output, work, prompt, factory)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            if not batch.output(slot).is_dir():
                raise
        snapshot = state(batch)
        terminal, interrupted = result(slot, snapshot)
        if terminal is not None:
            return terminal
        if interrupted is not None:
            return interrupted
    return close(batch, state(batch), "complete")
