"""A single immutable P2.5 accounting binding, shared by both batches."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from eval.flash.budget import CAP, POLICY_SHA, Ledger
from eval.flash24.protocol import canonical, sync_directory
from eval.oracle.bank import private_root
from eval.pilot.protocol import checksum

Mode = Literal["offline", "official"]
LIVE_ROOT = Path("/nonexistent/strata-archive/p25-round")
LEDGER_POLICY = checksum(f"strata-p25-one-round\0{POLICY_SHA}".encode())
LEDGER_FILE = "budget.sqlite3"
LOCK_FILE = ".round.lock"
BINDING_FILE = "round.json"


def _directory(root: Path, mode: Mode) -> Path:
    if root != root.resolve() or root == Path("/tmp"):
        raise ValueError("the round needs an absolute, unaliased directory")
    if not (
        root == LIVE_ROOT if mode == "official" else root.is_relative_to(Path("/tmp"))
    ):
        raise ValueError("official and offline round roots are disjoint")
    return root


def _file_identity(path: Path) -> dict[str, int]:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
    ):
        raise ValueError("round accounting requires private, owned, single-link files")
    return {"device": info.st_dev, "inode": info.st_ino}


def write_private(path: Path, payload: bytes) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())


def _binding(root: Path, mode: Mode) -> dict[str, object]:
    root = private_root(_directory(root, mode))
    directory = root.stat()
    if directory.st_uid != os.geteuid():
        raise ValueError("round directory is not owned by the current process user")
    return {
        "format": "strata-p25-round-1",
        "mode": mode,
        "root_device": directory.st_dev,
        "root_inode": directory.st_ino,
        "ledger": _file_identity(root / LEDGER_FILE),
        "lock": _file_identity(root / LOCK_FILE),
        "ledger_policy": LEDGER_POLICY,
        "cap_nano_cny": CAP,
    }


def initialize(root: Path, *, mode: Mode = "offline") -> str:
    root = _directory(root, mode)
    if mode == "official":
        raise ValueError("official initialization belongs to the approved installation")
    return _initialize(root, mode)


def _initialize(root: Path, mode: Mode) -> str:
    root.mkdir(mode=0o700)
    Ledger.initialize(root / LEDGER_FILE, LEDGER_POLICY)
    fd = os.open(root / LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    binding = _binding(root, mode)
    write_private(root / BINDING_FILE, canonical(binding) + b"\n")
    sync_directory(root)
    sync_directory(root.parent)
    return checksum(canonical(binding))


def verify_binding(root: Path, mode: Mode, expected: str) -> None:
    path = root / BINDING_FILE
    _file_identity(path)
    original = json.loads(path.read_bytes())
    if original != _binding(root, mode) or checksum(canonical(original)) != expected:
        raise ValueError("the round or its original ledger and global lock were replaced")


class BoundLedger(Ledger):
    """Recheck the root and file binding before entering any ledger operation."""

    def __init__(self, root: Path, mode: Mode, binding: str, *, read_only: bool) -> None:
        super().__init__(root / LEDGER_FILE, LEDGER_POLICY, read_only=read_only)
        self.root = root
        self.mode = mode
        self.binding = binding

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        verify_binding(self.root, self.mode, self.binding)
        with super()._connect() as connection:
            yield connection


@contextmanager
def locked_round(root: Path, mode: Mode, identity: str) -> Iterator[BoundLedger]:
    verify_binding(root, mode, identity)
    lock = os.open(root / LOCK_FILE, os.O_RDWR | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        info = os.fstat(lock)
        if _file_identity(root / LOCK_FILE) != {"device": info.st_dev, "inode": info.st_ino}:
            raise ValueError("the global lock was exchanged during acquisition")
        verify_binding(root, mode, identity)
        ledger = BoundLedger(root, mode, identity, read_only=False)
        ledger.records()
        yield ledger
    finally:
        os.close(lock)
