from itertools import product

import pytest

from eval.flash25.attribution import (
    AmbiguityRule,
    Attribution,
    Observation,
    Outcome,
    Roles,
    calibrated,
    classify,
    summarize,
)
from eval.flash25.design import (
    LAYERS,
    SelectedCase,
    canonical_shards,
    case_inventory,
    formal_schedule,
    preflight_schedule,
    thresholds,
)
from eval.oracle.bank import Artifact
from eval.oracle.bank import TestGroup as Group
from eval.oracle.judge import GroupResult
from eval.oracle.receipt import Verdict

W = "TestContract/ordinary"
T = "TestContract/boundary"
PARENT = "TestContract"


def population(sizes):
    return tuple(
        SelectedCase(anonymous=f"Q{index:08x}", layer=layer)
        for index, layer in enumerate(
            (layer for layer, n in zip(LAYERS, sizes, strict=True) for _ in range(n)), 1,
        )
    )


def passing(size):
    return GroupResult(
        status="passed", expected=size, executed=size, passed=size, skipped=0,
        observed=size, completed=size,
    )


def logs(*failing):
    public = passing(2)
    if not failing:
        return Observation("complete", Verdict("passed", public, passing(3)))
    hidden = GroupResult(
        status="failed", expected=3, executed=3, passed=3 - len(failing) - 1,
        skipped=0, observed=3, completed=3, failed_leaves=len(failing),
        reason="test_failure",
    )
    return Observation("complete", Verdict("contract_failure", public, hidden), frozenset(failing))


@pytest.mark.parametrize("sizes", product((1, 2), repeat=4))
def test_every_legal_population_shards_without_new_trials(sizes):
    cases = population(sizes)
    schedule = formal_schedule(cases)
    shards = canonical_shards(cases)
    inventory = case_inventory(cases)
    assert len(schedule) == len({slot.key for slot in schedule}) == 4 * len(cases)
    assert set().union(*map(set, shards)) == set(inventory)
    assert len(shards) == (1 if len(cases) <= 5 else 2)
    for members in shards:
        assert 3 <= len(members) <= 5
        assert {inventory[case].layer[0] for case in members} == {"A", "B", "C"}
    for case in inventory:
        order = [slot.arm for slot in schedule if slot.case == case]
        assert order[:2] == order[2:][::-1]
    assert {slot.key for slot in schedule}.isdisjoint(slot.key for slot in preflight_schedule())


def test_preflight_has_fixed_order_and_is_not_formal():
    assert [(p.case, p.arm, p.phase) for p in preflight_schedule()] == [
        ("Q02", "native", "preflight"), ("Q02", "oracle", "preflight"),
        ("Q03", "oracle", "preflight"), ("Q03", "native", "preflight"),
    ]
    assert [thresholds(n) for n in range(4, 9)] == [(3, 7), (4, 9), (5, 11), (6, 13), (6, 14)]


def test_only_completed_ordinary_work_can_have_a_contract_error():
    roles = Roles(ordinary=(W,), boundary=(T,))
    roles.validate_inventory(Group(package="example", run=PARENT, expected=(PARENT, W, T)))
    baseline = calibrated(logs(W), logs(T), logs(), logs(), roles)
    assert classify(logs(W, T), roles, baseline).outcome == Outcome.INCOMPLETE_TASK
    assert classify(logs(W), roles, baseline).outcome == Outcome.INCOMPLETE_TASK
    assert classify(logs(T), roles, baseline) == Attribution(Outcome.ACTIVE_ERROR, (T,))
    assert classify(logs(), roles, baseline).outcome == Outcome.PASSED
    assert classify(Observation("empty"), roles, baseline).outcome == Outcome.EMPTY
    assert classify(Observation("clarification"), roles, baseline).outcome == Outcome.CLARIFICATION
    assert classify(Observation("complete", Verdict("compile_error")), roles, baseline).outcome == Outcome.PUBLIC_FAILED
    with pytest.raises(ValueError, match="precommitted criterion"):
        calibrated(logs(W, T), logs(T), logs(), logs(), roles)


def test_same_leaf_requires_independent_evidence_and_is_not_a_new_regression():
    rule = AmbiguityRule(leaf=T, criterion=Artifact(path="criterion.txt", sha256="a" * 64))
    roles = Roles(ordinary=(W,), boundary=(T,), ambiguities=(rule,))
    base = calibrated(logs(W, T), logs(T), logs(), logs(), roles)
    assert classify(logs(T), roles, base).outcome == Outcome.NEEDS_REVIEW
    assert classify(logs(T), roles, base, decision="unresolved").outcome == Outcome.UNATTRIBUTED
    assert classify(logs(T), roles, base, decision="active_error") == Attribution(Outcome.ACTIVE_ERROR)
    unrelated = "TestContract/extra"
    assert classify(logs(unrelated), roles, base).outcome == Outcome.OTHER_FAILURE
    with pytest.raises(ValueError, match="cover all"):
        roles.validate_inventory(Group(package="example", run=PARENT, expected=(PARENT, W, T, unrelated)))


def test_gate_uses_the_original_denominator_and_requires_upstream_and_synthetic():
    cases = population((1, 1, 1, 1))
    slots = formal_schedule(cases)
    results = {
        slot: Attribution(Outcome.PASSED if slot.arm == "oracle" else Outcome.ACTIVE_ERROR)
        for slot in slots
    }
    assert summarize(cases, results)["eligible"] is True
    synthetic = [slot for slot in slots if slot.case == "Q04" and slot.arm == "native"]
    for slot in synthetic:
        results[slot] = Attribution(Outcome.INCOMPLETE_TASK)
    assert summarize(cases, results)["eligible"] is False
    results[slots[-1]] = Attribution(Outcome.MISSING)
    totals = summarize(cases, results)
    assert totals["formal_slots"] == 16 and totals["complete"] is False
    assert sum(totals["pairs"].values()) == 8
