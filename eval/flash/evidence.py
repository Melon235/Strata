"""Verify redacted gateway events against durable Flash budget records."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eval.flash.budget import CANCELLED_UNSENT, OUTPUT_LIMIT, request_counts
from eval.flash.provider import EFFORT, MODEL, PROVIDER_REJECTION
from eval.flash.synthetic import HISTORY_PROMPTS
from eval.flash.transport import TOOLS
from eval.pilot.preflight import SYNTHETIC_PROMPT, load_events
from eval.pilot.protocol import Slot, checksum
from eval.pilot.runtime import sha_file

_BOUND_EVENTS = frozenset({"dispatch", "http", "terminal", "local_cancellation"})
_OTHER_EVENTS = frozenset({"local_rejection", "provider_error"})
ATTEMPT = re.compile(r"[a-z0-9-]{1,40}")


class ProviderDenied(ValueError):
    """A durable upstream refusal has no authorized recovery in this round."""

    def __init__(self) -> None:
        super().__init__(
            "a prior provider authorization or balance refusal blocks dispatch"
        )


@dataclass(frozen=True)
class GatewayEvidence:
    dispatches: int
    terminals: int
    provider_denied: bool


def verify_gateway(
    events: list[dict[str, Any]],
    records: list[dict[str, Any]],
    prompt_sha: str,
    *,
    recoverable_prefix: bool = False,
) -> GatewayEvidence:
    """Require an ordered match. An interrupted writer may leave a trace prefix."""
    mismatch = "native gateway evidence differs from the permanent budget ledger"
    observed = []
    for event in events:
        kind = event.get("event") if isinstance(event, dict) else None
        if not isinstance(kind, str) or kind not in _BOUND_EVENTS | _OTHER_EVENTS:
            raise ValueError(mismatch)
        if kind in _BOUND_EVENTS:
            observed.append(event)

    expected: list[dict[str, Any]] = []
    minimum = 0
    for ordinal, record in enumerate(records, 1):
        minimum = len(expected)
        request_kind = record.get("request_kind", "solve")
        if record["ordinal"] != ordinal or request_kind not in ("solve", "compact"):
            raise ValueError(mismatch)
        binding = {
            "request": ordinal,
            "reservation": record["id"],
            "sha256": record["digest"],
            "prompt_sha256": prompt_sha,
            **({"request_kind": request_kind} if request_kind == "compact" else {}),
        }
        if record["outcome"] == CANCELLED_UNSENT:
            if ordinal != len(records):
                raise ValueError(mismatch)
            expected.append({"event": "local_cancellation", **binding})
            continue
        expected.append(
            {
                "event": "dispatch",
                **binding,
                "model": MODEL,
                "effort": EFFORT,
                "tools": list(TOOLS) if request_kind == "solve" else [],
                "max_output_tokens": OUTPUT_LIMIT,
            }
        )
        if record["finished_ns"] is None:
            if ordinal != len(records) or record["http"] is not None:
                raise ValueError(mismatch)
            # HTTP metadata reaches the trace before SQLite settlement. Preserve
            # the full reservation even if the upstream status is already known.
            if len(observed) == len(expected) + 1:
                status = observed[-1].get("status")
                if type(status) is not int or not 100 <= status <= 599:
                    raise ValueError(mismatch)
                expected.append({"event": "http", "request": ordinal, "status": status})
            continue
        if record["http"] is not None:
            expected.append(
                {"event": "http", "request": ordinal, "status": record["http"]}
            )
        # Settlement follows the dispatch and any HTTP event. Only its final
        # terminal event can be missing when a settled last row is recovered.
        minimum = len(expected)
        expected.append(
            {
                "event": "terminal",
                "request": ordinal,
                "outcome": record["outcome"],
                "model": record["model"],
                "metered": record["input_tokens"] is not None,
            }
        )

    if len(observed) > len(expected) or (
        recoverable_prefix and len(observed) < minimum
    ):
        raise ValueError(mismatch)
    for actual, wanted in zip(observed, expected, strict=False):
        if actual.get("request_kind", "solve") != wanted.get(
            "request_kind", "solve"
        ) or any(
            key not in actual
            or type(actual[key]) is not type(value)
            or actual[key] != value
            for key, value in wanted.items()
        ):
            raise ValueError(mismatch)
        if actual["event"] == "local_cancellation" and actual.get("reason") not in (
            "caller_interrupted",
            "request_deadline",
        ):
            raise ValueError(mismatch)
        if actual["event"] == "terminal" and "usage" in actual:
            record = records[actual["request"] - 1]
            if not actual["metered"] or not usage_matches(actual["usage"], record):
                raise ValueError(mismatch)
    return GatewayEvidence(
        sum(e["event"] == "dispatch" for e in observed),
        sum(e["event"] == "terminal" for e in observed),
        any(
            e["event"] == "http" and e["status"] in PROVIDER_REJECTION for e in observed
        ),
    )


def usage_matches(usage: Any, record: dict[str, Any]) -> bool:
    return (
        isinstance(usage, list)
        and [type(value) for value in usage] == [int, int, int, bool]
        and usage
        == [
            record["input_tokens"],
            record["cached_tokens"],
            record["output_tokens"],
            bool(record["cache_verified"]),
        ]
    )


def formal_records(
    slots: list[Slot], records: list[dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {slot.slug: [] for slot in slots}
    for record in records:
        if record["phase"] == "formal":
            if record["slot"] not in grouped:
                raise ValueError(
                    "the budget ledger contains an unplanned formal request"
                )
            grouped[record["slot"]].append(record)
    return grouped


def _count_traces(
    paths: dict[str, tuple[Path, str]],
    batches: dict[str, list[dict[str, Any]]],
    *,
    guard_dispatch: bool = False,
    legacy: bool = False,
) -> dict[str, int]:
    counts = request_counts([row for batch in batches.values() for row in batch])
    if legacy:
        counts = {"requests": counts["reservations"]}
    totals = {
        **counts,
        "dispatches": 0,
        "terminals": 0,
        "pending": 0,
        "without_trace": 0,
    }
    for name in paths.keys() | batches.keys():
        batch = batches.get(name, [])
        totals["pending"] += sum(r["finished_ns"] is None for r in batch)
        if name not in paths or not paths[name][0].is_file():
            if (
                guard_dispatch
                and batch
                and (
                    name not in paths
                    or not (paths[name][0].parent / "launch.json").is_file()
                    or len(batch) != 1
                    or (
                        batch[0]["finished_ns"] is not None
                        and batch[0]["outcome"] != CANCELLED_UNSENT
                    )
                )
            ):
                raise ValueError("a prior reservation has no recoverable gateway trace")
            totals["without_trace"] += len(batch)
            continue
        path, prompt_sha = paths[name]
        evidence = verify_gateway(
            load_events(path), batch, prompt_sha, recoverable_prefix=guard_dispatch
        )
        if guard_dispatch and evidence.provider_denied:
            raise ProviderDenied()
        totals["dispatches"] += evidence.dispatches
        totals["terminals"] += evidence.terminals
    return totals


def preflight_paths(root: Path, versions: set[str]) -> dict[str, tuple[Path, str]]:
    prompts = {version: SYNTHETIC_PROMPT for version in versions}
    prompts.update(
        {f"{arm}-history": prompt for arm, prompt in HISTORY_PROMPTS.items()}
    )
    paths = {}
    for directory in (root / "preflight").glob("*/*"):
        if not directory.is_dir():
            continue
        attempt, case = directory.parent.name, directory.name
        if case == "control":
            continue
        if ATTEMPT.fullmatch(attempt) is None or case not in prompts:
            raise ValueError("preflight gateway path does not match the frozen inputs")
        if directory.is_symlink() or directory.parent.is_symlink():
            raise ValueError("preflight evidence uses an unexpected directory alias")
        paths[f"preflight-{attempt}-{case}"] = (
            directory / "gateway.jsonl",
            checksum(prompts[case]),
        )
    return paths


def verify_preflight(
    root: Path,
    versions: set[str],
    records: list[dict[str, Any]],
    *,
    admission: str | None = None,
    guard_dispatch: bool = False,
    legacy: bool = False,
) -> dict[str, int]:
    if guard_dispatch and any(r["http"] in PROVIDER_REJECTION for r in records):
        raise ProviderDenied()
    preflight: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        if record["phase"] == "preflight":
            preflight.setdefault(record["slot"], []).append(record)
    paths = preflight_paths(root, versions)
    summary = _count_traces(
        paths, preflight, guard_dispatch=guard_dispatch, legacy=legacy
    )
    if admission is None:
        return summary

    witness = json.loads((root / "frozen/preflight.json").read_bytes())
    if witness["proof"].keys() != versions:
        raise ValueError("admission evidence does not cover the frozen toolchains")
    for version, proof in witness["proof"].items():
        slot_name = f"preflight-{admission}-{version}"
        if (
            proof["slot"] != slot_name
            or slot_name not in paths
            or "gateway.jsonl" not in proof["attachments"]
        ):
            raise ValueError("the frozen admission gateway trace is missing")
        path, prompt_sha = paths[slot_name]
        batch = preflight.get(slot_name, [])
        evidence = verify_gateway(load_events(path), batch, prompt_sha)
        if (
            not batch
            or evidence.terminals != len(batch)
            or any(
                sha_file(path.parent / name) != digest
                for name, digest in proof["attachments"].items()
            )
        ):
            raise ValueError("the admission gateway evidence differs from the freeze")
    return summary


def summarize_traces(
    root: Path,
    protocol: dict[str, Any],
    records: list[dict[str, Any]],
    *,
    legacy: bool = False,
) -> dict[str, Any]:
    slots = [Slot(**row) for row in protocol["schedule"]]
    formal = formal_records(slots, records)
    trials = root / "trials"
    formal_paths = {
        slot.slug: (
            trials / slot.slug / "gateway.jsonl",
            sha_file(root / "frozen" / slot.input_path),
        )
        for slot in slots
    }
    versions = {case["toolchain"]["go_version"] for case in protocol["cases"].values()}

    return {
        "formal": _count_traces(formal_paths, formal, legacy=legacy),
        "preflight": verify_preflight(
            root, versions, records, admission=protocol["preflight"], legacy=legacy
        ),
        "legacy_diagnostic_without_gateway": sum(
            record["phase"] == "preflight" and record["slot"] == "diagnostic-http1"
            for record in records
        ),
        "formal_without_run_record": [
            name
            for name, batch in formal.items()
            if (batch or (trials / name).exists())
            and not (trials / name / "run.json").is_file()
        ],
    }
