"""Replay the exact allowlisted implementation changes through the frozen judge."""

from __future__ import annotations

import argparse
import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from stat import S_ISDIR, S_ISLNK, S_ISREG
from tempfile import TemporaryDirectory
from typing import Any

from eval.flash24.bank import (
    ReceiptPin,
    audit_receipt,
    copy_judge_bank,
    failed_leaves,
    judge,
    profile_sha,
)
from eval.flash24.protocol import canonical, write_new, write_record
from eval.flash_supplement.ledger import SLOTS
from eval.flash_supplement.protocol import Run
from eval.flash_supplement.runner import _summary
from eval.oracle.__main__ import _single_job
from eval.oracle.bank import Case, regular_file, relative_path
from eval.oracle.receipt import RunPlan
from eval.oracle.workspace import (
    PatchRejected,
    _patch_paths,
    apply_candidate,
    make_solver_commit,
    read_patch,
    unpack_snapshot,
)
from eval.p24_followup.origin import (
    LEDGER_SHA,
    PROTOCOL_SHA,
    SCORE_SHA,
    create_output,
    open_output,
    sealed_run,
)
from eval.pilot.experiment import _evidence_status, _git_output
from eval.pilot.protocol import Slot, checksum
from eval.pilot.runtime import sha_file

FORMAT = "strata-p24-implementation-diagnosis-1"
_HEADER = re.compile(rb"a/([^ ]+) b/([^ ]+)")


@dataclass(frozen=True)
class Projection:
    patch: bytes
    implementation: tuple[str, ...]
    omitted_tests: tuple[str, ...]


def project_patch(
    payload: bytes, allowed: tuple[str, ...], package: str, hidden: set[str]
) -> Projection:
    if not payload:
        return Projection(b"", (), ())
    preamble, *blocks = re.split(rb"(?m)^diff --git ", payload)
    if preamble or not blocks:
        raise PatchRejected("expected a Git text diff")
    parents = {Path(path).parent for path in allowed}
    selected = []
    implementation = []
    omitted = []
    for block in blocks:
        match = _HEADER.fullmatch(block.partition(b"\n")[0])
        if match is None or match[1] != match[2]:
            raise PatchRejected("unexpected patch path header")
        try:
            name = match[1].decode()
            path = relative_path(name)
        except (UnicodeError, ValueError):
            raise PatchRejected("unsafe patch path") from None
        if name in allowed:
            selected.append(b"diff --git " + block)
            implementation.append(name)
        elif (
            path.name.endswith("_test.go")
            and path.parent in parents
            and package.endswith("/" + path.parent.as_posix())
            and name not in hidden
        ):
            omitted.append(name)
        else:
            raise PatchRejected(
                "patch contains a path outside implementation and adjacent public tests"
            )
    # Validate all headers, including discarded blocks. This never applies test edits.
    _patch_paths(payload, (*implementation, *omitted))
    return Projection(b"".join(selected), tuple(implementation), tuple(omitted))


def _inventory(root: Path, selected: tuple[str, ...]) -> str:
    records = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        name = relative.as_posix()
        if relative.parts[0] == ".git" or name in selected:
            continue
        mode = path.lstat().st_mode
        if S_ISREG(mode):
            value = sha_file(path)
        elif S_ISLNK(mode):
            value = os.readlink(path)
        elif S_ISDIR(mode):
            value = None
        else:
            raise PatchRejected("unexpected file type in snapshot")
        records.append((name, mode, value))
    return checksum(canonical(records))


def verify_projection(
    source: Path, head: str, projection: Projection
) -> dict[str, Any]:
    make_solver_commit(source)
    if _git_output(source, "rev-parse", "HEAD").strip().decode() != head:
        raise ValueError("the reconstructed snapshot differs from the captured start")
    for name in (*projection.implementation, *projection.omitted_tests):
        try:
            regular_file(source, name)
        except (ValueError, OSError):
            raise PatchRejected(
                "a changed file is missing or aliased at the start"
            ) from None

    before = _inventory(source, projection.implementation)
    apply_candidate(source, projection.patch, projection.implementation)
    if _inventory(source, projection.implementation) != before:
        raise PatchRejected(
            "the projection altered files outside the selected implementations"
        )
    regenerated = _git_output(
        source, "diff", "--binary", "--no-ext-diff", "--no-textconv", "HEAD"
    )
    if regenerated != projection.patch:
        raise PatchRejected(
            "the reconstructed Git diff differs from the captured bytes"
        )
    return {
        "start_head": head,
        "unchanged_inventory_sha256": before,
        "implementation_sha256": {
            name: sha_file(regular_file(source, name))
            for name in projection.implementation
        },
    }


def _candidate(run: Run, slot: Slot) -> tuple[str, dict[str, Any], bytes]:
    trial = run.root / "trials" / slot.slug
    capture = json.loads(regular_file(trial, "run.json").read_bytes())
    start = json.loads(regular_file(trial, "start.json").read_bytes())
    candidate = capture["candidate"]
    patch = read_patch(regular_file(trial, "candidate.diff"))
    if (
        candidate["patch_sha256"] != checksum(patch)
        or start["head"] != run.original.protocol.start_heads[slot.case]
        or start["slot"] != asdict(slot)
    ):
        raise ValueError("the archived candidate or starting point differs")
    return start["head"], candidate, patch


