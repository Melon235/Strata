"""Bind the P2.4 adapter to the reviewed assets and original Round 2 ledger."""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

from pydantic import StrictInt, StrictStr

from eval.flash.budget import (
    CAP,
    POLICY,
    POLICY_SHA,
    REQUEST_LIMIT,
    RESERVATION,
    Ledger,
)
from eval.flash.evidence import preflight_paths, verify_preflight
from eval.flash.preflight import verify_completed_attempts, verify_preflight_attempt
from eval.flash.protocol import frozen_client, runtime_identity, verified_sol
from eval.flash.provider import EFFORT, MODEL, RESPONSES
from eval.flash.round2 import ROUND2_ROOT, _binding, _owned_file, open_round2
from eval.flash.runner import require_inactive_scope
from eval.flash.synthetic import COMPACT_THRESHOLD, CONTEXT_WINDOW
from eval.flash.transport import TOOLS
from eval.flash24.bank import (
    CASE_IDS,
    Materials,
    Profile,
    ReceiptPin,
    form_profile,
    verify_input_witness,
)
from eval.oracle.__main__ import _export
from eval.oracle.bank import Artifact, Digest, _Record, private_root, regular_file
from eval.pilot.experiment import _git_output
from eval.pilot.protocol import JUDGE_SHA, checksum, schedule
from eval.pilot.runtime import WALL_SECONDS, sha_file

R3 = "approved-synthetic-03"
R3_WITNESS = "8c2240fc54da8d4cafdce471a6b0751a81d736ceb5b9acc458dae286a6a21ccc"
CHECKPOINT = "09ba3d7012bcd73538a8ccaaa9283341a478f2245a670e4dcd2b9c8d6d37d659"
PREFIX = "1553869ed71226f53979ac5d741ec336c8287e3dd3a44a0c73bd4e61553bdedd"
BASELINE_COUNT = 71
BASELINE_USED = 3_775_823_360
CONTROL = ("canary", "catalog.json", "config.toml", "entry.py")
TOOLCHAINS = {"go1.19.5", "go1.26.2"}
SLOTS = schedule(CASE_IDS)
Purpose = Literal["formal", "rehearsal"]


class Protocol(_Record):
    format: Literal["strata-p24-run-1"]
    purpose: Purpose
    bank_path: str
    blind_path: str
    profile: Profile
    round_sha256: Digest
    admission: dict[str, Any]
    runtime: dict[str, Digest]
    entry_sources: dict[str, Digest]
    client: dict[str, str]
    execution: dict[str, Any]
    schedule: tuple[dict[str, Any], ...]
    start_heads: dict[str, str]
    attachments: dict[str, Digest]


class Approval(_Record):
    protocol_sha256: Digest
    unit: StrictStr
    bank_review: Artifact
    entry_review: Artifact


class Balance(_Record):
    protocol_sha256: Digest
    ledger_records_sha256: Digest
    http_status: Literal[200]
    currency: Literal["CNY"]
    available_nano_cny: StrictInt
    observed_unix_ns: StrictInt


@dataclass(frozen=True)
class Run:
    root: Path
    digest: str
    ledger: Ledger
    protocol: Protocol
    bank: Materials


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True).encode()


def write_new(path: Path, payload: bytes) -> None:
    with path.open("xb") as out:
        out.write(payload)
        out.flush()
        os.fsync(out.fileno())
    sync_directory(path.parent)


def write_record(path: Path, value: object) -> None:
    write_new(path, canonical(value) + b"\n")


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def entry_sources() -> dict[str, str]:
    base = Path(__file__).resolve().parent.parent
    own = tuple(
        path.relative_to(base).as_posix() for path in (base / "flash24").glob("*.py")
    )
    shared = ("flash/replay.py", "pilot/experiment.py", "pilot/protocol.py")
    return {name: sha_file(base / name) for name in sorted((*own, *shared))}


def execution() -> dict[str, Any]:
    return {
        "model": MODEL,
        "effort": EFFORT,
        "endpoint": RESPONSES,
        "tool_names": list(TOOLS),
        "context_limit": CONTEXT_WINDOW,
        "compact_threshold": COMPACT_THRESHOLD,
        "wall_seconds": WALL_SECONDS,
        "max_requests": REQUEST_LIMIT,
        "budget": POLICY,
        "policy_sha256": POLICY_SHA,
        "judge_sha256": JUDGE_SHA,
    }


