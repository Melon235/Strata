"""Offline scoring, independent causal review, and read-only recomputation."""

from __future__ import annotations

import json
import shutil
from collections.abc import Mapping
from pathlib import Path
from secrets import token_hex
from typing import Any

from eval.flash24.protocol import canonical, write_new, write_record
from eval.flash25.attribution import (
    Attribution,
    Observation,
    Outcome,
    ReviewResult,
    classify,
    summarize,
)
from eval.flash25.bank import (
    Material,
    ReceiptPin,
    VerifiedBank,
    observed,
    verified_receipt,
)
from eval.flash25.calibration import score_patch
from eval.flash25.design import Slot
from eval.flash25.execute import verify_capture
from eval.flash25.journal import Batch, closure, digest, present, state
from eval.oracle.bank import Artifact, open_bank, regular_file
from eval.oracle.receipt import RunPlan
from eval.p24_followup.origin import create_output
from eval.pilot.protocol import checksum


def _bind(batch: Batch, bank: VerifiedBank) -> dict[str, Any]:
    seal = closure(batch, state(batch))
    if (
        batch.protocol.phase != "formal" or seal is None
        or batch.protocol.materials_sha256 != bank.digest
        or batch.protocol.design_sha256 != bank.profile.design
        or batch.protocol.selected != tuple(binding.selected for binding in bank.profile.cases)
    ):
        raise ValueError("formal scoring needs the original closed batch and verified judge bank")
    for source in batch.protocol.cases:
        material = bank.cases[source.case]
        if (
            source.snapshot.sha256 != material.case.snapshot.sha256
            or source.native.sha256 != material.inputs.hashes()["native"]
            or source.oracle.sha256 != material.inputs.hashes()["oracle"]
            or source.scope.sha256 != material.inputs.hashes()["scope"]
            or source.toolchain != material.case.toolchain
        ):
            raise ValueError("the closed batch differs from its verified materials")
    return seal


def _judge_copy(batch: Batch, material: Material, *, writable: bool) -> tuple[Path, str]:
    folder = batch.root / "judge" / material.root.name
    _, original, manifest = open_bank(material.root)
    expected = checksum(manifest)
    if not present(folder):
        if not writable:
            raise ValueError("scoring results lost their private judge copy")
        folder.mkdir(mode=0o700, parents=True)
        write_new(folder / "bank.json", manifest)
        assets = {item for case in original.cases for item in case.assets()}
        for asset in sorted(assets, key=lambda record: record.path):
            target = folder / asset.path
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copyfile(asset.verified(material.root), target)
            asset.verified(folder)
    if checksum(regular_file(folder, "bank.json").read_bytes()) != expected:
        raise ValueError("offline judge copy differs from the sealed bank manifest")
    return folder, expected


def _candidate(
    batch: Batch, bank: VerifiedBank, slot: Slot, capture_pins: Mapping[str, str], *, write: bool,
) -> Observation:
    if slot.key not in capture_pins:
        return Observation("missing")
    output = batch.output(slot)
    raw = regular_file(output, "run.json").read_bytes()
    if checksum(raw) != capture_pins[slot.key]:
        raise ValueError("formal capture changed after solver closure")
    record = json.loads(raw)
    verify_capture(batch, slot, record)
    turn, candidate = record["turn"], record["candidate"]
    material = bank.cases[slot.case]
    pin_name = output / "judged.json"
    invalid = None
    if turn is None or turn["status"] != "solved":
        invalid = Observation("missing")
    elif turn["clarification_signal"]:
        invalid = Observation("clarification")
    elif candidate["empty"]:
        invalid = Observation("empty")
    elif candidate["untracked"] or not set(candidate["changed"]) <= set(material.case.allowed):
        invalid = Observation("patch_rejected")
    if invalid is not None:
        if present(pin_name):
            raise ValueError("an inadmissible candidate has a functional scoring receipt")
        return invalid
    patch = regular_file(output, "candidate.diff")
    judge_root, manifest = _judge_copy(batch, material, writable=write)
    if not present(pin_name):
        if not write:
            raise ValueError("closed score is missing a functional receipt")
        pin = score_patch(judge_root, manifest, slot.case, patch)
        write_record(pin_name, {
            "capture_sha256": capture_pins[slot.key],
            "patch_sha256": candidate["patch_sha256"],
            "receipt": pin.model_dump(),
        })
    attached = json.loads(regular_file(output, pin_name.name).read_bytes())
    pin = ReceiptPin.model_validate(attached["receipt"])
    receipt = verified_receipt(judge_root, manifest, pin, RunPlan(kind="judge", case=slot.case))
    trial, = receipt.trials
    if (
        attached["capture_sha256"] != capture_pins[slot.key]
        or attached["patch_sha256"] != candidate["patch_sha256"]
        or trial.patch is None
        or trial.patch.sha256 != candidate["patch_sha256"]
    ):
        raise ValueError("functional receipt was detached from the original submission")
    return observed(judge_root, pin, trial)


