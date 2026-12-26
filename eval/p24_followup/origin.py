"""Read the sealed observation without opening a writer or a model client."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from eval.flash.round2 import ROUND2_ROOT
from eval.flash24.protocol import canonical
from eval.flash_supplement.ledger import SLOTS
from eval.flash_supplement.protocol import Run, open_run
from eval.flash_supplement.runner import audit, read_closure
from eval.oracle.bank import private_root, regular_file
from eval.pilot.protocol import checksum
from eval.pilot.runtime import sha_file

PROTOCOL_SHA = "9360125462e63392ac9eb3dcda7b66ffa8c9228090373ada638469910128a007"
SCORE_SHA = "804f81b75c5240f6a810a5270ba9a9632320b761ff029f18121c078beda7e6a2"
LEDGER_SHA = "f475284ba9c41cdac30f2b83fddf2651059528679b2f38f2137f5826e19d5e4d"
REPOSITORY = Path(__file__).resolve().parents[2]


def sealed_run() -> tuple[Run, dict[str, Any]]:
    run = open_run(PROTOCOL_SHA, read_only=True)
    closure = read_closure(run)
    if (
        closure is None
        or closure["reason"] != "complete"
        or closure["started"] != [slot.slug for slot in SLOTS]
        or sha_file(run.ledger.path) != LEDGER_SHA
    ):
        raise ValueError("the follow-up requires the sealed fifteen-slot observation")
    score = regular_file(run.root, "score-complete.json").read_bytes()
    if checksum(score) != SCORE_SHA:
        raise ValueError("the sealed score digest differs")
    report = audit(run)
    if canonical(report) + b"\n" != score:
        raise ValueError("the independent audit differs from the sealed score")
    return run, report


def private_output(path: Path) -> Path:
    root = path.resolve()
    if root != path or any(
        root.is_relative_to(protected) or protected.is_relative_to(root)
        for protected in (ROUND2_ROOT, REPOSITORY)
    ):
        raise ValueError(
            "use an absolute private directory outside the repository and live round"
        )
    return root


def create_output(path: Path) -> Path:
    root = private_output(path)
    root.mkdir(mode=0o700)
    return root


def open_output(path: Path) -> Path:
    root = private_root(private_output(path))
    if root.stat().st_uid != os.geteuid():
        raise ValueError("the follow-up directory must be owned by the current user")
    return root
