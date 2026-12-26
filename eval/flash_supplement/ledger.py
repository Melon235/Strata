"""An isolated slot namespace on the original, append-only accounting file."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from typing import Any

from eval.flash.budget import Ledger, RequestKind, Usage
from eval.flash24.protocol import SLOTS as ORIGINAL_SLOTS
from eval.flash24.protocol import canonical
from eval.pilot.protocol import checksum

BASE_COUNT = 86
BASE_SHA = "e575929dc809c52674d220899f3b134573f92a9b2c5dfe9d9f0b68162e7a1bbe"
BASE_UPPER = 3_970_947_040
SLOTS = ORIGINAL_SLOTS[1:]
NAMESPACE = "supplement-p24-v1:"
_ORDER = {slot.slug: slot.order for slot in SLOTS}
_PHYSICAL = {NAMESPACE + name: name for name in _ORDER}


class SupplementLedger(Ledger):
    """Map only the new slots for reuse of the original capture and judge code.

    Writes and the spending limit use the original SQLite transactions. In
    particular, neither the 71 preflight nor the 15 failed-slot rows are hidden
    from the reservation guard. The solver holds the original global job lock.
    """

    def __init__(self, ledger: Ledger, *, expected_prefix: str = BASE_SHA) -> None:
        super().__init__(ledger.path, ledger.policy, read_only=ledger.read_only)
        self.expected_prefix = expected_prefix

    def raw_records(self) -> list[dict[str, Any]]:
        records = super().records()
        if (
            len(records) < BASE_COUNT
            or checksum(canonical(records[:BASE_COUNT])) != self.expected_prefix
        ):
            raise ValueError("the original 86-row ledger prefix differs")
        latest_slot = 1
        ordinals: Counter[str] = Counter()
        for record in records[BASE_COUNT:]:
            name = _PHYSICAL.get(record["slot"])
            if (
                record["phase"] != "formal"
                or name is None
                or _ORDER[name] < latest_slot
            ):
                raise ValueError("unexpected request outside the supplemental schedule")
            latest_slot = _ORDER[name]
            ordinals[name] += 1
            if record["ordinal"] != ordinals[name]:
                raise ValueError(
                    "the supplemental reservation ordinal is discontinuous"
                )
        return records

    def records(self) -> list[dict[str, Any]]:
        raw = self.raw_records()
        return raw[:BASE_COUNT] + [
            row | {"slot": _PHYSICAL[row["slot"]]} for row in raw[BASE_COUNT:]
        ]

    def reserve(
        self,
        slot: str,
        phase: str,
        digest: str,
        *,
        request_kind: RequestKind = "solve",
        require_running: Callable[[], None] | None = None,
    ) -> tuple[int, int]:
        if slot not in _ORDER or phase != "formal":
            raise ValueError(
                "only the originally unused slots may reserve supplemental funds"
            )
        records = self.raw_records()
        if (
            len(records) > BASE_COUNT
            and _ORDER[_PHYSICAL[records[-1]["slot"]]] > _ORDER[slot]
        ):
            raise ValueError("an earlier slot cannot reserve after a later slot")
        return super().reserve(
            NAMESPACE + slot,
            phase,
            digest,
            request_kind=request_kind,
            require_running=require_running,
        )

    def _require_supplemental_record(self, record: int) -> None:
        if not any(row["id"] == record for row in self.raw_records()[BASE_COUNT:]):
            raise ValueError(
                "original reservations cannot be settled by the supplement"
            )

    def finish(
        self,
        record: int,
        status: int | None,
        outcome: str,
        usage: Usage | None,
        model: str | None,
    ) -> None:
        self._require_supplemental_record(record)
        super().finish(record, status, outcome, usage, model)

    def cancel_unsent(self, record: int) -> None:
        self._require_supplemental_record(record)
        super().cancel_unsent(record)
