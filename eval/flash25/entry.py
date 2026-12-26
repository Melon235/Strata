"""Two separately approved installations with one bound accounting file."""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Self

from pydantic import model_validator

from eval.flash.budget import RESERVATION
from eval.flash.provider import OfficialResponses
from eval.flash24.protocol import Balance, sync_directory, write_record
from eval.flash25.design import Phase
from eval.flash25.execute import solve
from eval.flash25.journal import Batch, digest, require_preflight_prefix, state
from eval.flash25.proposal import Protocol, read
from eval.flash25.round import (
    BINDING_FILE,
    LIVE_ROOT,
    BoundLedger,
    Mode,
    _file_identity,
    _initialize,
    locked_round,
    write_private,
)
from eval.oracle.bank import Artifact, Digest, _Record, private_root, regular_file
from eval.pilot.protocol import checksum


class Approval(_Record):
    phase: Phase
    protocol_sha256: Digest
    unit: str
    bank_review: Artifact
    entry_review: Artifact
    preflight_review: Artifact | None = None

    @model_validator(mode="after")
    def verify_fields(self) -> Self:
        if re.fullmatch(
            rf"strata-p25-{self.phase}-[a-z0-9-]{{1,36}}\.service", self.unit
        ) is None:
            raise ValueError("each batch requires an independent reviewed user service")
        if (self.bank_review.path, self.entry_review.path) != ("bank-review.md", "entry-review.md"):
            raise ValueError("the bank and runner must have separate reviews")
        if self.bank_review.sha256 == self.entry_review.sha256:
            raise ValueError("the two reviews cannot be the same attachment")
        if (self.preflight_review is None) != (self.phase == "preflight") or (
            self.preflight_review is not None and self.preflight_review.path != "preflight-review.md"
        ):
            raise ValueError("only formal installation requires the preflight review attachment")
        return self

    def attachments(self) -> tuple[Artifact, ...]:
        required = (self.bank_review, self.entry_review)
        return required if self.preflight_review is None else (*required, self.preflight_review)


def checked_approval(directory: Path, phase: Phase, expected: str, approval_sha: str) -> Approval:
    root = private_root(directory)
    path = regular_file(root, "approval.json")
    _file_identity(path)
    payload = path.read_bytes()
    if checksum(payload) != approval_sha:
        raise ValueError("installation requires an independently supplied approval digest")
    approved = Approval.model_validate_json(payload)
    if approved.phase != phase or approved.protocol_sha256 != expected:
        raise ValueError("approval is for another phase or input protocol")
    for item in approved.attachments():
        _file_identity(item.verified(root))
    return approved


def _stage(
    round_root: Path, ledger: BoundLedger, proposal: Path, expected: str, protocol: Protocol,
    approval: Path | None,
) -> None:
    actual = round_root / protocol.phase
    partial = actual.with_name(actual.name + ".incoming")
    if actual.exists() or actual.is_symlink():
        raise FileExistsError("a phase can only be installed once")
    if protocol.phase == "formal":
        assert protocol.preflight_clearance is not None
        batch = Batch(actual, protocol, expected, ledger)
        require_preflight_prefix(batch, state(batch), protocol.preflight_clearance)
    partial.mkdir(mode=0o700)
    try:
        shutil.copytree(proposal, partial / "frozen")
        if read(partial / "frozen", expected) != protocol:
            raise ValueError("installed contents differ from the verified proposal")
        if approval is not None:
            launch = partial / "launch"
            launch.mkdir(mode=0o700)
            original = regular_file(approval, "approval.json")
            reviewed = Approval.model_validate_json(original.read_bytes())
            write_private(launch / "approval.json", original.read_bytes())
            for item in reviewed.attachments():
                write_private(launch / item.path, item.verified(approval).read_bytes())
        write_record(partial / "installed.json", {
            "protocol_sha256": expected, "phase": protocol.phase, "identity": ledger.binding,
        })
        partial.rename(actual)
        sync_directory(round_root)
    except BaseException:
        shutil.rmtree(partial)
        raise


