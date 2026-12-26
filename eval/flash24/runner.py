"""Run the scheduled native slots and score only after permanent closure."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from eval.flash.budget import (
    CANCELLED_UNSENT,
    CAP,
    REQUEST_LIMIT,
    RESERVATION,
    request_counts,
)
from eval.flash.evidence import formal_records, verify_gateway
from eval.flash.protocol import frozen_client, rootfs_for
from eval.flash.provider import PROVIDER_REJECTION, OfficialResponses
from eval.flash.replay import _RAW, _capture_end, _read_run
from eval.flash.runner import require_inactive_scope, run_native
from eval.flash24.bank import (
    ReceiptPin,
    audit_receipt,
    candidate_patch,
    copy_judge_bank,
    failed_leaves,
    judge_bank,
    profile_sha,
)
from eval.flash24.protocol import (
    BASELINE_COUNT,
    SLOTS,
    Run,
    canonical,
    check_prefix,
    clean_head,
    sync_directory,
    write_new,
    write_record,
)
from eval.oracle.__main__ import _export
from eval.oracle.bank import regular_file
from eval.oracle.receipt import RunPlan
from eval.pilot.experiment import _MIN_FREE, _evidence_status, decision
from eval.pilot.preflight import load_events
from eval.pilot.protocol import Slot, checksum
from eval.pilot.runtime import sha_file

TransportFactory = Callable[[Slot, bytes], OfficialResponses]
_KNOWN_PROVIDER = {
    "reasoning_history",
    "continuation_order",
    "tool_pair",
    "context_length",
    "invalid_request",
}
_TRANSIENT = {
    "caller_interrupted",
    "gateway_handler_failure",
    "request_body_read",
    "request_deadline",
    "official_tls_preconnect",
    "provider_stream_failure",
}
_SLOT_LIMIT = "slot_request_limit"
_PERMANENT = {
    "complete",
    "budget",
    "provider_denied",
    "request_contract",
    "operator_closed",
}


def _output(run: Run, slot: Slot) -> Path:
    path = run.root / "trials" / slot.slug
    if path.resolve() != path or (path.exists() and not path.is_dir()):
        raise ValueError("trial directory uses an unexpected alias")
    return path


def _input(run: Run, slot: Slot) -> bytes:
    prompt = regular_file(run.root / "frozen", slot.input_path).read_bytes()
    if checksum(prompt) != run.protocol.attachments[slot.input_path]:
        raise ValueError("slot input differs from the frozen bytes")
    return prompt


def _can_reserve(run: Run) -> bool:
    return run.ledger.totals()["total"]["upper_nano"] + RESERVATION <= CAP


def _state(run: Run) -> tuple[dict[str, list[dict[str, Any]]], tuple[Slot, ...]]:
    records = run.ledger.records()
    check_prefix(records)
    batches = formal_records(list(SLOTS), records)
    indices = {slot.slug: slot.order for slot in SLOTS}
    found = [indices[row["slot"]] for row in records[BASELINE_COUNT:]]
    if found != sorted(found):
        raise ValueError("formal reservations are not in the original slot order")
    trials = run.root / "trials"
    if trials.resolve() != trials or (
        trials.exists()
        and (
            not trials.is_dir() or any(p.name not in indices for p in trials.iterdir())
        )
    ):
        raise ValueError("formal trial inventory differs from the schedule")
    started = tuple(
        slot for slot in SLOTS if batches[slot.slug] or _output(run, slot).exists()
    )
    if started != SLOTS[: len(started)]:
        raise ValueError("started slots are not a prefix of the reviewed schedule")
    if any(not _output(run, slot).is_dir() for slot in started):
        raise ValueError("a reservation lost its original trial directory")
    return batches, started


def _closure(run: Run) -> dict[str, Any] | None:
    path = run.root / "solve-closed.json"
    if not path.exists() and not path.is_symlink():
        return None
    data = json.loads(regular_file(run.root, "solve-closed.json").read_bytes())
    batches, started = _state(run)
    if (
        set(data) != {"protocol_sha256", "reason", "started", "records_sha256"}
        or data["protocol_sha256"] != run.digest
        or data["reason"] not in _PERMANENT
        or data["started"] != [slot.slug for slot in started]
        or data["records_sha256"] != checksum(canonical(batches))
        or (data["reason"] == "complete" and started != SLOTS)
    ):
        raise ValueError("solver closure differs from the frozen trial state")
    return data


def _close(run: Run, reason: str) -> dict[str, Any]:
    if reason not in _PERMANENT:
        raise ValueError("invalid terminal reason")
    batches, started = _state(run)
    record = {
        "protocol_sha256": run.digest,
        "reason": reason,
        "started": [slot.slug for slot in started],
        "records_sha256": checksum(canonical(batches)),
    }
    write_record(run.root / "solve-closed.json", record)
    return {"state": "closed", "reason": reason, "started": len(started)}


def _read(run: Run, slot: Slot) -> tuple[Path, dict[str, Any]]:
    output = _output(run, slot)
    path = regular_file(output, "run.json")
    raw = json.loads(path.read_bytes())
    present = {
        name
        for name in _RAW
        if (output / name).exists() or (output / name).is_symlink()
    }
    if present != set(raw["artifacts"]):
        raise ValueError("trial archive omits or invents a native artifact")
    for name in present:
        regular_file(output, name)
    if "start.json" in present:
        start = json.loads(regular_file(output, "start.json").read_bytes())
        if start != {
            "slot": asdict(slot),
            "protocol_sha256": run.digest,
            "head": run.protocol.start_heads[slot.case],
            "prompt_sha256": checksum(_input(run, slot)),
        }:
            raise ValueError(
                "trial start differs from the frozen single starting commit"
            )
    if raw["turn"]["status"] == "solved" and (
        present != set(_RAW) or raw["candidate"] is None
    ):
        raise ValueError("completed trial is missing its native capture")
    return _read_run(run.root, slot, run.digest, run.ledger)


def _trace(
    run: Run,
    slot: Slot,
    rows: list[dict[str, Any]],
) -> tuple[int, int, str | None]:
    if len(rows) > REQUEST_LIMIT:
        raise ValueError("slot reservations exceed the frozen request limit")
    output = _output(run, slot)
    trace = output / "gateway.jsonl"
    if trace.exists() or trace.is_symlink():
        events = load_events(regular_file(output, "gateway.jsonl"))
        proof = verify_gateway(
            events,
            rows,
            checksum(_input(run, slot)),
            recoverable_prefix=True,
        )
        dispatched, terminals = proof.dispatches, proof.terminals
        if proof.provider_denied:
            return dispatched, terminals, "provider_denied"
    else:
        # An interruption may occur after the first reservation and before the
        # first dispatch event is durable. Its full reservation remains liable.
        if rows and (
            len(rows) != 1
            or not (output / "launch.json").is_file()
            or rows[0]["outcome"] not in (None, CANCELLED_UNSENT)
        ):
            raise ValueError("formal ledger entries have no recoverable gateway trace")
        events = []
        dispatched = terminals = 0
    rejected = {
        event["reason"] for event in events if event["event"] == "local_rejection"
    }
    if "provider_authorization_or_balance" in rejected or any(
        row["http"] in PROVIDER_REJECTION for row in rows
    ):
        return dispatched, terminals, "provider_denied"
    if rejected - _TRANSIENT - {"budget_or_request_limit"} or any(
        event["event"] == "provider_error" and event["category"] in _KNOWN_PROVIDER
        for event in events
    ):
        return dispatched, terminals, "request_contract"
    if "budget_or_request_limit" in rejected:
        # The frozen relay counts verified dispatches. Its durable ledger also
        # limits reservation ordinals, including a reservation cancelled unsent.
        if len(rows) == REQUEST_LIMIT:
            return dispatched, terminals, _SLOT_LIMIT
        # Slot slugs have the zero-padded order prefix checked by _state.
        # Charges from later slots must not explain an earlier limit event.
        used = sum(
            row["charge"]
            for row in run.ledger.records()
            if row["phase"] != "formal" or row["slot"] <= slot.slug
        )
        if used + RESERVATION > CAP:
            return dispatched, terminals, "budget"
        raise ValueError("gateway limit has no matching reservation or budget evidence")
    return dispatched, terminals, None


def _pause(run: Run, slot: Slot, reason: str) -> str:
    output = _output(run, slot)
    file = output / "pause.json"
    record = {
        "protocol_sha256": run.digest,
        "reason": reason,
        "slot": slot.slug,
        "run_sha256": sha_file(regular_file(output, "run.json")),
    }
    payload = canonical(record) + b"\n"
    if file.exists() or file.is_symlink():
        if regular_file(output, "pause.json").read_bytes() != payload:
            raise ValueError("pause acknowledgement differs from the archived trial")
    else:
        write_new(file, payload)
    return checksum(payload)


def _reclaim(output: Path, archived: dict[str, Any]) -> None:
    for path in (output / "solver-cache", output / "export"):
        if path.is_symlink():
            raise ValueError("trial scratch directory uses an alias")
        if path.exists() and (
            path.name == "solver-cache" or archived["candidate"] is not None
        ):
            shutil.rmtree(path)


def _recover(run: Run, slot: Slot) -> tuple[Path, dict[str, Any]]:
    output = _output(run, slot)
    require_inactive_scope(output, confirm=True)
    path = output / "run.json"
    if not path.exists() and not path.is_symlink():
        if (output / "run.pending.json").is_symlink():
            raise ValueError("a pending archive uses an alias")
        _capture_end(output, slot, run.digest, run.ledger)
        sync_directory(output)
    validated, data = _read(run, slot)
    _reclaim(validated, data)
    return validated, data


def _track_thread(seen: set[str], data: dict[str, Any]) -> None:
    if thread := data["turn"].get("thread"):
        if thread in seen:
            raise ValueError("one native session cannot serve multiple formal slots")
        seen.add(thread)


def solve(
    run: Run,
    transport_factory: TransportFactory,
    *,
    resume: str | None = None,
    authorize: Callable[[], None] | None = None,
) -> dict[str, Any]:
    if run.ledger.read_only:
        raise ValueError("the writer must own the bound Round 2 ledger")
    if closed := _closure(run):
        return {
            "state": "closed",
            "reason": closed["reason"],
            "started": len(closed["started"]),
        }
    batches, started = _state(run)
    pause = None
    pause_reason = None
    seen: set[str] = set()
    # Validate the full prefix even when the next slot is unaffordable.
    for slot in started:
        _dispatches, _terminals, stop = _trace(run, slot, batches[slot.slug])
        if stop is not None and stop in _PERMANENT:
            _recover(run, slot)
            return _close(run, stop)
        output, archived = _recover(run, slot)
        _track_thread(seen, archived)
        if (
            stop == _SLOT_LIMIT
            or archived["turn"]["status"] != "solved"
            or (output / "pause.json").exists()
        ):
            pause_reason = stop or "native_interrupted"
            pause = _pause(run, slot, pause_reason)
    if resume is not None and resume != pause:
        raise ValueError("resume must name the latest preserved interruption")
    if len(started) < len(SLOTS) and not _can_reserve(run):
        return _close(run, "budget")
    if pause is not None and resume is None:
        return {
            "state": "paused",
            "reason": pause_reason,
            "acknowledge": pause,
            "started": len(started),
        }
    if len(started) == len(SLOTS):
        return _close(run, "complete")
    if authorize is not None:
        authorize()
    elif run.protocol.purpose == "formal":
        raise ValueError("formal dispatch requires explicit service authorization")

    client = frozen_client(run.protocol.model_dump())
    cases = {case.id: case for case in run.bank.cases}
    for slot in SLOTS[len(started) :]:
        if not _can_reserve(run):
            return _close(run, "budget")
        if shutil.disk_usage(run.root).free < _MIN_FREE:
            raise RuntimeError(
                "the private evaluation volume is below the original space floor"
            )
        trials = run.root / "trials"
        if not trials.exists():
            trials.mkdir(mode=0o700)
            sync_directory(run.root)
        output = _output(run, slot)
        output.mkdir(mode=0o700)
        sync_directory(trials)
        prompt = _input(run, slot)
        case = cases[slot.case]
        bank_path = Path(run.protocol.bank_path)
        _export(bank_path, case, output / "export")
        work = output / "export/source"
        if clean_head(work) != run.protocol.start_heads[slot.case]:
            raise ValueError("exported Git commit differs from the reviewed start")
        write_record(
            output / "start.json",
            {
                "slot": asdict(slot),
                "protocol_sha256": run.digest,
                "head": run.protocol.start_heads[slot.case],
                "prompt_sha256": checksum(prompt),
            },
        )
        try:
            paused = run_native(
                client,
                rootfs_for(case.toolchain.model_dump()),
                run.root / "frozen/control",
                work,
                output,
                prompt,
                transport_factory(slot, prompt),
                run.ledger,
                slot.slug,
                "formal",
            )
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            # The new directory is already a started slot, including on setup
            # failure. Recover it only after the launcher has stopped.
            paused = True
        rows = _state(run)[0][slot.slug]
        _dispatches, _terminals, stop = _trace(run, slot, rows)
        _, archived = _recover(run, slot)
        _track_thread(seen, archived)
        if stop is not None and stop in _PERMANENT:
            return _close(run, stop)
        if stop == _SLOT_LIMIT or paused or archived["turn"]["status"] != "solved":
            if slot.order < len(SLOTS) and not _can_reserve(run):
                return _close(run, "budget")
            reason = stop or "native_interrupted"
            return {
                "state": "paused",
                "reason": reason,
                "acknowledge": _pause(run, slot, reason),
                "started": slot.order,
            }
    return _close(run, "complete")


def close_paused(run: Run, resume: str) -> dict[str, Any]:
    if closed := _closure(run):
        return {
            "state": "closed",
            "reason": closed["reason"],
            "started": len(closed["started"]),
        }
    batches, started = _state(run)
    pause = None
    for slot in started:
        _, _, stop = _trace(run, slot, batches[slot.slug])
        output, archived = _recover(run, slot)
        if (
            stop == _SLOT_LIMIT
            or archived["turn"]["status"] != "solved"
            or (output / "pause.json").exists()
        ):
            pause = _pause(
                run, slot, _SLOT_LIMIT if stop == _SLOT_LIMIT else "native_interrupted"
            )
    if resume != pause:
        raise ValueError("permanent closure requires the exact paused run digest")
    return _close(run, "operator_closed")


def _score_read(
    run: Run,
    slot: Slot,
    output: Path,
    archived: dict[str, Any],
) -> tuple[dict[str, Any], set[str], str]:
    cli = json.loads(regular_file(output, "judge-cli.json").read_bytes())
    returned = cli["result"]
    pin = ReceiptPin(id=returned["receipt"], sha256=returned["receipt_sha256"])
    profile = run.protocol.profile
    receipt = audit_receipt(
        run.root / "judge-bank",
        run.bank,
        profile.material_sha256,
        pin,
        RunPlan(kind="judge", case=slot.case),
    )
    (trial,) = receipt.trials
    candidate = archived["candidate"]
    payload = (
        None
        if candidate["untracked"]
        else candidate_patch(regular_file(output, "candidate.diff"))
    )
    if (
        canonical(returned)
        != canonical(
            {
                "case": slot.case,
                "receipt": pin.id,
                "receipt_sha256": pin.sha256,
                "profile_sha256": profile_sha(profile),
                **asdict(trial.verdict),
            }
        )
        or cli["returncode"] != int(trial.verdict.status != "passed")
        or (trial.patch.sha256 if trial.patch is not None else None)
        != (checksum(payload) if payload is not None else None)
    ):
        raise ValueError("strict judge result or patch binding differs")
    link = {
        "protocol_sha256": run.digest,
        "run_sha256": sha_file(regular_file(output, "run.json")),
        "judge_cli_sha256": sha_file(regular_file(output, "judge-cli.json")),
        "receipt": pin.id,
        "receipt_sha256": pin.sha256,
        "profile_sha256": profile_sha(profile),
    }
    link_path = output / "score.json"
    if not link_path.exists() and not link_path.is_symlink():
        raise FileNotFoundError("candidate has no score link")
    if json.loads(regular_file(output, "score.json").read_bytes()) != link:
        raise ValueError("score link differs from the judge CLI and original run")
    directory = run.root / "judge-bank/results" / pin.id / trial.key.directory
    return asdict(trial.verdict), failed_leaves(directory, trial), pin.id


def _score_one(run: Run, slot: Slot, output: Path, archived: dict[str, Any]) -> None:
    judge_out = output / "judge-cli.json"
    link_path = output / "score.json"
    if link_path.exists() or link_path.is_symlink():
        _score_read(run, slot, output, archived)
        return
    profile = run.protocol.profile
    if not judge_out.exists() and not judge_out.is_symlink():
        patch = (
            output
            if archived["candidate"]["untracked"]
            else regular_file(output, "candidate.diff")
        )
        command = [
            sys.executable,
            "-m",
            "eval.flash24",
            "judge",
            str(run.root / "judge-bank"),
            profile_sha(profile),
            checksum(canonical(run.protocol.entry_sources)),
            slot.case,
            str(patch),
        ]
        result = subprocess.run(
            command,
            env={
                "PATH": os.environ.get("PATH", os.defpath),
                "LC_ALL": "C.UTF-8",
                "HF_HUB_OFFLINE": "1",
                "GIT_NO_LAZY_FETCH": "1",
            },
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            check=False,
        )
        if result.returncode not in (0, 1):
            raise RuntimeError("P2.4 judge did not produce a receipt")
        write_record(
            judge_out,
            {"returncode": result.returncode, "result": json.loads(result.stdout)},
        )
    returned = json.loads(regular_file(output, "judge-cli.json").read_bytes())["result"]
    write_record(
        link_path,
        {
            "protocol_sha256": run.digest,
            "run_sha256": sha_file(regular_file(output, "run.json")),
            "judge_cli_sha256": sha_file(judge_out),
            "receipt": returned["receipt"],
            "receipt_sha256": returned["receipt_sha256"],
            "profile_sha256": profile_sha(profile),
        },
    )
    _score_read(run, slot, output, archived)


def score(run: Run) -> dict[str, Any]:
    closed = _closure(run)
    if closed is None:
        raise ValueError("complete or permanently close solving before judge access")
    result_path = run.root / "score-complete.json"
    if result_path.exists() or result_path.is_symlink():
        return audit(run)
    batches, started = _state(run)
    scored = []
    seen: set[str] = set()
    for slot in started:
        _trace(run, slot, batches[slot.slug])
        output, archived = _read(run, slot)
        require_inactive_scope(output, confirm=True)
        _track_thread(seen, archived)
        if archived["turn"]["status"] == "solved":
            scored.append((slot, output, archived))
    if scored:
        copy_judge_bank(
            Path(run.protocol.bank_path), run.root, run.protocol.profile, run.bank
        )
    for slot, output, archived in scored:
        _score_one(run, slot, output, archived)
    report = audit(run)
    if any(row["status"] == "unscored" for row in report["trials"]):
        raise ValueError("scoring did not cover the whole eligible prefix")
    write_record(result_path, report)
    return audit(run)


def audit(run: Run) -> dict[str, Any]:
    closed = _closure(run)
    batches, started = _state(run)
    rows = []
    threads: set[str] = set()
    receipts: set[str] = set()
    counts: Counter[str] = Counter()
    cases = {case.id: case for case in run.bank.cases}
    for slot in SLOTS:
        row = {
            **asdict(slot),
            "category": cases[slot.case].category,
            "status": "missing",
        }
        rows.append(row)
        if slot not in started:
            continue
        tally = batches[slot.slug]
        dispatches, terminals, stop = _trace(run, slot, tally)
        counts.update(request_counts(tally))
        counts.update(dispatches=dispatches, terminals=terminals)
        if stop is not None:
            row["stop_reason"] = stop
        output = _output(run, slot)
        if not (output / "run.json").is_file():
            if closed is not None:
                raise ValueError("a closed slot has no captured run")
            row["status"] = "tool_or_environment_error"
            continue
        output, archived = _read(run, slot)
        _track_thread(threads, archived)
        row["runtime"] = archived["turn"]
        solved = row["runtime"]["status"] == "solved"
        link = output / "score.json"
        if (not solved or closed is None) and (link.exists() or link.is_symlink()):
            raise ValueError("a score exists outside the closed, completed solve set")
        row["status"] = "unscored" if solved else row["runtime"]["status"]
        if not solved or not link.is_file():
            continue
        if not receipts:
            judge_bank(run.root / "judge-bank", profile_sha(run.protocol.profile))
        verdict, failed, receipt = _score_read(run, slot, output, archived)
        if receipt in receipts:
            raise ValueError("a scored receipt already belongs to another slot")
        receipts.add(receipt)
        row["judge"] = verdict
        empty = archived["candidate"]["empty"]
        status = _evidence_status(verdict, empty)
        if status == "contract_failure" and (
            not failed
            or not failed <= set(run.protocol.profile.target_leaves[slot.case])
            or verdict["hidden"]["failed_leaves"] != len(failed)
        ):
            status = "incomplete_evidence"
        if status == "empty_submission" and row["runtime"]["clarification_signal"]:
            status = "clarification"
        row["status"] = status
        row["nonempty"] = not empty
    summary = decision(rows)
    threshold = summary.pop("recommend_stage_3")
    pairs = [
        [row for row in rows if row["case"] == key and row["round"] == round_number]
        for key in cases
        for round_number in (1, 2)
    ]
    summary["same_round_completed_pairs"] = sum(
        all(row.get("runtime", {}).get("status") == "solved" for row in pair)
        for pair in pairs
    )
    summary["same_round_valid_nonempty_pairs"] = sum(
        all(
            row["status"]
            in {"passed", "contract_failure", "public_failure", "compile_error"}
            for row in pair
        )
        for pair in pairs
    )
    summary["strata"] = {
        name: {
            "planned_cases": sum(
                (item.category == "C") == (name == "synthetic")
                for item in cases.values()
            ),
            "qualifying_count": sum(
                (cases[key].category == "C") == (name == "synthetic")
                for key in summary["qualifying_cases"]
            ),
        }
        for name in ("upstream", "synthetic")
    }
    summary["preregistered_threshold_met"] = (
        threshold if run.protocol.purpose == "formal" else None
    )
    if run.protocol.purpose == "rehearsal":
        summary["synthetic_threshold_check"] = threshold
    report = {
        "purpose": run.protocol.purpose,
        "protocol_sha256": run.digest,
        "closed": closed,
        "trials": rows,
        "decision": summary,
        "formal_trace": dict(counts),
        "billing": run.ledger.totals(),
    }
    seal = run.root / "score-complete.json"
    if (seal.exists() or seal.is_symlink()) and canonical(
        json.loads(regular_file(run.root, "score-complete.json").read_bytes())
    ) != canonical(report):
        raise ValueError("the scored report differs from its read-only recomputation")
    return report