def _all_observations(
    batch: Batch, bank: VerifiedBank, *, write: bool
) -> tuple[dict[str, Any], dict[Slot, Observation]]:
    seal = _bind(batch, bank)
    captures = seal["captures"]
    observations = {
        slot: _candidate(batch, bank, slot, captures, write=write) for slot in batch.protocol.schedule
    }
    return seal, observations


def _initial(
    bank: VerifiedBank, observed_rows: dict[Slot, Observation],
) -> tuple[dict[Slot, Attribution], tuple[Slot, ...]]:
    decisions = {}
    uncertain = []
    for slot, result in observed_rows.items():
        material = bank.cases[slot.case]
        attribution = classify(result, material.binding.roles, material.baseline_failed)
        decisions[slot] = attribution
        if attribution.outcome == Outcome.NEEDS_REVIEW:
            uncertain.append(slot)
    return decisions, tuple(uncertain)


def _observation_digest(rows: dict[Slot, Observation]) -> str:
    payload = [
        {"slot": slot.key, "candidate_disposition": item.disposition,
         "verdict": None if item.verdict is None else item.verdict.status,
         "failures": sorted(item.failed_leaves)}
        for slot, item in rows.items()
    ]
    return digest(payload)


def prepare_review(batch: Batch, bank: VerifiedBank, output: Path) -> str:
    if batch.ledger.read_only:
        raise ValueError("prepare requires the offline scoring writer")
    seal = _bind(batch, bank)
    job = batch.root / "score-intent.json"
    expected_job = {"closure_sha256": digest(seal), "bank_sha256": bank.digest}
    if not present(job):
        write_record(job, expected_job)
    elif json.loads(regular_file(batch.root, job.name).read_bytes()) != expected_job:
        raise ValueError("scoring intent differs from the sealed batch")
    if present(batch.root / "review-index.json"):
        raise ValueError("the causal review inventory has already been issued")
    _, rows = _all_observations(batch, bank, write=True)
    _, pending = _initial(bank, rows)
    directory = create_output(output)
    if directory.is_relative_to(batch.root.parent) or any(
        directory.is_relative_to(m.root) for m in bank.cases.values()
    ):
        raise ValueError("causal review package must be separate from private run and answer files")
    aliases = {}
    review_cases: list[dict[str, Any]] = []
    anonymous_slots: dict[str, Slot] = {}
    for slot in pending:
        name = "R" + token_hex(12)
        if name in aliases:
            raise ValueError("causal review alias collided")
        aliases[name] = slot.key
        anonymous_slots[name] = slot
    for name, slot in sorted(anonymous_slots.items()):
        material = bank.cases[slot.case]
        root = directory / name
        root.mkdir(mode=0o700)
        patch = regular_file(batch.output(slot), "candidate.diff")
        attachments = [("implementation.diff", patch),
                       ("start.tar.gz", material.case.snapshot.verified(material.root))]
        for idx, rule in enumerate(material.binding.roles.ambiguities, 1):
            if rule.leaf in rows[slot].failed_leaves:
                attachments.append((f"criterion-{idx}.txt", rule.criterion.verified(material.root)))
        for filename, source in attachments:
            shutil.copyfile(source, root / filename)
        review_cases.append({
            "id": name,
            "artifacts": [Artifact.capture(root, filename).model_dump() for filename, _ in attachments],
        })
    manifest = {"format": "strata-p25-causal-review-1", "entries": sorted(review_cases, key=lambda row: row["id"])}
    payload = canonical(manifest) + b"\n"
    write_new(directory / "manifest.json", payload)
    write_record(batch.root / "review-index.json", {
        "observations_sha256": _observation_digest(rows), "manifest_sha256": checksum(payload),
        "assignment": aliases, "pending_count": len(pending),
    })
    return checksum(payload)


