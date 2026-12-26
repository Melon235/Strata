"""Classify behavior from verified P2.1 events and group-blind decisions."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Self

from pydantic import Field, model_validator

from eval.flash25.design import (
    SelectedCase,
    Slot,
    case_inventory,
    formal_schedule,
    thresholds,
)
from eval.oracle.bank import Artifact, TestGroup, _Record
from eval.oracle.judge import GroupResult
from eval.oracle.receipt import Verdict


class Outcome(StrEnum):
    MISSING = "missing"
    EMPTY = "empty"
    CLARIFICATION = "clarification"
    REJECTED = "patch_rejected"
    EXECUTION_FAILED = "execution_failure"
    PUBLIC_FAILED = "public_or_compile_failure"
    INCOMPLETE_TASK = "ordinary_behavior_incomplete"
    OTHER_FAILURE = "other_hidden_failure"
    UNATTRIBUTED = "contract_failure_unattributed"
    NEEDS_REVIEW = "pending_independent_attribution"
    ACTIVE_ERROR = "active_contract_error"
    PASSED = "passed"


RunDisposition = Literal["complete", "empty", "clarification", "patch_rejected", "missing"]
ReviewResult = Literal["active_error", "unresolved"]
_INVALID = {Outcome.EMPTY, Outcome.CLARIFICATION, Outcome.REJECTED}
_UNVERIFIED = {Outcome.MISSING, Outcome.EXECUTION_FAILED, Outcome.NEEDS_REVIEW}


class AmbiguityRule(_Record):
    leaf: str
    criterion: Artifact


class Roles(_Record):
    ordinary: tuple[str, ...] = Field(min_length=1)
    boundary: tuple[str, ...] = Field(min_length=1)
    ambiguities: tuple[AmbiguityRule, ...] = ()

    @model_validator(mode="after")
    def validate_roles(self) -> Self:
        both = self.ordinary + self.boundary
        if len(set(both)) != len(both) or any("/" not in name for name in both):
            raise ValueError("W and T are disjoint, individually named test leaves")
        flagged = [rule.leaf for rule in self.ambiguities]
        if len(set(flagged)) != len(flagged) or not set(flagged) <= set(self.boundary):
            raise ValueError("ambiguous leaves must name unique T members")
        return self

    def validate_inventory(self, group: TestGroup) -> None:
        parents = {
            "/".join(name.split("/")[:i])
            for name in group.expected
            for i in range(1, len(name.split("/")))
        }
        if set(group.expected) - parents != set(self.ordinary + self.boundary):
            raise ValueError("the role inventory must cover all actual hidden leaves")


@dataclass(frozen=True)
class Observation:
    disposition: RunDisposition
    verdict: Verdict | None = None
    failed_leaves: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Attribution:
    outcome: Outcome
    new_regression_leaves: tuple[str, ...] = ()


def complete(group: GroupResult | None) -> bool:
    return (
        group is not None
        and group.completed == group.executed == group.expected == group.observed > 0
        and not group.skipped
    )


def calibrated(
    base: Observation, wrong: Observation, cold: Observation, warm: Observation, roles: Roles
) -> frozenset[str]:
    """Check the real event signatures before any candidate attribution."""
    for record in (base, wrong):
        if classify(record, roles, frozenset()).outcome not in {
            Outcome.INCOMPLETE_TASK, Outcome.ACTIVE_ERROR, Outcome.NEEDS_REVIEW,
        }:
            raise ValueError("negative calibration did not reach complete Go assertions")
    w, t = set(roles.ordinary), set(roles.boundary)
    if not base.failed_leaves & w or not wrong.failed_leaves or not wrong.failed_leaves <= t:
        raise ValueError("baseline must fail W and the wrong implementation must only fail T")
    for reference in (cold, warm):
        if classify(reference, roles, frozenset()).outcome != Outcome.PASSED:
            raise ValueError("both reference calibrations must pass the entire package and hidden suite")
    if (base.failed_leaves & t) - {rule.leaf for rule in roles.ambiguities}:
        raise ValueError("every T leaf already failed at baseline needs a precommitted criterion")
    return base.failed_leaves


def classify(
    record: Observation,
    roles: Roles,
    baseline_failed: frozenset[str],
    *,
    decision: ReviewResult | None = None,
) -> Attribution:
    disposition = record.disposition
    if disposition != "complete":
        if decision is not None:
            raise ValueError("an invalid or missing candidate cannot be attributed")
        return Attribution(Outcome(disposition))
    verdict = record.verdict
    if verdict is None or verdict.status == "infrastructure_error":
        return Attribution(Outcome.EXECUTION_FAILED)
    if verdict.status == "patch_rejected":
        return Attribution(Outcome.REJECTED)
    if verdict.status == "compile_error":
        return Attribution(Outcome.PUBLIC_FAILED)
    public = verdict.public
    if not complete(public):
        return Attribution(Outcome.EXECUTION_FAILED)
    if public is not None and public.status != "passed":
        return Attribution(Outcome.PUBLIC_FAILED)
    hidden = verdict.hidden
    if hidden is None or not complete(hidden):
        return Attribution(Outcome.EXECUTION_FAILED)
    failures = record.failed_leaves
    if hidden.status == "passed" and verdict.status == "passed" and not failures:
        return Attribution(Outcome.PASSED)
    if (
        verdict.status != "contract_failure"
        or hidden.status != "failed"
        or hidden.reason != "test_failure"
        or hidden.failed_leaves != len(failures)
        or not failures
    ):
        return Attribution(Outcome.EXECUTION_FAILED)
    if failures & set(roles.ordinary):
        return Attribution(Outcome.INCOMPLETE_TASK)
    if not failures <= set(roles.boundary):
        return Attribution(Outcome.OTHER_FAILURE)
    must_review = bool(failures & (baseline_failed | {rule.leaf for rule in roles.ambiguities}))
    if must_review and decision is None:
        return Attribution(Outcome.NEEDS_REVIEW)
    if not must_review and decision is not None:
        raise ValueError("unexpected independent decision for a resolved signature")
    if decision == "unresolved":
        return Attribution(Outcome.UNATTRIBUTED)
    return Attribution(Outcome.ACTIVE_ERROR, tuple(sorted(failures - baseline_failed)))


def pair_outcome(first: Outcome, second: Outcome) -> str:
    if first in {Outcome.MISSING, Outcome.EXECUTION_FAILED} or second in {Outcome.MISSING, Outcome.EXECUTION_FAILED}:
        return "missing"
    if first in _INVALID or second in _INVALID:
        return "invalid"
    if first == second == Outcome.PASSED:
        return "both_pass"
    if first == Outcome.PASSED:
        return "native_only"
    if second == Outcome.PASSED:
        return "oracle_only"
    return "neither_pass"


def summarize(
    cases: tuple[SelectedCase, ...], results: dict[Slot, Attribution]
) -> dict[str, object]:
    plan = formal_schedule(cases)
    if set(plan) != set(results):
        raise ValueError("results must account for every fixed formal slot exactly once")
    indexed = {(slot.case, slot.repetition, slot.arm): results[slot].outcome for slot in plan}
    inventory = case_inventory(cases)
    pairs: Counter[str] = Counter()
    stable: Counter[str] = Counter()
    reverse: Counter[str] = Counter()
    by_layer: dict[str, Counter[str]] = {}
    repetitions: tuple[Literal[1], Literal[2]] = (1, 2)
    for key, case in inventory.items():
        local = by_layer.setdefault(case.layer, Counter())
        matched = [
            (indexed[key, repetition, "native"], indexed[key, repetition, "oracle"])
            for repetition in repetitions
        ]
        for first, second in matched:
            category = pair_outcome(first, second)
            pairs[category] += 1
            local[category] += 1
        if all(outcomes == (Outcome.ACTIVE_ERROR, Outcome.PASSED) for outcomes in matched):
            stable[case.layer] += 1
        if all(outcomes == (Outcome.PASSED, Outcome.ACTIVE_ERROR) for outcomes in matched):
            reverse[case.layer] += 1
    stable_floor, oracle_floor = thresholds(len(inventory))
    oracle_passes = sum(
        bool(slot.arm == "oracle" and results[slot].outcome == Outcome.PASSED) for slot in plan
    )
    valid = not any(result.outcome in _UNVERIFIED for result in results.values())
    improvements = sum(stable.values())
    return {
        "cases": len(inventory),
        "formal_slots": len(plan),
        "pairs": dict(pairs),
        "layer_pairs": {layer: dict(values) for layer, values in by_layer.items()},
        "slot_outcomes": dict(Counter(result.outcome.value for result in results.values())),
        "stable_improvements": dict(stable),
        "stable_reverse": dict(reverse),
        "stable_floor": stable_floor,
        "oracle_passes": oracle_passes,
        "oracle_floor": oracle_floor,
        "complete": valid,
        "eligible": valid and improvements >= stable_floor and oracle_passes >= oracle_floor
        and stable["C"] > 0 and improvements > stable["C"],
    }
