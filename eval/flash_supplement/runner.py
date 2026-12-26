"""Execute only original slots 02–16 with new, independently sealed state."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from eval.flash.budget import request_counts
from eval.flash.evidence import formal_records, verify_gateway
from eval.flash.protocol import frozen_client, rootfs_for
from eval.flash.runner import require_inactive_scope
from eval.flash24 import runner as prior
from eval.flash24.bank import copy_judge_bank, judge_bank, profile_sha
from eval.flash24.protocol import (
    canonical,
    clean_head,
    sync_directory,
    write_new,
    write_record,
)
from eval.flash_supplement.ledger import BASE_COUNT, SLOTS
from eval.flash_supplement.native import run_native
from eval.flash_supplement.protocol import CLOSE_INTENT, SOLVE_CLOSED, Run
from eval.oracle.__main__ import _export
from eval.oracle.bank import regular_file
from eval.pilot.experiment import _evidence_status, qualifies
from eval.pilot.preflight import load_events
from eval.pilot.protocol import Slot, checksum
from eval.pilot.runtime import sha_file

_VALID = {"passed", "contract_failure", "public_failure", "compile_error"}
_PROJECTION = "native-projection.jsonl"
_COMPACT_METRICS = (
    "compact_reservations",
    "compact_dispatches",
    "compact_summaries_delivered",
    "compact_continuation_dispatches",
)


def _state(run: Run) -> tuple[dict[str, list[dict[str, Any]]], tuple[Slot, ...]]:
    batches = formal_records(list(SLOTS), run.ledger.records()[BASE_COUNT:])
    trials = run.root / "trials"
    if trials.resolve() != trials or (
        trials.exists()
        and (
            not trials.is_dir() or any(p.name not in batches for p in trials.iterdir())
        )
    ):
        raise ValueError("the supplement has an unexpected trial directory")
    view = run.judge_view()
    started = tuple(
        slot
        for slot in SLOTS
        if batches[slot.slug] or prior._output(view, slot).exists()
    )
    if started != SLOTS[: len(started)] or any(
        not prior._output(view, slot).is_dir() for slot in started
    ):
        raise ValueError("supplemental trials must be an intact prefix of slots 02–16")
    return batches, started


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _close_intent(run: Run, payload: bytes) -> dict[str, str]:
    return {"protocol_sha256": run.digest, "closure_sha256": checksum(payload)}


def read_closure(run: Run) -> dict[str, Any] | None:
    closed = _present(run.root / SOLVE_CLOSED)
    intent = _present(run.root / CLOSE_INTENT)
    if closed != intent:
        raise ValueError("supplemental closure and intent must both be present")
    if not closed:
        if any(
            _present(run.root / name) for name in ("score-complete.json", "judge-bank")
        ) or any(
            _present(run.root / "trials" / slot.slug / name)
            for slot in SLOTS
            for name in ("score.json", "judge-cli.json")
        ):
            raise ValueError(
                "supplemental scoring artifacts require a recorded closure"
            )
        return None
    payload = regular_file(run.root, SOLVE_CLOSED).read_bytes()
    if json.loads(regular_file(run.root, CLOSE_INTENT).read_bytes()) != _close_intent(
        run, payload
    ):
        raise ValueError("supplemental closure differs from its intent")
    data = json.loads(payload)
    batches, started = _state(run)
    if (
        not isinstance(data, dict)
        or set(data) != {"protocol_sha256", "reason", "started", "records_sha256"}
        or data["protocol_sha256"] != run.digest
        or data["reason"] not in prior._PERMANENT
        or data["started"] != [slot.slug for slot in started]
        or data["records_sha256"] != checksum(canonical(batches))
        or (data["reason"] == "complete" and started != SLOTS)
    ):
        raise ValueError("supplemental closure differs from its recorded state")
    return data


def _closed_status(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "state": "closed",
        "reason": data["reason"],
        "started": len(data["started"]),
    }


def _close(run: Run, reason: str) -> dict[str, Any]:
    if reason not in prior._PERMANENT:
        raise ValueError("invalid supplemental closure reason")
    batches, started = _state(run)
    data = {
        "protocol_sha256": run.digest,
        "reason": reason,
        "started": [slot.slug for slot in started],
        "records_sha256": checksum(canonical(batches)),
    }
    payload = canonical(data) + b"\n"
    # A crash between the two writes leaves an intent that blocks solving.
    write_record(run.root / CLOSE_INTENT, _close_intent(run, payload))
    write_new(run.root / SOLVE_CLOSED, payload)
    return _closed_status(data)


def _projection(output: Path, expected: str, *, seal: bool) -> list[dict[str, Any]]:
    trace = output / _PROJECTION
    if trace.exists() or trace.is_symlink():
        original = regular_file(output, _PROJECTION).read_bytes()
        rows = [json.loads(line) for line in original.splitlines()]
        projection_sha = checksum(original)
    else:
        rows, projection_sha = [], None
    body = (
        canonical(
            {
                "protocol_sha256": expected,
                "projection_sha256": projection_sha,
                "run_sha256": sha_file(regular_file(output, "run.json")),
            }
        )
        + b"\n"
    )
    link = output / "projection-seal.json"
    if link.exists() or link.is_symlink() or not seal:
        if regular_file(output, link.name).read_bytes() != body:
            raise ValueError(
                "native projection evidence differs from the archived trial"
            )
    else:
        write_new(link, body)
    return rows


def _recovered(run: Run, slot: Slot) -> tuple[Path, dict[str, Any]]:
    output, archived = prior._recover(run.judge_view(), slot)
    _projection(output, run.digest, seal=True)
    return output, archived


def _pause(run: Run, slot: Slot, reason: str) -> str:
    output = prior._output(run.judge_view(), slot)
    payload = (
        canonical(
            {
                "protocol_sha256": run.digest,
                "reason": reason,
                "slot": slot.slug,
                "archived_projection_sha256": sha_file(
                    regular_file(output, "projection-seal.json")
                ),
            }
        )
        + b"\n"
    )
    path = output / "pause.json"
    if path.exists() or path.is_symlink():
        if regular_file(output, "pause.json").read_bytes() != payload:
            raise ValueError(
                "resume acknowledgement differs from the archived supplemental slot"
            )
    else:
        write_new(path, payload)
    return checksum(payload)


def _recover_prefix(
    run: Run, *, for_close: bool = False
) -> tuple[tuple[Slot, ...], set[str], str | None, str | None, str | None]:
    batches, started = _state(run)
    view = run.judge_view()
    seen: set[str] = set()
    pause = pause_reason = permanent = None
    for slot in started:
        _, _, stop = prior._trace(view, slot, batches[slot.slug])
        output, archive = _recovered(run, slot)
        prior._track_thread(seen, archive)
        if stop in prior._PERMANENT:
            permanent = permanent or stop
        if (
            stop == prior._SLOT_LIMIT
            or archive["turn"]["status"] != "solved"
            or (output / "pause.json").exists()
        ):
            pause_reason = (
                prior._SLOT_LIMIT if stop == prior._SLOT_LIMIT else "native_interrupted"
            )
            if permanent is None or for_close:
                pause = _pause(run, slot, pause_reason)
    return started, seen, pause, pause_reason, permanent


def solve(
    run: Run,
    factory: prior.TransportFactory,
    authorize: Callable[[], None],
    *,
    resume: str | None = None,
) -> dict[str, Any]:
    if run.ledger.read_only:
        raise ValueError("the supplemental solver requires the original writer")
    if closed := read_closure(run):
        return _closed_status(closed)
    started, seen, pause, reason, permanent = _recover_prefix(run)
    if permanent is not None:
        return _close(run, permanent)
    if resume is not None and resume != pause:
        raise ValueError(
            "resume must acknowledge the latest preserved supplemental interruption"
        )
    view = run.judge_view()
    if len(started) < len(SLOTS) and not prior._can_reserve(view):
        return _close(run, "budget")
    if pause is not None and resume is None:
        return {
            "state": "paused",
            "reason": reason,
            "acknowledge": pause,
            "started": len(started),
        }
    if len(started) == len(SLOTS):
        return _close(run, "complete")
    authorize()
    client = frozen_client(view.protocol.model_dump())
    cases = {case.id: case for case in view.bank.cases}
    for slot in SLOTS[len(started) :]:
        if not prior._can_reserve(view):
            return _close(run, "budget")
        if shutil.disk_usage(run.root).free < prior._MIN_FREE:
            raise RuntimeError(
                "the private supplemental volume is below the original space floor"
            )
        trials = run.root / "trials"
        if not trials.exists():
            trials.mkdir(mode=0o700)
            sync_directory(run.root)
        output = prior._output(view, slot)
        output.mkdir(mode=0o700)
        sync_directory(trials)
        prompt = prior._input(view, slot)
        case = cases[slot.case]
        _export(Path(view.protocol.bank_path), case, output / "export")
        work = output / "export/source"
        head = clean_head(work)
        if head != view.protocol.start_heads[slot.case]:
            raise ValueError(
                "the supplemental export differs from the original starting commit"
            )
        write_record(
            output / "start.json",
            {
                "slot": asdict(slot),
                "protocol_sha256": run.digest,
                "head": head,
                "prompt_sha256": checksum(prompt),
            },
        )
        try:
            interrupted = run_native(
                client,
                rootfs_for(case.toolchain.model_dump()),
                run.root / "frozen/control",
                work,
                output,
                prompt,
                factory(slot, prompt),
                run.ledger,
                slot.slug,
                "formal",
            )
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            interrupted = True
        _, _, stop = prior._trace(view, slot, _state(run)[0][slot.slug])
        _, archive = _recovered(run, slot)
        prior._track_thread(seen, archive)
        if stop in prior._PERMANENT:
            return _close(run, stop)
        if (
            interrupted
            or stop == prior._SLOT_LIMIT
            or archive["turn"]["status"] != "solved"
        ):
            if slot != SLOTS[-1] and not prior._can_reserve(view):
                return _close(run, "budget")
            reason = stop or "native_interrupted"
            return {
                "state": "paused",
                "reason": reason,
                "acknowledge": _pause(run, slot, reason),
                "started": slot.order - 1,
            }
    return _close(run, "complete")


def close_paused(run: Run, pause: str) -> dict[str, Any]:
    if closed := read_closure(run):
        return _closed_status(closed)
    _, _, expected, _, permanent = _recover_prefix(run, for_close=True)
    if permanent is not None:
        return _close(run, permanent)
    if expected is None or expected != pause:
        raise ValueError(
            "permanent closure requires the recorded supplemental interruption"
        )
    return _close(run, "operator_closed")


def _metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "planned": len(rows),
        "valid_nonempty": sum(row["status"] in _VALID for row in rows),
        "passed": sum(row["status"] == "passed" for row in rows),
        "statuses": dict(Counter(row["status"] for row in rows)),
    }


def _summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    pairs = []
    unpaired = []
    for case in sorted({row["case"] for row in rows}):
        for iteration in (1, 2):
            subset = [
                row for row in rows if row["case"] == case and row["round"] == iteration
            ]
            if len(subset) == 1:
                unpaired.append(
                    {
                        key: subset[0][key]
                        for key in ("order", "case", "arm", "round", "status")
                    }
                )
            else:
                pairs.append(
                    {
                        "case": case,
                        "round": iteration,
                        "category": subset[0]["category"],
                        "completed": all(row["solved"] for row in subset),
                        "valid_nonempty": all(
                            row["status"] in _VALID for row in subset
                        ),
                        "outcomes": {row["arm"]: row["status"] for row in subset},
                    }
                )
    complete_cases = [
        case
        for case in sorted({row["case"] for row in rows})
        if sum(pair["case"] == case and pair["completed"] for pair in pairs) == 2
    ]
    stable = [
        case
        for case in complete_cases
        if all(
            qualifies(row) if row["arm"] == "native" else row["status"] == "passed"
            for row in rows
            if row["case"] == case
        )
    ]
    return {
        "arms": {
            arm: _metrics([row for row in rows if row["arm"] == arm])
            for arm in ("native", "oracle")
        },
        "strata": {
            category: {
                arm: _metrics(
                    [
                        row
                        for row in rows
                        if row["category"] == category and row["arm"] == arm
                    ]
                )
                for arm in ("native", "oracle")
            }
            for category in ("B", "C")
        },
        "pairs": pairs,
        "unpaired": unpaired,
        "pair_denominator": len(pairs),
        "same_round_completed": sum(row["completed"] for row in pairs),
        "same_round_valid_nonempty": sum(row["valid_nonempty"] for row in pairs),
        "two_round_observed_cases": complete_cases,
        "stable_cases": stable,
    }


def _compaction_counts(
    run: Run, slot: Slot, batch: list[dict[str, Any]]
) -> dict[str, int]:
    counts = dict.fromkeys(_COMPACT_METRICS, 0)
    counts["compact_reservations"] = sum(
        row["request_kind"] == "compact" for row in batch
    )
    trace_name = f"trials/{slot.slug}/gateway.jsonl"
    if not _present(run.root / trace_name):
        return counts
    events = load_events(regular_file(run.root, trace_name))
    verify_gateway(
        events,
        batch,
        run.protocol.attachments[slot.input_path],
        recoverable_prefix=True,
    )
    recap = None
    awaiting_solve = False
    for event in events:
        kind = event["event"]
        if kind not in ("dispatch", "http", "terminal"):
            continue
        record = batch[event["request"] - 1]
        compact = record["request_kind"] == "compact"
        if kind == "dispatch":
            if event.get("recap_sha256") != recap:
                raise ValueError(
                    "supplemental dispatch recap differs from the delivered summary"
                )
            if compact:
                counts["compact_dispatches"] += 1
            elif awaiting_solve:
                counts["compact_continuation_dispatches"] += 1
                awaiting_solve = False
        elif kind == "http" and compact:
            recap = None
            awaiting_solve = False
        elif kind == "terminal":
            summary = event.get("summary_sha256")
            if compact and event["outcome"] == "response.completed":
                if (
                    record["http"] != 200
                    or not event["metered"]
                    or not isinstance(summary, str)
                    or re.fullmatch(r"[0-9a-f]{64}", summary) is None
                ):
                    raise ValueError(
                        "completed supplemental compaction lacks a delivered summary"
                    )
                recap = summary
                awaiting_solve = True
                counts["compact_summaries_delivered"] += 1
            elif summary is not None:
                raise ValueError("unexpected supplemental compaction summary")
    return counts


def audit(run: Run) -> dict[str, Any]:
    closed = read_closure(run)
    view = run.judge_view()
    batches, started = _state(run)
    cases = {case.id: case for case in view.bank.cases}
    seen: set[str] = set()
    receipts: set[str] = set()
    traces: Counter[str] = Counter(
        dict.fromkeys(("dispatches", "terminals", *_COMPACT_METRICS), 0)
    )
    rows = []
    for slot in SLOTS:
        row = {
            **asdict(slot),
            "category": cases[slot.case].category,
            "status": "missing",
            "solved": False,
        }
        rows.append(row)
        if slot not in started:
            continue
        batch = batches[slot.slug]
        dispatches, terminals, stop = prior._trace(view, slot, batch)
        compactions = _compaction_counts(run, slot, batch)
        traces.update(dispatches=dispatches, terminals=terminals)
        traces.update(compactions)
        row["trace"] = {
            **request_counts(batch),
            "dispatches": dispatches,
            "terminals": terminals,
            **compactions,
            "stop": stop,
        }
        output = prior._output(view, slot)
        if not (output / "run.json").exists():
            if closed is not None:
                raise ValueError("a closed supplemental trial has no archive")
            row["status"] = "tool_or_environment_error"
            continue
        output, capture = prior._read(view, slot)
        prior._track_thread(seen, capture)
        row["projection"] = _projection(output, run.digest, seal=False)
        row["solved"] = capture["turn"]["status"] == "solved"
        row["status"] = "unscored" if row["solved"] else capture["turn"]["status"]
        link = output / "score.json"
        if (not row["solved"] or closed is None) and (
            link.exists() or link.is_symlink()
        ):
            raise ValueError(
                "a supplemental score exists outside the closed, solved set"
            )
        if not row["solved"] or not link.exists() and not link.is_symlink():
            continue
        if not receipts:
            judge_bank(run.root / "judge-bank", profile_sha(view.protocol.profile))
        verdict, failed, receipt = prior._score_read(view, slot, output, capture)
        if receipt in receipts:
            raise ValueError("a supplemental receipt is reused between slots")
        receipts.add(receipt)
        row["judge"] = verdict
        status = _evidence_status(verdict, capture["candidate"]["empty"])
        if status == "contract_failure" and (
            not failed
            or not failed <= set(view.protocol.profile.target_leaves[slot.case])
            or verdict["hidden"]["failed_leaves"] != len(failed)
        ):
            status = "incomplete_evidence"
        if status == "empty_submission" and capture["turn"]["clarification_signal"]:
            status = "clarification"
        row["status"] = status
    suffix = run.ledger.raw_records()[BASE_COUNT:]
    spent = sum(row["charge"] for row in suffix)
    result = {
        "protocol_sha256": run.digest,
        "original": run.original.identity,
        "closed": closed,
        "trials": rows,
        "summary": _summary(rows),
        "whole_round_billing": run.ledger.totals()["total"],
        "supplemental_billing": {
            **request_counts(suffix),
            **dict(traces),
            "upper_nano_cny": spent,
            "measured_peak_nano_cny": sum(
                row["charge"] for row in suffix if row["input_tokens"] is not None
            ),
            "input_tokens": sum(row["input_tokens"] or 0 for row in suffix),
            "cached_tokens": sum(row["cached_tokens"] or 0 for row in suffix),
            "output_tokens": sum(row["output_tokens"] or 0 for row in suffix),
        },
    }
    seal = run.root / "score-complete.json"
    if (seal.exists() or seal.is_symlink()) and json.loads(
        regular_file(run.root, seal.name).read_bytes()
    ) != result:
        raise ValueError("the supplemental score differs from the independent audit")
    return result


def score(run: Run) -> dict[str, Any]:
    if read_closure(run) is None:
        raise ValueError("permanently close supplemental solving before judge access")
    seal = run.root / "score-complete.json"
    if seal.exists() or seal.is_symlink():
        return audit(run)
    view = run.judge_view()
    batches, started = _state(run)
    eligible = []
    for slot in started:
        prior._trace(view, slot, batches[slot.slug])
        _compaction_counts(run, slot, batches[slot.slug])
        output, capture = prior._read(view, slot)
        require_inactive_scope(output, confirm=True)
        _projection(output, run.digest, seal=False)
        if capture["turn"]["status"] == "solved":
            eligible.append((slot, output, capture))
    if eligible:
        copy_judge_bank(
            Path(view.protocol.bank_path), run.root, view.protocol.profile, view.bank
        )
    for slot, output, capture in eligible:
        prior._score_one(view, slot, output, capture)
    report = audit(run)
    if any(row["status"] == "unscored" for row in report["trials"]):
        raise ValueError("supplemental scoring omitted an eligible run")
    write_record(seal, report)
    return audit(run)