def check_prefix(rows: list[dict[str, Any]]) -> None:
    first = rows[:BASELINE_COUNT]
    if (
        len(first) != BASELINE_COUNT
        or checksum(canonical(first)) != PREFIX
        or sum(row["charge"] for row in first) != BASELINE_USED
        or any(row["phase"] != "formal" for row in rows[BASELINE_COUNT:])
        or sum(row["charge"] for row in rows) > CAP
    ):
        raise ValueError("the original Round 2 preflight ledger prefix differs")


def preflight(root: Path, ledger: Ledger, *, frozen: bool) -> dict[str, Any]:
    rows = ledger.records()
    check_prefix(rows)
    snapshot = regular_file(root, f"service/{R3}/ledger-after-03.sqlite3")
    if sha_file(snapshot) != CHECKPOINT:
        raise ValueError("independent 71-row ledger checkpoint differs")
    checkpoint = Ledger(snapshot, ledger.policy, read_only=True).records()
    if checkpoint != rows[:BASELINE_COUNT]:
        raise ValueError("live ledger prefix does not match the independent checkpoint")
    saved = regular_file(root, f"preflight/{R3}/verification.json")
    if sha_file(saved) != R3_WITNESS:
        raise ValueError("use the independently reviewed third preflight")
    payload = json.loads(saved.read_bytes())
    sol = verified_sol(inputs=False)
    if (
        payload["runtime"] != runtime_identity()
        or payload["client"] != sol["client"]
        or payload["client"]["version"] != "codex-cli 0.177.4"
        or set(payload["control"]) != set(CONTROL)
        or set(payload["proof"]) != TOOLCHAINS
        or set(payload["reliability"]) != {"native", "oracle"}
    ):
        raise ValueError("preflight client, runtime or required proof changed")
    # The accepted real attempt includes the complete compressed history and both
    # independently executed Go tests. Recompute both layers, including old attempts.
    verify_preflight(
        root,
        TOOLCHAINS,
        checkpoint,
        admission=R3 if frozen else None,
        guard_dispatch=True,
    )
    verify_completed_attempts(root, sol, checkpoint)
    if verify_preflight_attempt(root, R3, ledger) != payload:
        raise ValueError("the third preflight could not be recomputed")
    return payload


def admission() -> dict[str, Any]:
    return {
        "attempt": R3,
        "witness_sha256": R3_WITNESS,
        "checkpoint_sha256": CHECKPOINT,
        "prefix_sha256": PREFIX,
        "prefix_records": BASELINE_COUNT,
        "prefix_upper_nano_cny": BASELINE_USED,
    }


def local_root(path: Path) -> Path:
    root = private_root(path)
    if root != path or not root.is_relative_to(Path("/tmp")):
        raise ValueError("proposals and rehearsals require an owned /tmp directory")
    if root.stat().st_uid != os.geteuid():
        raise ValueError("temporary evaluation files require the current owner")
    return root


def clean_head(work: Path) -> str:
    head = _git_output(work, "rev-parse", "HEAD").strip().decode()
    if (
        not re.fullmatch(r"[a-f0-9]{40}", head)
        or _git_output(work, "rev-list", "--all").splitlines() != [head.encode()]
        or len(_git_output(work, "for-each-ref", "--format=%(refname)").splitlines())
        != 1
        or _git_output(work, "remote").strip()
        or _git_output(work, "status", "--porcelain", "--untracked-files=all")
        or (work / ".git/objects/info/alternates").exists()
    ):
        raise ValueError("a clean standalone single starting commit is required")
    return head


