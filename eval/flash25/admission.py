"""Check the four original submissions without running or grading their tests."""

from __future__ import annotations

import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from eval.flash24.protocol import write_record
from eval.flash25.execute import verify_capture
from eval.flash25.inputs import ExactScope
from eval.flash25.journal import Batch, closure, digest, present, state, trace
from eval.oracle.bank import regular_file
from eval.oracle.workspace import apply_candidate, read_patch, unpack_snapshot


def scope_paths(scope: bytes) -> tuple[str, ...]:
    found = tuple(line.decode() for line in re.findall(rb"(?m)^- \x60([^\x60]+)\x60$", scope))
    if not found or len(set(found)) != len(found) or ExactScope(b"scope", found).scope != scope:
        raise ValueError("the preflight scope is not an exact implementation-file inventory")
    return found


def inspect_preflight(batch: Batch) -> dict[str, Any]:
    snapshot = state(batch)
    seal = closure(batch, snapshot)
    if batch.protocol.phase != "preflight" or seal is None or seal["reason"] != "complete":
        raise ValueError("all four authorized preflight sessions must have closed")
    admitted = []
    for slot in batch.protocol.schedule:
        output = batch.output(slot)
        observed = json.loads(regular_file(output, "run.json").read_bytes())
        verify_capture(batch, slot, observed)
        counts, stop, limited = trace(batch, slot, snapshot)
        candidate, turn = observed["candidate"], observed["turn"]
        if (
            not turn or turn["status"] != "solved" or turn["clarification_signal"]
            or not counts["dispatches"] or stop is not None or limited
            or candidate is None or candidate["empty"] or candidate["untracked"]
        ):
            raise ValueError("a preflight position did not return a complete, nonempty candidate")
        source, _ = batch.prompt(slot)
        frozen = batch.root / "frozen"
        allowed = scope_paths(source.scope.verified(frozen).read_bytes())
        if not set(candidate["changed"]) <= set(allowed):
            raise ValueError("preflight modified a file outside its original editable scope")
        patch = read_patch(regular_file(output, "candidate.diff"))
        if not patch:
            raise ValueError("preflight archive lacks its original nonempty patch")
        with TemporaryDirectory(prefix="preflight-admission-", dir="/tmp") as directory:
            start = Path(directory) / "source"
            unpack_snapshot(source.snapshot.verified(frozen), start)
            apply_candidate(start, patch, allowed)
        admitted.append(slot.key)
    return {
        "protocol_sha256": batch.protocol_sha,
        "closure_sha256": digest(seal),
        "records_sha256": digest([
            row for slot in batch.protocol.schedule for row in snapshot.records_by_slot[slot.key]
        ]),
        "positions": admitted,
        "verified_count": len(admitted),
    }


def seal_preflight(batch: Batch) -> str:
    if batch.ledger.read_only:
        raise ValueError("only the bound writer can seal a preflight")
    record = inspect_preflight(batch)
    path = batch.root / "preflight-admitted.json"
    if present(path):
        if json.loads(regular_file(batch.root, path.name).read_bytes()) != record:
            raise ValueError("preflight admission evidence no longer recomputes")
    else:
        write_record(path, record)
    return digest(record)
