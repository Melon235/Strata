"""Durable pre-dispatch charging in integer nano-CNY."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

CAP = 30_000_000_000
UNIT = 1_000_000_000
PEAK_CACHED = 40
PEAK_INPUT = 2_000
PEAK_OUTPUT = 8_000
# The documented Flash 1M window bounds even rejected text requests.
INPUT_BOUND = 1_048_576
OUTPUT_LIMIT = 16_384
RESERVATION = INPUT_BOUND * PEAK_INPUT + OUTPUT_LIMIT * PEAK_OUTPUT
REQUEST_LIMIT = 96
POLICY = {
    "cap_nano_cny": CAP,
    "pricing_nano_cny_per_token": {
        "cached": PEAK_CACHED,
        "input": PEAK_INPUT,
        "output": PEAK_OUTPUT,
    },
    "official_input_bound": INPUT_BOUND,
    "max_output_tokens": OUTPUT_LIMIT,
    "reservation_nano_cny": RESERVATION,
    "requests_per_slot": REQUEST_LIMIT,
}
POLICY_SHA = hashlib.sha256(json.dumps(POLICY, sort_keys=True).encode()).hexdigest()
RequestKind = Literal["solve", "compact"]
CANCELLED_UNSENT = "cancelled_unsent"


class BudgetExhausted(RuntimeError):
    pass


def request_counts(records: list[dict[str, Any]]) -> dict[str, int]:
    """Count liable reservations separately from rows known never to have been sent."""
    cancelled = sum(row["outcome"] == CANCELLED_UNSENT for row in records)
    return {
        "reservations": len(records),
        "requests": len(records) - cancelled,
        "cancelled_unsent": cancelled,
        "unknown": sum(
            row["input_tokens"] is None and row["outcome"] != CANCELLED_UNSENT
            for row in records
        ),
    }


def amount(nano: int) -> str:
    integral, fraction = divmod(nano, UNIT)
    return f"{integral}.{fraction:09d}"


@dataclass(frozen=True)
class Usage:
    input: int
    cached: int
    output: int
    cache_verified: bool

    @property
    def peak_charge(self) -> int:
        return (
            (self.input - self.cached) * PEAK_INPUT
            + self.cached * PEAK_CACHED
            + self.output * PEAK_OUTPUT
        )

    @classmethod
    def from_terminal(cls, data: Any) -> Usage:
        if not isinstance(data, dict):
            raise TypeError("terminal usage missing")
        inputs, outputs, total = (
            data.get(key) for key in ("input_tokens", "output_tokens", "total_tokens")
        )
        if (
            type(inputs) is not int
            or type(outputs) is not int
            or type(total) is not int
        ):
            raise ValueError("terminal usage must contain three integer token counts")
        if (
            not 0 <= inputs <= INPUT_BOUND
            or not 0 <= outputs <= OUTPUT_LIMIT
            or total != inputs + outputs
        ):
            raise ValueError("terminal usage is invalid or exceeds the frozen limits")
        tools = data.get("server_tool_use")
        if tools is not None and (not isinstance(tools, dict) or any(tools.values())):
            raise ValueError("server tools outside the paid protocol")
        details = data.get("input_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
        if type(cached) is int and 0 <= cached <= inputs:
            return cls(inputs, cached, outputs, True)
        return cls(inputs, 0, outputs, False)


class Ledger:
    """One exclusive creation step. Every subsequent open requires the same policy."""

    def __init__(self, path: Path, policy: str, *, read_only: bool = False) -> None:
        self.path = path
        self.policy = policy
        self.read_only = read_only

    @classmethod
    def initialize(cls, path: Path, policy: str) -> Ledger:
        with os.fdopen(
            os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
        ):
            pass
        ledger = cls(path, policy)
        with ledger._connect() as conn:
            conn.executescript("""
                CREATE TABLE policy (value TEXT NOT NULL);
                CREATE TABLE requests (
                    id INTEGER PRIMARY KEY,
                    slot TEXT NOT NULL,
                    phase TEXT NOT NULL CHECK (phase IN ('preflight','formal')),
                    request_kind TEXT NOT NULL DEFAULT 'solve' CHECK (request_kind IN ('solve','compact')),
                    ordinal INTEGER NOT NULL,
                    digest TEXT NOT NULL,
                    reserved INTEGER NOT NULL,
                    charge INTEGER NOT NULL,
                    issued_ns INTEGER NOT NULL,
                    http INTEGER,
                    outcome TEXT,
                    finished_ns INTEGER,
                    input_tokens INTEGER,
                    cached_tokens INTEGER,
                    output_tokens INTEGER,
                    cache_verified INTEGER,
                    model TEXT,
                    UNIQUE (slot, ordinal)
                );
            """)
            conn.execute("INSERT INTO policy(value) VALUES (?)", (policy,))
            conn.commit()
        return ledger

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        mode = "ro" if self.read_only else "rw"
        conn = sqlite3.connect(
            self.path.as_uri() + f"?mode={mode}", uri=True, timeout=15
        )
        try:
            if not self.read_only:
                conn.execute("PRAGMA synchronous=FULL")
            conn.row_factory = sqlite3.Row
            yield conn
        finally:
            conn.close()

    def _verify(self, conn: sqlite3.Connection) -> None:
        if [row[0] for row in conn.execute("SELECT value FROM policy")] != [
            self.policy
        ]:
            raise ValueError("billing policy differs from its initialization")

    def reserve(
        self,
        slot: str,
        phase: str,
        digest: str,
        *,
        request_kind: RequestKind = "solve",
        require_running: Callable[[], None] | None = None,
    ) -> tuple[int, int]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._verify(conn)
            used = conn.execute(
                "SELECT coalesce(sum(charge),0) FROM requests"
            ).fetchone()[0]
            ordinal = conn.execute(
                "SELECT count(*)+1 FROM requests WHERE slot=?", (slot,)
            ).fetchone()[0]
            if ordinal > REQUEST_LIMIT:
                raise BudgetExhausted("frozen request limit reached")
            if used + RESERVATION > CAP:
                raise BudgetExhausted("a worst-case request would exceed CNY 30")
            if require_running is not None:
                require_running()
            record = conn.execute(
                "INSERT INTO requests(slot,phase,request_kind,ordinal,digest,reserved,charge,issued_ns) VALUES (?,?,?,?,?,?,?,?)",
                (
                    slot,
                    phase,
                    request_kind,
                    ordinal,
                    digest,
                    RESERVATION,
                    RESERVATION,
                    time.time_ns(),
                ),
            ).lastrowid
            conn.commit()
            if record is None:
                raise RuntimeError("failed to persist the charge reservation")
            return record, ordinal

    def finish(
        self,
        record: int,
        status: int | None,
        outcome: str,
        usage: Usage | None,
        model: str | None,
    ) -> None:
        if outcome == CANCELLED_UNSENT:
            raise ValueError("an unsent reservation requires local cancellation")
        self._settle(record, status, outcome, usage, model)

    def cancel_unsent(self, record: int) -> None:
        self._settle(record, None, CANCELLED_UNSENT, None, None)

    def _settle(
        self,
        record: int,
        status: int | None,
        outcome: str,
        usage: Usage | None,
        model: str | None,
    ) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._verify(conn)
            reserved = conn.execute(
                "SELECT reserved FROM requests WHERE id=?", (record,)
            ).fetchone()[0]
            if usage is not None and not 0 <= usage.peak_charge <= reserved:
                raise ValueError("reported charge exceeds its reservation")
            charge = reserved if usage is None else usage.peak_charge
            if outcome == CANCELLED_UNSENT:
                charge = 0
            changed = conn.execute(
                "UPDATE requests SET charge=?, http=?, outcome=?, finished_ns=?, input_tokens=?,"
                " cached_tokens=?, output_tokens=?, cache_verified=?, model=? WHERE id=? AND outcome IS NULL",
                (
                    charge,
                    status,
                    outcome,
                    time.time_ns(),
                    usage and usage.input,
                    usage and usage.cached,
                    usage and usage.output,
                    usage and int(usage.cache_verified),
                    model,
                    record,
                ),
            ).rowcount
            if changed != 1:
                raise ValueError(
                    "cannot settle a missing or already finalized reservation"
                )
            conn.commit()

    def records(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            self._verify(conn)
            rows = [
                dict(row) for row in conn.execute("SELECT * FROM requests ORDER BY id")
            ]
        for row in rows:
            reported = row["input_tokens"]
            expected = RESERVATION
            if row["outcome"] == CANCELLED_UNSENT:
                if row["finished_ns"] is None or any(
                    row[key] is not None
                    for key in (
                        "http",
                        "model",
                        "input_tokens",
                        "cached_tokens",
                        "output_tokens",
                        "cache_verified",
                    )
                ):
                    raise ValueError("unsent reservation contains supplier evidence")
                expected = 0
            elif reported is not None:
                units = Usage.from_terminal(
                    {
                        "input_tokens": reported,
                        "output_tokens": row["output_tokens"],
                        "input_tokens_details": {"cached_tokens": row["cached_tokens"]}
                        if row["cache_verified"]
                        else {},
                        "total_tokens": reported + row["output_tokens"],
                    }
                )
                if units.cached != row["cached_tokens"] or row["finished_ns"] is None:
                    raise ValueError("ledger usage does not match its settlement")
                expected = units.peak_charge
            if row["reserved"] != RESERVATION or row["charge"] != expected:
                raise ValueError("ledger charge differs from its usage or reservation")
        if sum(row["charge"] for row in rows) > CAP:
            raise ValueError("persisted charges exceed the budget authorization")
        return rows

    def totals(self, *, legacy: bool = False) -> dict[str, Any]:
        rows = self.records()
        result = {}
        for phase in ("preflight", "formal", "total"):
            batch = [row for row in rows if phase == "total" or row["phase"] == phase]
            measured = [row for row in batch if row["input_tokens"] is not None]
            counts = request_counts(batch)
            if legacy:
                del counts["reservations"]
                if not counts["cancelled_unsent"]:
                    del counts["cancelled_unsent"]
            result[phase] = {
                **counts,
                "measured": len(measured),
                "input": sum(row["input_tokens"] for row in measured),
                "cached": sum(row["cached_tokens"] for row in measured),
                "output": sum(row["output_tokens"] for row in measured),
                "count_without_verified_cache": sum(
                    not row["cache_verified"] for row in measured
                ),
                "measured_peak_nano": sum(row["charge"] for row in measured),
                "upper_nano": sum(row["charge"] for row in batch),
            }
        return result