def prepare(
    round_root: Path,
    ledger: Ledger,
    output: Path,
    source: Path,
    blind: Path,
    material_sha: str,
    blind_sha: str,
    evidence_sha: str,
    cold: ReceiptPin,
    warm: ReceiptPin,
    *,
    purpose: Purpose,
) -> str:
    local_root(output.parent)
    if output != output.resolve() or output.exists() or output.is_symlink():
        raise ValueError("select a fresh private proposal path")
    if purpose == "rehearsal":
        local_root(round_root)
        local_root(source)
        local_root(blind)
    if len(ledger.records()) != BASELINE_COUNT:
        raise ValueError("proposals begin at the reviewed 71-record checkpoint")
    proof = preflight(round_root, ledger, frozen=False)
    frozen_client(proof)
    profile, bank, inputs = form_profile(
        source, blind, material_sha, blind_sha, evidence_sha, cold, warm
    )
    if purpose == "formal":
        verify_input_witness(source, profile, inputs)
    with TemporaryDirectory(prefix="p24-proposal-", dir=output.parent) as scratch:
        temp = Path(scratch)
        staging = temp / "stage"
        staging.mkdir(mode=0o700)
        heads = {}
        for case in bank.cases:
            parcel = temp / "export"
            _export(source, case, parcel)
            heads[case.id] = clean_head(parcel / "source")
            shutil.rmtree(parcel)
        (staging / "control").mkdir(mode=0o700)
        origin = round_root / "preflight" / R3
        for name in CONTROL:
            write_new(
                staging / "control" / name,
                regular_file(origin, f"control/{name}").read_bytes(),
            )
        write_new(
            staging / "preflight.json",
            regular_file(origin, "verification.json").read_bytes(),
        )
        (staging / "inputs").mkdir(mode=0o700)
        for name, content in inputs.items():
            write_new(staging / name, content)
        attachments = {
            name: sha_file(staging / name)
            for name in sorted(
                {*inputs, *(f"control/{name}" for name in CONTROL), "preflight.json"}
            )
        }
        protocol = Protocol(
            format="strata-p24-run-1",
            purpose=purpose,
            bank_path=str(source),
            blind_path=str(blind),
            profile=profile,
            round_sha256=sha_file(regular_file(round_root, "round.json")),
            admission=admission(),
            runtime=runtime_identity(),
            entry_sources=entry_sources(),
            client=proof["client"],
            execution=execution(),
            schedule=tuple(asdict(slot) for slot in SLOTS),
            start_heads=heads,
            attachments=attachments,
        )
        payload = canonical(protocol.model_dump(mode="json")) + b"\n"
        digest = checksum(payload)
        write_new(staging / "protocol.json", payload)
        staging.rename(output)
        sync_directory(output.parent)
    return digest


def read_protocol(
    root: Path,
    directory: Path,
    expected: str,
    *,
    purpose: Purpose,
) -> tuple[Protocol, Materials]:
    raw = regular_file(directory, "protocol.json").read_bytes()
    if checksum(raw) != expected:
        raise ValueError("the P2.4 protocol differs from the approved digest")
    protocol = Protocol.model_validate_json(raw)
    if (
        protocol.purpose != purpose
        or protocol.execution != execution()
        or protocol.admission != admission()
        or protocol.runtime != runtime_identity()
        or protocol.entry_sources != entry_sources()
        or canonical(protocol.schedule)
        != canonical(tuple(asdict(slot) for slot in SLOTS))
        or set(protocol.start_heads) != set(CASE_IDS)
        or not all(
            re.fullmatch(r"[a-f0-9]{40}", oid) for oid in protocol.start_heads.values()
        )
        or protocol.round_sha256 != sha_file(regular_file(root, "round.json"))
    ):
        raise ValueError(
            "the execution freeze differs from its approved Round 2 identity"
        )
    profile = protocol.profile
    proposed, bank, inputs = form_profile(
        Path(protocol.bank_path),
        Path(protocol.blind_path),
        profile.material_sha256,
        profile.blind_sha256,
        profile.evidence_sha256,
        profile.cold,
        profile.warm,
    )
    if purpose == "formal":
        verify_input_witness(Path(protocol.bank_path), profile, inputs)
    r3 = root / "preflight" / R3
    if (
        proposed != profile
        or protocol.client
        != json.loads(regular_file(r3, "verification.json").read_bytes())["client"]
    ):
        raise ValueError("the admitted bank or client binding differs")
    attachments = {
        **inputs,
        "preflight.json": regular_file(r3, "verification.json").read_bytes(),
        **{
            f"control/{name}": regular_file(r3, f"control/{name}").read_bytes()
            for name in CONTROL
        },
    }
    if (
        directory.resolve(strict=True) != directory
        or {p.relative_to(directory).as_posix() for p in directory.rglob("*")}
        != {*attachments, "inputs", "control", "protocol.json"}
        or protocol.attachments
        != {name: checksum(body) for name, body in attachments.items()}
        or any(
            regular_file(directory, name).read_bytes() != body
            for name, body in attachments.items()
        )
    ):
        raise ValueError("the exact frozen inputs or control inventory differs")
    return protocol, bank


def open_run(root: Path, expected: str, ledger: Ledger, *, purpose: Purpose) -> Run:
    if ledger.path != root / "budget.sqlite3":
        raise ValueError("the execution must use its bound ledger")
    if purpose == "rehearsal":
        local_root(root)
        live_path = ROUND2_ROOT / "budget.sqlite3"
        if live_path.exists() and live_path.samefile(ledger.path):
            raise ValueError("rehearsal requires its own inode")
    elif root != ROUND2_ROOT:
        raise ValueError("formal execution requires the singleton Round 2 root")
    _owned_file(ledger.path)
    marker = regular_file(root, "round.json")
    _owned_file(marker)
    if json.loads(marker.read_bytes()) != _binding(ledger.path):
        raise ValueError("the bound ledger inode differs")
    protocol, bank = read_protocol(root, root / "frozen", expected, purpose=purpose)
    if purpose == "formal" and len(protocol.profile.supplements) != 2:
        raise ValueError(
            "formal admission requires the two reviewed differential controls"
        )
    preflight(root, ledger, frozen=True)
    return Run(root, expected, ledger, protocol, bank)


