"""Fixed private entry for the authorized second Flash round."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

from eval.flash.budget import CAP, POLICY_SHA, Ledger
from eval.flash.preflight import run_preflight, verify_preflight_attempt
from eval.flash.protocol import ROOT as ARCHIVE_ROOT
from eval.oracle.__main__ import _single_job
from eval.oracle.bank import private_root
from eval.pilot.protocol import checksum

ROUND2_ROOT = Path("/nonexistent/strata-archive/flash-round2")
ROUND2_POLICY = checksum(f"strata-flash-round2\0{POLICY_SHA}".encode())


def _check_location() -> None:
    if (
        ROUND2_ROOT.resolve() != ROUND2_ROOT
        or ROUND2_ROOT == ARCHIVE_ROOT
        or ROUND2_ROOT.is_relative_to(ARCHIVE_ROOT)
    ):
        raise ValueError("round two requires its fixed private directory")


def _owned_file(path: Path) -> os.stat_result:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
    ):
        raise ValueError(
            "round two requires owned, private accounting files with one link"
        )
    return info


def _binding(ledger_file: Path) -> dict[str, Any]:
    info = _owned_file(ledger_file)
    return {
        "round": "strata-flash-round2",
        "cap_nano_cny": CAP,
        "ledger_policy": ROUND2_POLICY,
        "device": info.st_dev,
        "inode": info.st_ino,
    }


def initialize_round2() -> None:
    _check_location()
    ROUND2_ROOT.mkdir(mode=0o700, exist_ok=False)
    ledger_file = ROUND2_ROOT / "budget.sqlite3"
    Ledger.initialize(ledger_file, ROUND2_POLICY)
    marker = ROUND2_ROOT / "round.json"
    with os.fdopen(
        os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
    ) as handle:
        json.dump(_binding(ledger_file), handle, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    for directory in (ROUND2_ROOT, ROUND2_ROOT.parent):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def open_round2(*, read_only: bool = True) -> Ledger:
    _check_location()
    root = private_root(ROUND2_ROOT)
    if root.stat().st_uid != os.geteuid():
        raise ValueError("round two requires an owned private root")
    marker = root / "round.json"
    _owned_file(marker)
    ledger_file = root / "budget.sqlite3"
    if json.loads(marker.read_bytes()) != _binding(ledger_file):
        raise ValueError("round two ledger differs from its original binding")
    ledger = Ledger(ledger_file, ROUND2_POLICY, read_only=read_only)
    ledger.records()
    return ledger


def run_round2_preflight(attempt: str) -> None:
    ledger = open_round2(read_only=False)
    with _single_job(ledger.path.parent):
        _owned_file(ledger.path.parent / "balance-start.json")
        run_preflight(ledger.path.parent, attempt, ledger)


def verify_round2_preflight(attempt: str) -> dict[str, Any]:
    ledger = open_round2()
    return verify_preflight_attempt(ledger.path.parent, attempt, ledger)