def _projection(case: Case, candidate: dict[str, Any], patch: bytes) -> Projection:
    if candidate["untracked"]:
        raise PatchRejected("untracked candidate files cannot be replayed")
    projection = project_patch(
        patch,
        case.allowed,
        case.public.package,
        {item.destination for item in case.hidden_files},
    )
    if set(candidate["changed"]) != set(projection.implementation) | set(
        projection.omitted_tests
    ):
        raise PatchRejected("candidate change inventory differs from its patch")
    return projection


def _verify_bytes(
    bank: Path,
    case: Case,
    head: str,
    projection: Projection,
    *,
    directory: Path | None = None,
) -> dict[str, Any]:
    with TemporaryDirectory(prefix="verify-source-", dir=directory) as scratch:
        work = Path(scratch) / "source"
        unpack_snapshot(case.snapshot.verified(bank), work)
        return verify_projection(work, head, projection)


def _prepare(root: Path, run: Run, official: dict[str, Any]) -> dict[str, Any]:
    view = run.judge_view()
    cases = {case.id: case for case in view.bank.cases}
    source = Path(view.protocol.bank_path)
    patches = root / "patches"
    patches.mkdir(mode=0o700)
    rows = []
    for slot, formal in zip(SLOTS, official["trials"], strict=True):
        case = cases[slot.case]
        row = asdict(slot) | {
            "category": case.category,
            "formal_status": formal["status"],
            "snapshot_sha256": case.snapshot.sha256,
        }
        try:
            head, candidate, patch = _candidate(run, slot)
            row["original_patch_sha256"] = checksum(patch)
            projection = _projection(case, candidate, patch)
            row.update(_verify_bytes(source, case, head, projection, directory=root))
        except PatchRejected as error:
            row["unavailable"] = str(error)
        else:
            row["selected_patch_sha256"] = checksum(projection.patch)
            row["omitted_public_tests"] = len(projection.omitted_tests)
            write_new(patches / f"{slot.order:02}.diff", projection.patch)
        rows.append(row)
    plan = {
        "format": FORMAT,
        "protocol_sha256": PROTOCOL_SHA,
        "formal_score_sha256": SCORE_SHA,
        "diagnostic_source_sha256": sha_file(Path(__file__)),
        "formal_ledger_sha256": LEDGER_SHA,
        "judge_profile_sha256": profile_sha(view.protocol.profile),
        "slots": rows,
    }
    write_record(root / "plan.json", plan)
    return plan


def _classify(
    root: Path, run: Run, row: dict[str, Any], result: dict[str, Any]
) -> dict[str, Any]:
    view = run.judge_view()
    profile = view.protocol.profile
    case = row["case"]
    pin = ReceiptPin(id=result["receipt"], sha256=result["receipt_sha256"])
    bank = root / "judge-bank"
    receipt = audit_receipt(
        bank, view.bank, profile.material_sha256, pin, RunPlan(kind="judge", case=case)
    )
    (trial,) = receipt.trials
    verdict = asdict(trial.verdict)
    if (
        result
        != {
            "case": case,
            "receipt": pin.id,
            "receipt_sha256": pin.sha256,
            "profile_sha256": profile_sha(profile),
            **verdict,
        }
        or trial.patch is None
        or trial.patch.sha256 != row["selected_patch_sha256"]
    ):
        raise ValueError(
            "diagnostic receipt does not match its frozen bank or selected patch"
        )
    status = _evidence_status(verdict, not row["implementation_sha256"])
    if status == "contract_failure":
        leaves = failed_leaves(bank / "results" / pin.id / trial.key.directory, trial)
        if (
            not leaves
            or not leaves <= set(profile.target_leaves[case])
            or verdict["hidden"]["failed_leaves"] != len(leaves)
        ):
            status = "incomplete_evidence"
    return {"status": status, "judge": verdict, "solved": True}