def install_offline(root: Path, identity: str, proposal: Path, protocol_sha: str) -> None:
    protocol = read(proposal, protocol_sha)
    if protocol.mode != "offline":
        raise ValueError("an offline installation cannot dispatch a live proposal")
    with locked_round(root, "offline", identity) as ledger:
        _stage(root, ledger, proposal, protocol_sha, protocol, None)


def install_official(
    proposal: Path, protocol_sha: str, approval: Path, approval_sha: str, *, identity: str | None,
) -> str:
    protocol = read(proposal, protocol_sha)
    if protocol.mode != "official":
        raise ValueError("rehearsal proposals are ineligible for official deployment")
    checked_approval(approval, protocol.phase, protocol_sha, approval_sha)
    if protocol.phase == "preflight":
        if identity is not None:
            raise ValueError("preflight only installs onto a never-initialized round")
        identity = _initialize(LIVE_ROOT, "official")
    if identity is None:
        raise ValueError("formal installation requires the exact existing round identity")
    with locked_round(LIVE_ROOT, "official", identity) as ledger:
        _stage(LIVE_ROOT, ledger, proposal, protocol_sha, protocol, approval)
    return identity


def opened(
    root: Path, mode: Mode, identity: str, phase: Phase, expected: str, *, read_only: bool = True,
) -> Batch:
    stage = root / phase
    if private_root(stage) != stage:
        raise ValueError("installed phase path is aliased")
    ledger = BoundLedger(root, mode, identity, read_only=read_only)
    ledger.records()
    protocol = read(stage / "frozen", expected)
    installed = json.loads(regular_file(stage, "installed.json").read_bytes())
    if (
        protocol.mode != mode or protocol.phase != phase
        or installed != {"protocol_sha256": expected, "phase": phase, "identity": identity}
    ):
        raise ValueError("installed phase is not part of the unique signed round")
    return Batch(stage, protocol, expected, ledger)


def _approved_balance(batch: Batch, approved: Approval, balance_path: Path, expected: str) -> None:
    lines = Path("/proc/self/cgroup").read_text().splitlines()
    if not any(item.endswith("/" + approved.unit) for item in lines):
        raise ValueError("official dispatch requires the exact authorized independent service")
    _file_identity(balance_path)
    raw = balance_path.read_bytes()
    if checksum(raw) != expected:
        raise ValueError("an independently supplied current balance digest is required")
    balance = Balance.model_validate_json(raw)
    rows = batch.ledger.records()
    latest = max(
        (row["finished_ns"] or row["issued_ns"] for row in rows),
        default=(batch.root.parent / BINDING_FILE).stat().st_mtime_ns,
    )
    unmetered = sum(row["charge"] for row in rows if row["input_tokens"] is None)
    if (
        balance.protocol_sha256 != batch.protocol_sha
        or balance.ledger_records_sha256 != digest(rows)
        or not latest <= balance.observed_unix_ns <= time.time_ns()
        or balance.available_nano_cny < unmetered + RESERVATION
    ):
        raise ValueError("official balance proof is stale, insufficient, or for a different charge history")


def run_official(
    phase: Phase, identity: str, protocol_sha: str, approval_sha: str, balance_sha: str,
    *, resume: str | None = None,
):
    with locked_round(LIVE_ROOT, "official", identity):
        batch = opened(LIVE_ROOT, "official", identity, phase, protocol_sha, read_only=False)
        vetted = checked_approval(batch.root / "launch", phase, protocol_sha, approval_sha)
        balance = batch.root / "launch" / "balance.json"
        credentials = Path(os.path.expanduser("~/.dsh/.credentials.yaml"))
        return solve(
            batch,
            lambda _slot: OfficialResponses(credentials),
            authorize=lambda: _approved_balance(batch, vetted, balance, balance_sha),
            resume=resume,
        )