def _locked_review(
    batch: Batch, rows: dict[Slot, Observation], pending: tuple[Slot, ...],
    package: Path, answer: Path | None, answer_sha: str | None,
) -> dict[str, ReviewResult]:
    index = json.loads(regular_file(batch.root, "review-index.json").read_bytes())
    raw = regular_file(package, "manifest.json").read_bytes()
    aliases = index["assignment"]
    if (
        index["observations_sha256"] != _observation_digest(rows)
        or index["manifest_sha256"] != checksum(raw)
        or index["pending_count"] != len(pending)
        or len(aliases) != len(pending)
        or set(aliases.values()) != {slot.key for slot in pending}
    ):
        raise ValueError("causal review no longer covers the exact pending evidence")
    manifest = json.loads(raw)
    if {entry["id"] for entry in manifest["entries"]} != set(aliases):
        raise ValueError("anonymous review package no longer matches its sealed assignment")
    for entry in manifest["entries"]:
        for record in entry["artifacts"]:
            Artifact.model_validate(record).verified(package / entry["id"])
    if not pending:
        if answer is not None or answer_sha is not None:
            raise ValueError("the verified zero-item handoff requires no external review records")
        return {}
    if answer is None or answer_sha is None or answer.is_symlink():
        raise ValueError("causal review needs its separately provided original digest")
    response = answer.read_bytes()
    if checksum(response) != answer_sha:
        raise ValueError("the locked independent decision differs from its digest")
    recorded = json.loads(response)
    if recorded["manifest_sha256"] != checksum(raw):
        raise ValueError("decisions apply to another anonymous package")
    decisions = recorded["entries"]
    if len(decisions) != len(aliases) or {entry["id"] for entry in decisions} != set(aliases):
        raise ValueError("independent review must decide every anonymous case exactly once")
    out = {}
    for decision in decisions:
        if decision["decision"] not in {"active_error", "unresolved"} or not decision["evidence"].strip():
            raise ValueError("an independent decision needs its specific causal evidence")
        out[aliases[decision["id"]]] = decision["decision"]
    return out


def finalize(
    batch: Batch, bank: VerifiedBank, package: Path, *,
    answer: Path | None = None, answer_sha: str | None = None, write: bool = False,
) -> dict[str, object]:
    seal, rows = _all_observations(batch, bank, write=False)
    classified, pending = _initial(bank, rows)
    choices = _locked_review(batch, rows, pending, package, answer, answer_sha)
    for slot in pending:
        material = bank.cases[slot.case]
        classified[slot] = classify(
            rows[slot], material.binding.roles, material.baseline_failed, decision=choices[slot.key],
        )
    totals = summarize(batch.protocol.selected, classified)
    result: dict[str, object] = {
        "closure_sha256": digest(seal), "bank_sha256": bank.digest,
        "review_sha256": answer_sha, "pending_review_count": len(pending),
        "positions": [{
            "slot": slot.model_dump(),
            "outcome": decision.outcome.value,
            "new_regression_leaves": list(decision.new_regression_leaves),
        } for slot, decision in classified.items()],
        "totals": totals,
    }
    final = batch.root / "scored.json"
    if present(final):
        if json.loads(regular_file(batch.root, final.name).read_bytes()) != result:
            raise ValueError("sealed scores differ from the recomputed candidate and review evidence")
    elif write:
        if batch.ledger.read_only:
            raise ValueError("the read-only auditor cannot seal a score")
        write_record(final, result)
    else:
        raise ValueError("a read-only audit requires the original sealed score")
    return result