def _summary_from_receipts(
    root: Path,
    run: Run,
    official: dict[str, Any],
    plan: dict[str, Any],
    *,
    verify_bytes: bool = False,
) -> dict[str, Any]:
    view = run.judge_view()
    cases = {case.id: case for case in view.bank.cases}
    if (
        plan["format"] != FORMAT
        or plan["protocol_sha256"] != PROTOCOL_SHA
        or plan["formal_score_sha256"] != SCORE_SHA
        or plan["formal_ledger_sha256"] != LEDGER_SHA
        or plan["judge_profile_sha256"] != profile_sha(view.protocol.profile)
        or plan["diagnostic_source_sha256"] != sha_file(Path(__file__))
    ):
        raise ValueError("diagnostic plan bindings differ")
    rows = []
    receipts: set[str] = set()
    control_matches: list[int] = []
    for slot, row, formal in zip(SLOTS, plan["slots"], official["trials"], strict=True):
        case = cases[slot.case]
        if (
            any(row[key] != value for key, value in asdict(slot).items())
            or row["category"] != case.category
            or row["snapshot_sha256"] != case.snapshot.sha256
            or row["formal_status"] != formal["status"]
        ):
            raise ValueError("diagnostic applies to a different formal slot")
        public = asdict(slot) | {
            "category": case.category,
            "formal_status": formal["status"],
        }
        if "unavailable" in row:
            rows.append(
                public
                | {
                    "status": "not_diagnosable",
                    "solved": False,
                    "reason": row["unavailable"],
                }
            )
            continue
        head, candidate, patch = _candidate(run, slot)
        selected = _projection(case, candidate, patch)
        stored = regular_file(root, f"patches/{slot.order:02}.diff")
        if (
            stored.read_bytes() != selected.patch
            or row["original_patch_sha256"] != checksum(patch)
            or sha_file(stored) != row["selected_patch_sha256"]
            or row["omitted_public_tests"] != len(selected.omitted_tests)
        ):
            raise ValueError(
                "diagnostic patch differs from the full per-file selection"
            )
        if verify_bytes:
            rebuilt = _verify_bytes(Path(view.protocol.bank_path), case, head, selected)
            if any(row[key] != value for key, value in rebuilt.items()):
                raise ValueError(
                    "the byte-level projection proof differs from the original source"
                )
        result = json.loads(
            regular_file(root, f"receipts/{slot.order:02}.json").read_bytes()
        )
        if result["receipt"] in receipts:
            raise ValueError("diagnostic judge receipt was reused")
        receipts.add(result["receipt"])
        replay = _classify(root, run, row, result)
        if not selected.omitted_tests and replay["judge"] == formal["judge"]:
            control_matches.append(slot.order)
        rows.append(
            public | replay | {"omitted_public_tests": len(selected.omitted_tests)}
        )
    return {
        "format": FORMAT,
        "plan_sha256": sha_file(root / "plan.json"),
        "official_score_sha256": SCORE_SHA,
        "slots": rows,
        "unchanged_controls": control_matches,
        "summary": _summary(rows),
    }


def run_diagnostic(directory: Path) -> str:
    run, official = sealed_run()
    root = create_output(directory)
    view = run.judge_view()
    with _single_job(root):
        plan = _prepare(root, run, official)
        plan_sha = sha_file(root / "plan.json")
        print(
            json.dumps({"plan_sha256": plan_sha, "slots": len(plan["slots"])}),
            flush=True,
        )
        bank = copy_judge_bank(
            Path(view.protocol.bank_path), root, view.protocol.profile, view.bank
        )
        receipts = root / "receipts"
        receipts.mkdir(mode=0o700)
        for row in plan["slots"]:
            order = row["order"]
            if "unavailable" in row:
                print(
                    json.dumps({"order": order, "status": "not_diagnosable"}),
                    flush=True,
                )
                continue
            patch = regular_file(root, f"patches/{order:02}.diff")
            if sha_file(patch) != row["selected_patch_sha256"]:
                raise ValueError("diagnostic patch changed after planning")
            write_record(
                receipts / f"{order:02}-started.json",
                {"selected_patch_sha256": sha_file(patch)},
            )
            result, returncode = judge(
                bank, plan["judge_profile_sha256"], row["case"], patch
            )
            if returncode != int(result["status"] != "passed"):
                raise ValueError("the frozen judge returned a contradictory status")
            replay = _classify(root, run, row, result)
            write_record(receipts / f"{order:02}.json", result)
            print(json.dumps({"order": order, "status": replay["status"]}), flush=True)
        recap = _summary_from_receipts(root, run, official, plan)
        sealed_run()
        write_record(root / "result.json", recap)
    return sha_file(root / "result.json")


def verify_diagnostic(directory: Path, plan_sha: str) -> str:
    root = open_output(directory)
    plan = regular_file(root, "plan.json").read_bytes()
    if checksum(plan) != plan_sha:
        raise ValueError("the diagnostic plan digest differs")
    run, official = sealed_run()
    recap = _summary_from_receipts(
        root, run, official, json.loads(plan), verify_bytes=True
    )
    result = regular_file(root, "result.json").read_bytes()
    if canonical(recap) + b"\n" != result:
        raise ValueError("the diagnostic receipts differ from the sealed result")
    return checksum(result)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("replay").add_argument("directory", type=Path)
    verify = commands.add_parser("verify")
    verify.add_argument("directory", type=Path)
    verify.add_argument("plan_sha")
    args = parser.parse_args()
    os.umask(0o077)
    if os.environ.get("HF_HUB_OFFLINE") != "1":
        raise SystemExit("set HF_HUB_OFFLINE=1 for the offline diagnostic")
    try:
        digest = (
            run_diagnostic(args.directory)
            if args.command == "replay"
            else verify_diagnostic(args.directory, args.plan_sha)
        )
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        raise SystemExit(f"diagnostic stopped ({type(error).__name__})") from None
    print(json.dumps({"result_sha256": digest}))


if __name__ == "__main__":
    main()
