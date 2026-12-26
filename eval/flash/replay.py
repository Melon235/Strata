"""Freeze, solve, score and re-audit the same sixteen scheduled Flash slots."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from eval.flash.budget import (
    CAP,
    POLICY,
    POLICY_SHA,
    RESERVATION,
    Ledger,
    amount,
    request_counts,
)
from eval.flash.evidence import (
    ProviderDenied,
    formal_records,
    preflight_paths,
    summarize_traces,
    verify_gateway,
    verify_preflight,
)
from eval.flash.preflight import (
    PREFLIGHT_FORMAT,
    verify_completed_attempts,
    verify_preflight_attempt,
)
from eval.flash.protocol import (
    BANK,
    CREDENTIALS,
    SOL,
    SOL_AUDIT,
    SOL_PROTOCOL,
    SOL_REVISION,
    frozen_client,
    rootfs_for,
    runtime_identity,
    verified_sol,
)
from eval.flash.provider import (
    EFFORT,
    MODEL,
    PROVIDER_REJECTION,
    RESPONSES,
    OfficialResponses,
)
from eval.flash.runner import inspect_turn, require_inactive_scope, run_native
from eval.flash.transport import TOOLS
from eval.oracle.__main__ import _export
from eval.pilot.experiment import (
    _MIN_FREE,
    _bound_trial,
    _candidate,
    _evidence_status,
    _git_output,
    decision,
    prepare_judge,
)
from eval.pilot.preflight import SYNTHETIC_PROMPT, _attest_isolation, load_events
from eval.pilot.protocol import Slot, checksum, verified_bank
from eval.pilot.runtime import WALL_SECONDS, sha_file, write_json

_RAW = (
    "launch.json",
    "process.json",
    "client.jsonl",
    "client-diagnostics.json",
    "gateway.jsonl",
    "candidate.diff",
    "changed.bin",
    "untracked.bin",
    "start.json",
)
_ARCHIVED_SOLVER = "49c94a303697280ab77f7d0af878f24483b0706c"
_PILOT_SOURCES = (
    "entry.py",
    "experiment.py",
    "gateway.py",
    "preflight.py",
    "protocol.py",
    "runtime.py",
)


def _sources() -> dict[str, str]:
    directory = Path(__file__).parent
    return {
        f"flash/{path.name}": sha_file(path) for path in sorted(directory.glob("*.py"))
    } | {
        f"pilot/{name}": sha_file(directory.parent / "pilot" / name)
        for name in _PILOT_SOURCES
    }


def _archived_sources() -> dict[str, str]:
    repository = Path(__file__).resolve().parents[2]

    def git_bytes(*args: str) -> bytes:
        return subprocess.check_output(
            ["git", *args],
            cwd=repository,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        )

    files = (
        git_bytes(
            "ls-tree", "-rz", "--name-only", _ARCHIVED_SOLVER, "--", "eval/flash/"
        )
        .decode()
        .split("\0")
    )
    names = [name for name in files if name.endswith(".py")]
    names.extend(f"eval/pilot/{name}" for name in _PILOT_SOURCES)
    return {
        name.removeprefix("eval/"): checksum(
            git_bytes("show", f"{_ARCHIVED_SOLVER}:{name}")
        )
        for name in names
    }


def freeze(root: Path, preflight_name: str, ledger: Ledger) -> str:
    if re.fullmatch(r"[a-z0-9-]{1,40}", preflight_name) is None:
        raise ValueError("invalid synthetic preflight label")
    if (root / "frozen").exists() or any(
        r["phase"] == "formal" for r in ledger.records()
    ):
        raise ValueError("the experiment has already been frozen or started")
    source = root / "preflight" / preflight_name
    witness = json.loads((source / "verification.json").read_bytes())
    previous = verified_sol()
    toolchains = {
        case["toolchain"]["go_version"] for case in previous["cases"].values()
    }
    verify_preflight(root, toolchains, ledger.records(), guard_dispatch=True)
    verify_completed_attempts(root, previous, ledger.records())
    verify_preflight_attempt(root, preflight_name, ledger)
    if (
        witness.get("format") != PREFLIGHT_FORMAT
        or witness["model"] != MODEL
        or witness["effort"] != EFFORT
        or witness["policy_sha256"] != POLICY_SHA
        or witness["runtime"] != runtime_identity()
        or witness["client"] != previous["client"]
        or set(witness["proof"]) != toolchains
        or any(
            sha_file(source / "control" / name) != digest
            for name, digest in witness["control"].items()
        )
    ):
        raise ValueError("synthetic witness differs from the proposed freeze")
    for version, records in witness["proof"].items():
        turn = inspect_turn(
            source / version,
            [r for r in ledger.records() if r["slot"] == records["slot"]],
            checksum(SYNTHETIC_PROMPT),
        )
        if (
            records["positive_controls"] != 2
            or not records["smoke"]
            or not records["go_test"]
            or records["turn"] != turn
            or turn["status"] != "solved"
            or records["blocked_connect_errno"]
            != _attest_isolation(source / version / "isolation", version)
            or any(
                sha_file(source / version / name) != digest
                for name, digest in records["attachments"].items()
            )
        ):
            raise ValueError("preflight witness changed or failed")
    target = root / "preparing-frozen"
    target.mkdir(mode=0o700)
    shutil.copytree(source / "control", target / "control")
    shutil.copytree(SOL / "frozen/inputs", target / "inputs")
    shutil.copyfile(source / "verification.json", target / "preflight.json")
    attachments = {
        path.relative_to(target).as_posix(): sha_file(path)
        for path in sorted(target.rglob("*"))
        if path.is_file()
    }
    write_json(
        target / "protocol.json",
        {
            "format": 1,
            "model": MODEL,
            "effort": EFFORT,
            "endpoint": RESPONSES,
            "tool_names": TOOLS,
            "wall_seconds": WALL_SECONDS,
            "context_limit": 131072,
            "budget_policy": POLICY,
            "policy_sha256": POLICY_SHA,
            "preflight": preflight_name,
            "sol_protocol_sha256": SOL_PROTOCOL,
            "sol_audit_sha256": SOL_AUDIT,
            "sol_solver_revision": SOL_REVISION,
            "bank_sha256": previous["bank_sha256"],
            "judge_sha256": previous["judge_sha256"],
            "cases": previous["cases"],
            "schedule": previous["schedule"],
            "client": previous["client"],
            "sources": _sources(),
            "attachments": attachments,
        },
    )
    digest = sha_file(target / "protocol.json")
    (target / "protocol.sha256").write_text(digest + "\n", encoding="ascii")
    target.rename(root / "frozen")
    return digest


def read_frozen(root: Path, expected: str) -> dict[str, Any]:
    return _read_frozen(root, expected, _sources())


def _read_frozen(root: Path, expected: str, sources: dict[str, str]) -> dict[str, Any]:
    frozen = root / "frozen"
    digest = (frozen / "protocol.sha256").read_text().strip()
    if expected != digest or sha_file(frozen / "protocol.json") != digest:
        raise ValueError("Flash replay protocol digest differs")
    protocol = json.loads((frozen / "protocol.json").read_bytes())
    preflight_name = protocol.get("preflight")
    if (
        protocol["model"] != MODEL
        or protocol["effort"] != EFFORT
        or protocol["endpoint"] != RESPONSES
        or protocol["policy_sha256"] != POLICY_SHA
        or protocol["budget_policy"] != POLICY
        or protocol["sol_protocol_sha256"] != SOL_PROTOCOL
        or protocol["tool_names"] != list(TOOLS)
        or protocol["sources"] != sources
        or not isinstance(preflight_name, str)
        or re.fullmatch(r"[a-z0-9-]{1,40}", preflight_name) is None
    ):
        raise ValueError("the runner or budget policy differs from its freeze")
    original = verified_sol(inputs=False)
    if any(
        protocol[k] != original[k]
        for k in ("bank_sha256", "judge_sha256", "cases", "schedule")
    ):
        raise ValueError("the paired schedule or source bank differs from Sol's")
    for name, sha in protocol["attachments"].items():
        path = frozen / name
        if (
            path.resolve(strict=True) != path
            or not path.is_relative_to(frozen)
            or sha_file(path) != sha
        ):
            raise ValueError("Flash freeze attachment differs")
        if name.startswith("inputs/") and sha_file(SOL / "frozen" / name) != sha:
            raise ValueError(
                "the Flash task bytes differ from their authorized Sol equivalents"
            )
    return protocol


def _slot_rows(ledger: Ledger, slot: Slot) -> list[dict[str, Any]]:
    return [
        r for r in ledger.records() if r["slot"] == slot.slug and r["phase"] == "formal"
    ]


def verify_evidence(
    root: Path, expected: str, ledger: Ledger, *, archived: bool = False
) -> dict[str, Any]:
    sources = _archived_sources() if archived else _sources()
    protocol = _read_frozen(root, expected, sources)
    return summarize_traces(root, protocol, ledger.records(), legacy=archived)


def _recovery_counts(
    output: Path, records: list[dict[str, Any]], input_path: Path
) -> dict[str, int | None]:
    try:
        evidence = verify_gateway(
            load_events(output / "gateway.jsonl"), records, sha_file(input_path)
        )
        dispatches = evidence.dispatches
    except (OSError, ValueError, TypeError, KeyError):
        dispatches = None
    return {**request_counts(records), "dispatches": dispatches}


def _capture_end(
    output: Path, slot: Slot, expected: str, ledger: Ledger
) -> dict[str, Any]:
    records = _slot_rows(ledger, slot)
    input_path = output.parent.parent / "frozen" / slot.input_path
    candidate = None
    try:
        raw = json.loads((output / "start.json").read_bytes())
        prompt_sha = sha_file(input_path)
        if (
            raw["slot"] != asdict(slot)
            or raw["protocol_sha256"] != expected
            or raw["prompt_sha256"] != prompt_sha
        ):
            raise ValueError("the original export differs from its frozen slot")
        candidate = _candidate(output / "export/source", output, raw["head"])
        turn = inspect_turn(output, records, prompt_sha)
    except (OSError, KeyError, ValueError, TypeError) as error:
        turn = {
            "status": "tool_or_environment_error",
            "thread": None,
            **_recovery_counts(output, records, input_path),
            "capture_error": type(error).__name__,
            "accounted_nano_cny": sum(r["charge"] for r in records),
        }
    record = {
        "slot": asdict(slot),
        "protocol_sha256": expected,
        "candidate": candidate,
        "turn": turn,
        "artifacts": {
            name: sha_file(output / name) for name in _RAW if (output / name).is_file()
        },
    }
    pending = output / "run.pending.json"
    write_json(pending, record)
    pending.replace(output / "run.json")
    return record


def _capture_and_report(
    output: Path, slot: Slot, expected: str, ledger: Ledger
) -> None:
    result = _capture_end(output, slot, expected, ledger)
    print(
        json.dumps(
            {
                "slot": slot.slug,
                "status": result["turn"]["status"],
                **{
                    name: result["turn"][name]
                    for name in (
                        "reservations",
                        "requests",
                        "dispatches",
                        "cancelled_unsent",
                        "unknown",
                    )
                },
                "empty": result["candidate"] is not None
                and result["candidate"]["empty"],
                "upper_cny": amount(ledger.totals()["total"]["upper_nano"]),
            }
        ),
        flush=True,
    )


def _close_solve(closed: Path, expected: str, reason: str, **details: Any) -> None:
    pending = closed.with_suffix(".pending.json")
    write_json(pending, {"protocol_sha256": expected, "reason": reason, **details})
    pending.replace(closed)
    print(json.dumps({"stop": reason, **details}), flush=True)


def _check_slot_gateway(
    root: Path, slot: Slot, output: Path, records: list[dict[str, Any]]
) -> bool:
    evidence = verify_gateway(
        load_events(output / "gateway.jsonl"),
        records,
        sha_file(root / "frozen" / slot.input_path),
        recoverable_prefix=True,
    )
    return evidence.provider_denied or any(
        r["http"] in PROVIDER_REJECTION for r in records
    )


def solve(root: Path, expected: str, ledger: Ledger) -> None:
    protocol = read_frozen(root, expected)
    closed = root / "solve-closed.json"
    if closed.exists():
        if json.loads(closed.read_bytes())["protocol_sha256"] != expected:
            raise ValueError("solver closure differs from the frozen protocol")
        return
    slots = [Slot(**row) for row in protocol["schedule"]]
    records = formal_records(slots, ledger.records())
    trials = root / "trials"
    if trials.is_symlink() or (trials.exists() and not trials.is_dir()):
        raise ValueError("formal trials must use the original directory")

    started = 0
    for index, slot in enumerate(slots, 1):
        output = trials / slot.slug
        if output.exists() or output.is_symlink() or records[slot.slug]:
            started = index

    missing = []
    invalid = []
    invalid_traces = []
    denied = False
    for slot in slots[:started]:
        output = trials / slot.slug
        batch = records[slot.slug]
        denied |= any(r["http"] in PROVIDER_REJECTION for r in batch)
        if output.is_symlink() or not output.is_dir():
            missing.append(slot.slug)
            continue
        require_inactive_scope(output)
        archived = output / "run.json"
        if not archived.exists() and not archived.is_symlink():
            _capture_and_report(output, slot, expected, ledger)
        try:
            denied |= _check_slot_gateway(root, slot, output, batch)
        except (OSError, ValueError):
            invalid_traces.append(slot.slug)
        try:
            if archived.is_symlink():
                raise ValueError("invalid run archive")
            _read_run(root, slot, expected, ledger)
        except (AttributeError, OSError, ValueError, KeyError, TypeError):
            invalid.append(slot.slug)
    if missing or invalid or invalid_traces or denied:
        _close_solve(
            closed,
            expected,
            "provider_authorization_or_balance"
            if denied and not invalid_traces
            else "missing_evidence",
            **({"missing_slots": missing} if missing else {}),
            **({"invalid_archives": invalid} if invalid else {}),
            **({"invalid_traces": invalid_traces} if invalid_traces else {}),
        )
        return

    versions = {case["toolchain"]["go_version"] for case in protocol["cases"].values()}
    try:
        all_records = ledger.records()
        verify_preflight(
            root,
            versions,
            all_records,
            admission=protocol["preflight"],
            guard_dispatch=True,
        )
        verify_completed_attempts(root, protocol, all_records)
        for path, _ in preflight_paths(root, versions).values():
            if (path.parent / "launch.json").is_file():
                require_inactive_scope(path.parent, confirm=True)
    except ProviderDenied:
        _close_solve(closed, expected, "provider_authorization_or_balance")
        return
    except (AttributeError, OSError, ValueError, KeyError, TypeError):
        _close_solve(closed, expected, "missing_evidence", invalid_preflight=True)
        return

    transport = None
    for slot in slots[started:]:
        used = ledger.totals()["total"]["upper_nano"]
        if used + RESERVATION > CAP:
            _close_solve(
                closed,
                expected,
                "budget",
                first_unstarted=slot.slug,
                upper_cny=amount(used),
            )
            return
        if shutil.disk_usage(root).free < _MIN_FREE:
            raise RuntimeError(
                "private volume fell below the original free-space floor"
            )
        if transport is None:
            client = frozen_client(protocol)
            bank_root, bank, _ = verified_bank(BANK)
            cases = {case.id: case for case in bank.cases}
            transport = OfficialResponses(CREDENTIALS)
            trials.mkdir(mode=0o700, exist_ok=True)
        case = cases[slot.case]
        output = trials / slot.slug
        output.mkdir(mode=0o700)
        _export(bank_root, case, output / "export")
        work = output / "export/source"
        prompt = (root / "frozen" / slot.input_path).read_bytes()
        write_json(
            output / "start.json",
            {
                "slot": asdict(slot),
                "protocol_sha256": expected,
                "head": _git_output(work, "rev-parse", "HEAD").strip().decode(),
                "prompt_sha256": checksum(prompt),
            },
        )
        pause = run_native(
            client,
            rootfs_for(case.toolchain.model_dump()),
            root / "frozen/control",
            work,
            output,
            prompt,
            transport,
            ledger,
            slot.slug,
            "formal",
        )
        _capture_and_report(output, slot, expected, ledger)
        try:
            denied = _check_slot_gateway(root, slot, output, _slot_rows(ledger, slot))
        except (OSError, ValueError):
            _close_solve(
                closed, expected, "missing_evidence", invalid_traces=[slot.slug]
            )
            return
        if denied:
            _close_solve(closed, expected, "provider_authorization_or_balance")
            return
        if pause:
            print(
                json.dumps({"stop": "native_interrupted", "slot": slot.slug}),
                flush=True,
            )
            return
    _close_solve(closed, expected, "scheduled_slots_complete")


def _read_run(
    root: Path,
    slot: Slot,
    expected: str,
    ledger: Ledger,
) -> tuple[Path, dict[str, Any]]:
    output = root / "trials" / slot.slug
    record = json.loads((output / "run.json").read_bytes())
    if record["slot"] != asdict(slot) or record["protocol_sha256"] != expected:
        raise ValueError("trial does not match its frozen slot")
    for name, digest in record["artifacts"].items():
        if name not in _RAW or sha_file(output / name) != digest:
            raise ValueError("trial artifact differs from its capture")
    turn = record["turn"]
    records = _slot_rows(ledger, slot)
    legacy = not any(
        key in turn
        for key in ("reservations", "dispatches", "cancelled_unsent", "unknown")
    )
    if legacy and request_counts(records)["cancelled_unsent"]:
        raise ValueError(
            "legacy turn evidence cannot account for an unsent cancellation"
        )
    if "capture_error" in turn:
        counts = (
            {"requests": len(records)}
            if legacy
            else _recovery_counts(output, records, root / "frozen" / slot.input_path)
        )
        if (
            turn["status"] != "tool_or_environment_error"
            or any(
                key not in turn or turn[key] != count for key, count in counts.items()
            )
            or turn["accounted_nano_cny"] != sum(r["charge"] for r in records)
        ):
            raise ValueError("incomplete capture differs from the budget ledger")
    else:
        start = json.loads((output / "start.json").read_bytes())
        prompt = (root / "frozen" / slot.input_path).read_bytes()
        if (
            start["slot"] != asdict(slot)
            or start["protocol_sha256"] != expected
            or start["prompt_sha256"] != checksum(prompt)
            or turn
            != inspect_turn(output, records, start["prompt_sha256"], legacy=legacy)
        ):
            raise ValueError(
                "Flash turn trace differs from the captured official transcript"
            )
    candidate = record["candidate"]
    if candidate is not None:
        patch = (output / "candidate.diff").read_bytes()
        untracked = [
            p.decode(errors="surrogateescape")
            for p in (output / "untracked.bin").read_bytes().split(b"\0")
            if p
        ]
        changed = [
            p.decode(errors="surrogateescape")
            for p in (output / "changed.bin").read_bytes().split(b"\0")
            if p
        ]
        if (
            candidate["patch_sha256"] != checksum(patch)
            or candidate["untracked"] != untracked
            or candidate["changed"] != changed
            or candidate["empty"] != (not patch and not untracked)
        ):
            raise ValueError("candidate differs from the native worktree capture")
    return output, record


def score(root: Path, expected: str, ledger: Ledger) -> None:
    protocol = read_frozen(root, expected)
    closed = root / "solve-closed.json"
    if (
        not closed.is_file()
        or json.loads(closed.read_bytes())["protocol_sha256"] != expected
    ):
        raise ValueError("finish formal solving before the separate judge stage")
    original, bank, manifest = verified_bank(BANK)
    target = prepare_judge(root, original, bank, manifest)
    for row in protocol["schedule"]:
        slot = Slot(**row)
        output = root / "trials" / slot.slug
        if not (output / "run.json").is_file() or (output / "score.json").exists():
            continue
        output, run = _read_run(root, slot, expected, ledger)
        if run["turn"]["status"] != "solved":
            continue
        candidate = run["candidate"]
        patch = output if candidate["untracked"] else output / "candidate.diff"
        command = [
            sys.executable,
            "-m",
            "eval.oracle",
            "--bank",
            str(target),
            "judge",
            slot.case,
            str(patch),
        ]
        execution = subprocess.run(command, capture_output=True, check=False)
        (output / "judge-cli.stderr").write_bytes(execution.stderr)
        (output / "judge-cli.json").write_bytes(execution.stdout)
        if execution.returncode not in (0, 1):
            raise RuntimeError("the frozen judge did not produce a candidate receipt")
        returned = json.loads(execution.stdout)
        link = {
            "receipt": returned["receipt"],
            "receipt_sha256": returned["receipt_sha256"],
            "run_sha256": sha_file(output / "run.json"),
            "judge_cli_sha256": sha_file(output / "judge-cli.json"),
        }
        trial = _bound_trial(
            target,
            slot,
            returned,
            link,
            protocol["bank_sha256"],
            candidate["patch_sha256"],
        )
        if execution.returncode != int(trial.verdict.status != "passed"):
            raise ValueError("judge CLI status contradicts its record")
        write_json(output / "score.json", link)
        print(
            json.dumps(
                {
                    "slot": slot.slug,
                    "verdict": trial.verdict.status,
                    "empty": candidate["empty"],
                }
            ),
            flush=True,
        )


def audit(root: Path, expected: str, ledger: Ledger) -> dict[str, Any]:
    protocol = read_frozen(root, expected)
    summarize_traces(root, protocol, ledger.records())
    rows = []
    threads = set()
    receipts = set()
    for scheduled in protocol["schedule"]:
        slot = Slot(**scheduled)
        output = root / "trials" / slot.slug
        row = {
            **scheduled,
            "category": protocol["cases"][slot.case]["category"],
            "status": "missing",
        }
        rows.append(row)
        if not (output / "run.json").is_file():
            continue
        output, run = _read_run(root, slot, expected, ledger)
        runtime = run["turn"]
        thread = runtime.get("thread")
        if thread:
            if thread in threads:
                raise ValueError("one native session was used for more than one slot")
            threads.add(thread)
        row["runtime"] = runtime
        if runtime["status"] != "solved":
            row["status"] = runtime["status"]
            continue
        row["status"] = "unscored"
        if not (output / "score.json").is_file():
            continue
        link = json.loads((output / "score.json").read_bytes())
        if (
            link["receipt"] in receipts
            or link["run_sha256"] != sha_file(output / "run.json")
            or link["judge_cli_sha256"] != sha_file(output / "judge-cli.json")
        ):
            raise ValueError("candidate score link differs from its original trace")
        receipts.add(link["receipt"])
        candidate = run["candidate"]
        trial = _bound_trial(
            root / "judge-bank",
            slot,
            json.loads((output / "judge-cli.json").read_bytes()),
            link,
            protocol["bank_sha256"],
            candidate["patch_sha256"],
        )
        row["judge"] = asdict(trial.verdict)
        row["status"] = _evidence_status(row["judge"], candidate["empty"])
    totals = ledger.totals()
    if totals["total"]["upper_nano"] > CAP:
        raise ValueError("ledger exceeds the authorized cap")
    return {
        "protocol_sha256": expected,
        "trials": rows,
        "decision": decision(rows),
        "billing": totals,
    }