def live_approval(root: Path, expected: str, approval_sha: str) -> Approval:
    path = regular_file(root, "launch-p24/approval.json")
    _owned_file(path)
    if sha_file(path) != approval_sha:
        raise ValueError("a separately supplied approval digest is required")
    approval = Approval.model_validate_json(path.read_bytes())
    if (
        approval.protocol_sha256 != expected
        or not re.fullmatch(
            r"strata-flash-round2-p24-[a-z0-9-]{1,40}\.service", approval.unit
        )
        or approval.bank_review.path != "bank-review.md"
        or approval.entry_review.path != "entry-review.md"
        or approval.bank_review.sha256 == approval.entry_review.sha256
    ):
        raise ValueError("formal activation lacks both reviews for this exact protocol")
    for review in (approval.bank_review, approval.entry_review):
        _owned_file(review.verified(path.parent))
    return approval


def live_balance(run: Run, approval: Approval, balance_sha: str) -> None:
    groups = Path("/proc/self/cgroup").read_text().splitlines()
    if not any(line.endswith("/" + approval.unit) for line in groups):
        raise ValueError(
            "official requests require the reviewed independent user service"
        )
    for trace, _ in preflight_paths(run.root, TOOLCHAINS).values():
        require_inactive_scope(trace.parent, confirm=True)
        require_inactive_scope(trace.parent / "go-check", confirm=True)
    path = regular_file(run.root, "launch-p24/balance.json")
    _owned_file(path)
    if sha_file(path) != balance_sha:
        raise ValueError("the current official balance evidence is required")
    balance = Balance.model_validate_json(path.read_bytes())
    rows = run.ledger.records()
    latest = max(row["finished_ns"] or row["issued_ns"] for row in rows)
    unmetered = sum(row["charge"] for row in rows if row["input_tokens"] is None)
    if (
        balance.protocol_sha256 != run.digest
        or balance.ledger_records_sha256 != checksum(canonical(rows))
        or not latest <= balance.observed_unix_ns <= time.time_ns()
        or balance.available_nano_cny < unmetered + RESERVATION
    ):
        raise ValueError(
            "the CNY balance check must follow the current ledger and cover a reservation"
        )
    archive = run.root / "launch-p24" / "balance-history"
    if archive.resolve() != archive:
        raise ValueError("balance history uses an unexpected alias")
    archive.mkdir(mode=0o700, exist_ok=True)
    saved = archive / (balance_sha + ".json")
    data = (
        canonical(
            {
                "unit": approval.unit,
                "observed_unix_ns": balance.observed_unix_ns,
                "balance_sha256": balance_sha,
                "ledger_records_sha256": balance.ledger_records_sha256,
                "protocol_sha256": run.digest,
                "unmetered_nano_cny": unmetered,
            }
        )
        + b"\n"
    )
    if saved.exists() or saved.is_symlink():
        if regular_file(archive, saved.name).read_bytes() != data:
            raise ValueError("the recorded balance binding differs")
    else:
        write_new(saved, data)


def install_formal(proposal: Path, expected: str, approval_sha: str) -> None:
    from eval.oracle.__main__ import _single_job

    root = ROUND2_ROOT
    with _single_job(root):
        ledger = open_round2()
        live_approval(root, expected, approval_sha)
        if (
            any(
                (root / name).exists() or (root / name).is_symlink()
                for name in ("frozen", "trials", "solve-closed.json")
            )
            or len(ledger.records()) != BASELINE_COUNT
        ):
            raise ValueError("the formal Round 2 state cannot be replaced")
        local_root(proposal)
        admitted, _ = read_protocol(root, proposal, expected, purpose="formal")
        if len(admitted.profile.supplements) != 2:
            raise ValueError(
                "formal installation requires the two reviewed differential controls"
            )
        preflight(root, ledger, frozen=False)
        with TemporaryDirectory(prefix="p24-install-", dir=root) as scratch:
            staging = Path(scratch) / "stage"
            shutil.copytree(proposal, staging)
            read_protocol(root, staging, expected, purpose="formal")
            staging.rename(root / "frozen")
            sync_directory(root)
