"""Bind the four-stratum profile and controls to ordinary P2.1 receipts."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import Field

from eval.flash24.bank import failed_leaves
from eval.flash25.attribution import Observation, Outcome, Roles, calibrated, classify
from eval.flash25.design import (
    LAYERS,
    AnonymousCase,
    Layer,
    SelectedCase,
    canonical_shards,
    case_inventory,
)
from eval.flash25.inputs import InputPair, Mode, Parent
from eval.oracle.bank import (
    Artifact,
    Case,
    CaseID,
    Digest,
    _Record,
    open_bank,
    private_root,
    regular_file,
)
from eval.oracle.receipt import Receipt, RunPlan, Trial, audit_receipt, judge_version
from eval.pilot.protocol import JUDGE_SHA, checksum


class ReceiptPin(_Record):
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    sha256: Digest


class Control(_Record):
    patch: Artifact
    receipt: ReceiptPin


class Controls(_Record):
    comment: Control
    unrelated: Control


class Binding(_Record):
    case: CaseID
    selected: SelectedCase
    modes: tuple[Mode, ...] = Field(min_length=1)
    roles: Roles
    parents: tuple[Parent, ...] = Field(min_length=1)
    controls: Controls


class Shard(_Record):
    manifest: Digest
    cold: ReceiptPin
    warm: ReceiptPin


class RankedOrigin(_Record):
    layer: Layer
    window: str
    source_key_sha256: Digest


class FrozenPool(_Record):
    assigned_sources: dict[AnonymousCase, Digest]
    rank_order: tuple[RankedOrigin, ...]
    separate_public_aliases_sorted_at_distribution: Literal[True]


class Disposition(_Record):
    anonymous: AnonymousCase
    eligible: bool
    selected: bool
    reason: str = Field(min_length=1)


class Selection(_Record):
    blind_sha256: Digest
    blind_review_sha256: Digest
    pool_sha256: Digest
    dispositions: tuple[Disposition, ...]
    supplement_sha256: Digest | None = None
    supplement_review_sha256: Digest | None = None


AMENDMENT_SHA = "8f294e9b0b0d6bb4f2be5a4f1055c157fad2e6b37bcd2064b0ffd449fbc62296"
AMENDMENT_REVIEW_SHA = "411963c9e37b56b4776f0f3c8b21b521930fc48260ba89fe6153feb771ef058f"
SUPPLEMENT_WINDOW = "amendment-a-2024"


class SupplementalBlind(_Record):
    manifest: Digest
    review: Artifact
    amendment: Artifact
    method_review: Artifact


class Profile(_Record):
    format: Literal["strata-p25-bank-1", "strata-p25-bank-2"] = "strata-p25-bank-1"
    design: Digest
    blind: Digest
    blind_review: Artifact
    pool: Artifact
    selection: Artifact
    cases: tuple[Binding, ...]
    shards: tuple[Shard, ...]
    supplement: SupplementalBlind | None = None


@dataclass(frozen=True)
class Material:
    root: Path
    case: Case
    binding: Binding
    inputs: InputPair
    baseline_failed: frozenset[str]


@dataclass(frozen=True)
class VerifiedBank:
    profile: Profile
    digest: str
    cases: dict[str, Material]


def verified_receipt(
    root: Path, manifest: str, pin: ReceiptPin, plan: RunPlan
) -> Receipt:
    receipt = audit_receipt(root, pin.id, pin.sha256)
    if receipt.judge_version != JUDGE_SHA or receipt.manifest.sha256 != manifest or receipt.plan != plan:
        raise ValueError("receipt does not bind the exact shard and frozen plan")
    return receipt


def observed(root: Path, pin: ReceiptPin, trial: Trial) -> Observation:
    directory = root / "results" / pin.id / trial.key.directory
    # audit_receipt has already recomputed the verdict from these immutable events.
    if trial.verdict.hidden is None or trial.verdict.hidden.reason != "test_failure":
        return Observation("complete", trial.verdict)
    return Observation("complete", trial.verdict, frozenset(failed_leaves(directory, trial)))


def _check_calibration(
    root: Path,
    shard: Shard,
    cold: Receipt,
    warm: Receipt,
    case: Case,
    binding: Binding,
) -> frozenset[str]:
    binding.roles.validate_inventory(case.hidden)
    frozen = frozenset(case.evidence_files)
    if any(rule.criterion not in frozen for rule in binding.roles.ambiguities):
        raise ValueError("a causal criterion is outside the evidence bound to its case")
    buckets = {
        temperature: [
            (trial.key.variant, observed(root, pin, trial))
            for trial in receipt.trials if trial.key.case == case.id
        ]
        for temperature, receipt, pin in (("cold", cold, shard.cold), ("warm", warm, shard.warm))
    }
    for temp, entries in buckets.items():
        if [variant for variant, _ in entries].count("reference") != 2:
            raise ValueError("both temperatures need consecutive full reference repeats")
        for variant, record in entries:
            if variant == "reference" and classify(record, binding.roles, frozenset()).outcome != Outcome.PASSED:
                raise ValueError(f"{temp} reference did not pass")
    base, = [record for variant, record in buckets["cold"] if variant == "baseline"]
    wrong, = [record for variant, record in buckets["cold"] if variant == "wrong"]
    repeat_base, = [record for variant, record in buckets["warm"] if variant == "baseline"]
    repeat_wrong, = [record for variant, record in buckets["warm"] if variant == "wrong"]
    cold_reference = next(record for variant, record in buckets["cold"] if variant == "reference")
    warm_reference = next(record for variant, record in buckets["warm"] if variant == "reference")
    initial = calibrated(base, wrong, cold_reference, warm_reference, binding.roles)
    if (
        calibrated(repeat_base, repeat_wrong, cold_reference, warm_reference, binding.roles) != initial
        or repeat_wrong.failed_leaves != wrong.failed_leaves
    ):
        raise ValueError("the behavior signatures differ between cold and warm rounds")
    if case.category == "C":
        for entries in buckets.values():
            upstream, = [record for variant, record in entries if variant == "upstream"]
            if (
                classify(upstream, binding.roles, frozenset()).outcome
                not in {Outcome.INCOMPLETE_TASK, Outcome.ACTIVE_ERROR, Outcome.NEEDS_REVIEW}
                or not upstream.failed_leaves.intersection(binding.roles.boundary)
            ):
                raise ValueError("the unchanged upstream control missed its private boundary")
    return initial


def _check_controls(
    path: Path, shard: Shard, binding: Binding, first_failed: frozenset[str]
) -> None:
    controls = (binding.controls.comment, binding.controls.unrelated)
    if len({control.patch.sha256 for control in controls}) != 2:
        raise ValueError("the nonfunctional controls must use distinct patches")
    for control in controls:
        payload = control.patch.verified(path)
        if not payload.stat().st_size:
            raise ValueError("a nonfunctional control must be a nonempty patch")
        receipt = verified_receipt(path, shard.manifest, control.receipt, RunPlan(kind="judge", case=binding.case))
        trial, = receipt.trials
        if trial.patch is None or trial.patch.sha256 != control.patch.sha256:
            raise ValueError("control receipt does not bind its original patch")
        record = observed(path, control.receipt, trial)
        if (
            classify(record, binding.roles, first_failed).outcome != Outcome.INCOMPLETE_TASK
            or record.failed_leaves != first_failed
        ):
            raise ValueError("a nonfunctional change must still fail the starting W")


def _blind_cases(path: Path, digest: str) -> dict[str, dict[str, str]]:
    root = private_root(path)
    raw = regular_file(root, "manifest.json").read_bytes()
    if checksum(raw) != digest:
        raise ValueError("blind handoff digest differs")
    index = json.loads(raw)
    if index["format"] != "strata-p25-blind-1":
        raise ValueError("unrecognized blind handoff")
    out = {}
    attachments = {
        "task.md": "request_sha256", "allowed.json": "allowed_sha256", "start.tar.gz": "start_sha256",
    }
    for item in index["cases"]:
        alias = item["id"]
        if (
            alias in out or re.fullmatch(r"Q[0-9a-f]{8}", alias) is None
            or set(item) != {"id", *attachments.values()}
        ):
            raise ValueError("invalid anonymous inventory")
        for name, key in attachments.items():
            Artifact(path=f"{alias}/{name}", sha256=item[key]).verified(root)
        out[alias] = item
    return out


def _blind_batches(
    bank_root: Path,
    profile: Profile,
    original_root: Path,
    supplement_root: Path | None,
    *,
    require_supplement: bool,
) -> tuple[dict[str, tuple[Path, dict[str, str]]], frozenset[str]]:
    original = {alias: (original_root, item) for alias, item in _blind_cases(original_root, profile.blind).items()}
    if original_root.is_relative_to(bank_root) or bank_root.is_relative_to(original_root):
        raise ValueError("blind files and answer evidence must remain physically separate")
    linked = profile.supplement
    if linked is None:
        if require_supplement or supplement_root is not None or profile.format != "strata-p25-bank-1":
            raise ValueError("amended selection requires both independently locked blind batches")
        return original, frozenset()
    if supplement_root is None or profile.format != "strata-p25-bank-2":
        raise ValueError("supplemental blind inventory is required for the amended bank")
    location = private_root(supplement_root)
    if any(location.is_relative_to(parent) or parent.is_relative_to(location) for parent in (bank_root, original_root)):
        raise ValueError("the supplemental blind batch must have its own disjoint root")
    supplement = {alias: (location, item) for alias, item in _blind_cases(location, linked.manifest).items()}
    if not 1 <= len(supplement) <= 4 or original.keys() & supplement.keys():
        raise ValueError("supplemental aliases must be unique and limited to the single amended call")
    return original | supplement, frozenset(supplement)


def _verify_blind(
    root: Path, blind: Path, item: dict[str, str], case: Case,
    binding: Binding, inputs: InputPair,
) -> None:
    alias = binding.selected.anonymous
    if (
        case.snapshot.sha256 != item["start_sha256"]
        or tuple(mode.path for mode in binding.modes) != case.allowed
        or not {parent.article for parent in binding.parents} <= set(case.evidence_files)
        or any((parent.source == "synthetic") != (case.category == "C") for parent in binding.parents)
    ):
        raise ValueError("judge scope, source, or snapshot differs from the blind record")
    mode_rows = json.loads(regular_file(blind, f"{alias}/allowed.json").read_bytes())
    if mode_rows != [mode.model_dump() for mode in binding.modes]:
        raise ValueError("modes from the blind archive differ from the judge binding")
    if checksum(inputs.native.prompt) != item["request_sha256"]:
        raise ValueError("generated native bytes differ from the task read in blind review")
    case.provenance.verified(root)


def _verify_selection(
    root: Path, profile: Profile, blind_ids: set[str], supplement_ids: frozenset[str],
) -> None:
    reviews = profile.blind_review.verified(root).read_bytes()
    pool = FrozenPool.model_validate_json(profile.pool.verified(root).read_bytes())
    source = Selection.model_validate_json(profile.selection.verified(root).read_bytes())
    if (
        source.blind_sha256 != profile.blind
        or source.blind_review_sha256 != checksum(reviews)
        or source.pool_sha256 != profile.pool.sha256
    ):
        raise ValueError("selection does not bind the independent blind record")
    supplement = profile.supplement
    if supplement is not None:
        review = supplement.review.verified(root)
        amendment = supplement.amendment.verified(root)
        method_review = supplement.method_review.verified(root)
        if (
            source.supplement_sha256 != supplement.manifest
            or source.supplement_review_sha256 != checksum(review.read_bytes())
            or source.blind_review_sha256 == source.supplement_review_sha256
            or profile.blind == supplement.manifest
            or checksum(amendment.read_bytes()) != AMENDMENT_SHA
            or checksum(method_review.read_bytes()) != AMENDMENT_REVIEW_SHA
        ):
            raise ValueError("selection must bind a separate supplemental judgment and the reviewed amendment")
    elif source.supplement_sha256 is not None or source.supplement_review_sha256 is not None:
        raise ValueError("orphan supplemental review or manifest")
    rows = {row.anonymous: row for row in source.dispositions}
    if len(source.dispositions) != len(blind_ids) or set(rows) != blind_ids:
        raise ValueError("selection must dispose of every blinded candidate across both batches")
    if any(not row.reason.strip() for row in rows.values()):
        raise ValueError("selection and exclusions each require an auditable reason")
    by_source = {source_key: alias for alias, source_key in pool.assigned_sources.items()}
    if (
        len(by_source) != len(pool.assigned_sources) or set(pool.assigned_sources) != blind_ids
        or len(pool.rank_order) != len(by_source)
        or {item.source_key_sha256 for item in pool.rank_order} != set(by_source)
        or tuple(sorted(pool.rank_order, key=lambda item: (
            LAYERS.index(item.layer),
            {"extension-window": 1, SUPPLEMENT_WINDOW: 2}.get(item.window, 0),
            item.source_key_sha256,
        ))) != pool.rank_order
    ):
        raise ValueError("pre-blind source ranking is incomplete or has changed")
    supplemental_ranks = {
        by_source[rank.source_key_sha256] for rank in pool.rank_order
        if rank.window == SUPPLEMENT_WINDOW and rank.layer == "A"
    }
    if (
        supplement_ids != supplemental_ranks
        or any(rank.window == SUPPLEMENT_WINDOW and rank.layer != "A" for rank in pool.rank_order)
    ):
        raise ValueError("only the missing A layer may receive the supplemental batch")
    if supplement_ids:
        original_a = {
            by_source[rank.source_key_sha256] for rank in pool.rank_order
            if rank.layer == "A" and rank.window != SUPPLEMENT_WINDOW
        }
        if len(original_a) != 2 or any(rows[alias].eligible or rows[alias].selected for alias in original_a):
            raise ValueError("amended selection must preserve the two original A exclusions")
    selected = {
        binding.selected.anonymous: binding.selected.layer for binding in profile.cases
    }
    if set(selected) != {alias for alias, row in rows.items() if row.selected}:
        raise ValueError("case list differs from the reviewed selection")
    for layer in LAYERS:
        qualified = [
            by_source[item.source_key_sha256]
            for item in pool.rank_order
            if item.layer == layer and rows[by_source[item.source_key_sha256]].eligible
        ]
        if set(qualified[:2]) != {alias for alias, label in selected.items() if label == layer}:
            raise ValueError("selection does not follow the earliest eligible ranked sources")


def open_verified(
    root: Path, blind: Path, expected: str, design: str, *,
    supplement_blind: Path | None = None, require_supplement: bool = False,
) -> VerifiedBank:
    root, blind = private_root(root), private_root(blind)
    if judge_version() != JUDGE_SHA:
        raise ValueError("P2.5 requires the frozen P2.1 judge")
    raw = regular_file(root, "profile.json").read_bytes()
    if checksum(raw) != expected:
        raise ValueError("unexpected bank profile digest")
    profile = Profile.model_validate_json(raw)
    if profile.design != design:
        raise ValueError("bank profile is outside the approved P2.5 design")
    selections = tuple(row.selected for row in profile.cases)
    inventory = case_inventory(selections)
    if tuple((binding.case, binding.selected) for binding in profile.cases) != tuple(inventory.items()):
        raise ValueError("bank must bind every formal case to its frozen anonymous ordinal")
    official, supplemental_ids = _blind_batches(
        root, profile, blind, supplement_blind, require_supplement=require_supplement,
    )
    _verify_selection(root, profile, set(official), supplemental_ids)
    planned = canonical_shards(selections)
    handles: dict[str, Material] = {}
    bindings = {row.case: row for row in profile.cases}
    for ordinal, (shard, ids) in enumerate(zip(profile.shards, planned, strict=True), 1):
        shard_root = root / f"shard-{ordinal:02d}"
        actual, manifest, payload = open_bank(shard_root)
        if actual != shard_root:
            raise ValueError("unexpected shard location")
        if checksum(payload) != shard.manifest or tuple(case.id for case in manifest.cases) != ids:
            raise ValueError("missing, extra, or noncanonical judge shard")
        cold = verified_receipt(shard_root, shard.manifest, shard.cold, RunPlan(kind="calibrate", cold=True))
        warm = verified_receipt(shard_root, shard.manifest, shard.warm, RunPlan(kind="calibrate"))
        if shard.cold.id == shard.warm.id:
            raise ValueError("cold and warm calibration must have separate receipts")
        for case in manifest.cases:
            binding = bindings[case.id]
            expected_category = "B" if binding.selected.layer.startswith("B") else binding.selected.layer
            if case.category != expected_category:
                raise ValueError("judge category does not match the experimental layer")
            first_failed = _check_calibration(shard_root, shard, cold, warm, case, binding)
            inputs = InputPair.build(
                case.prompt.verified(shard_root).read_bytes(), case.allowed, binding.parents, shard_root
            )
            blind_root, blind_item = official[binding.selected.anonymous]
            _verify_blind(shard_root, blind_root, blind_item, case, binding, inputs)
            if prior := handles.get(case.id):
                if prior.case != case or first_failed != prior.baseline_failed:
                    raise ValueError("borrowed case differs in source or behavior across judge shards")
            else:
                _check_controls(shard_root, shard, binding, first_failed)
                handles[case.id] = Material(shard_root, case, binding, inputs, first_failed)
    return VerifiedBank(profile, expected, handles)
