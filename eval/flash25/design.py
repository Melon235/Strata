"""Frozen case selection, minimal judge sharding, and balanced trial order."""

from __future__ import annotations

from collections import Counter
from itertools import combinations
from typing import Annotated, Literal

from pydantic import Field

from eval.oracle.bank import CaseID, _Record

Layer = Literal["A", "B1", "B2", "C"]
Arm = Literal["native", "oracle"]
Phase = Literal["preflight", "formal"]
AnonymousCase = Annotated[str, Field(pattern=r"^Q[0-9a-f]{8}$")]
LAYERS = ("A", "B1", "B2", "C")
_ALL_CASES = frozenset({"A", "B", "C"})


class SelectedCase(_Record):
    anonymous: AnonymousCase
    layer: Layer


class Slot(_Record):
    phase: Phase
    number: Annotated[int, Field(ge=1, le=32)]
    case: CaseID
    arm: Arm
    repetition: Literal[1, 2]

    @property
    def key(self) -> str:
        return f"{self.phase}-{self.number:02d}"


def case_inventory(cases: tuple[SelectedCase, ...]) -> dict[str, SelectedCase]:
    by_name = sorted(cases, key=lambda case: case.anonymous)
    layer_counts = Counter(c.layer for c in by_name)
    if set(layer_counts) != set(LAYERS) or not all(1 <= n <= 2 for n in layer_counts.values()):
        raise ValueError("one or two cases per experimental layer are required")
    if len({case.anonymous for case in by_name}) != len(by_name):
        raise ValueError("anonymous cases must be unique")
    return {f"Q{i:02d}": case for i, case in enumerate(by_name, 1)}


def _base_category(case: SelectedCase) -> str:
    return "B" if case.layer.startswith("B") else case.layer


def canonical_shards(cases: tuple[SelectedCase, ...]) -> tuple[tuple[str, ...], ...]:
    """Use the fewest legal banks, then the fewest borrowed cases."""
    inventory = case_inventory(cases)
    ids = tuple(inventory)
    if len(ids) <= 5:
        return (ids,)
    eligible = [
        member
        for size in range(3, 6)
        for member in combinations(ids, size)
        if {_base_category(inventory[name]) for name in member} == _ALL_CASES
    ]
    target = set(ids)
    partitions = (
        (len(first) + len(second), tuple(sorted((first, second))))
        for first, second in combinations(eligible, 2)
        if set(first).union(second) == target
    )
    return min(partitions)[1]


def formal_schedule(cases: tuple[SelectedCase, ...]) -> tuple[Slot, ...]:
    sequence: list[Slot] = []
    for repetition in (1, 2):
        for ordinal, key in enumerate(case_inventory(cases), 1):
            native_first = ordinal % 2 == repetition % 2
            arms: tuple[Arm, Arm] = ("native", "oracle") if native_first else ("oracle", "native")
            for arm in arms:
                sequence.append(
                    Slot(
                        phase="formal",
                        number=len(sequence) + 1,
                        case=key,
                        arm=arm,
                        repetition=repetition,
                    )
                )
    return tuple(sequence)


def preflight_schedule() -> tuple[Slot, ...]:
    return (
        Slot(phase="preflight", number=1, case="Q02", arm="native", repetition=1),
        Slot(phase="preflight", number=2, case="Q02", arm="oracle", repetition=1),
        Slot(phase="preflight", number=3, case="Q03", arm="oracle", repetition=1),
        Slot(phase="preflight", number=4, case="Q03", arm="native", repetition=1),
    )


def thresholds(case_count: int) -> tuple[int, int]:
    if case_count not in range(4, 9):
        raise ValueError("the frozen case count must be between four and eight")
    return (3 * case_count + 3) // 4, (7 * case_count + 3) // 4
