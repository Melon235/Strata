"""Freeze a separate supplement and independently authenticate its historical boundary."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

from eval.flash.budget import RESERVATION, Ledger
from eval.flash.evidence import preflight_paths
from eval.flash.round2 import ROUND2_ROOT, _binding, _owned_file, open_round2
from eval.flash.runner import require_inactive_scope
from eval.flash24 import protocol as prior
from eval.flash24 import runner as prior_runner
from eval.flash24.bank import Materials
from eval.flash_supplement.ledger import (
    BASE_COUNT,
    BASE_SHA,
    BASE_UPPER,
    NAMESPACE,
    SLOTS,
    SupplementLedger,
)
from eval.oracle.__main__ import _single_job
from eval.oracle.bank import Digest, private_root, regular_file
from eval.pilot.protocol import checksum
from eval.pilot.runtime import sha_file

FOLDER = "supplement-p24-v1"
SOLVE_CLOSED = "solve-closed.json"
CLOSE_INTENT = "solve-close-intent.json"
ORIGINAL_PROTOCOL = "9a828b7fed7e43153913d4dc89495ce9a6d38b75baa89089d2cd9b297fa8d0e3"
ORIGINAL_APPROVAL = "d57ffa80d7fb85b76ca56698fdb422f62fdd42bade599bd24c7648e6a9d231af"
OLD_FILES = {
    "solve-closed.json": "1e9f2acdd9824a29fc2000add553242cc3227536ced0579888a936dfcb31df47",
    "score-complete.json": "2a5582cd6a35badf7281d07aa5ba7505ee857d30b8f4d3acbfafcab101a7cf43",
    "service/p24-formal-r1/SHA256SUMS": "7857d4e375849dd5cd2e916e28da6d504d726db87def18c4414f85141ee8e85a",
    "service/p24-formal-r1/ledger-after.sqlite3": "d033d8d1dc05020e82bfac6200fb0ec8c18ebb5418de48279f2e8512a121558c",
}
_SNAPSHOT = "service/p24-formal-r1/ledger-after.sqlite3"
_UNIT = re.compile(r"strata-flash-round2-p24-supplement-[a-z0-9-]{1,40}\.service")


class Protocol(prior._Record):
    format: Literal["strata-p24-supplement-1"]
    original: dict[str, Any]
    entry_sources: dict[str, Digest]
    budget: dict[str, Any]
    schedule: tuple[dict[str, Any], ...]
    attachments: dict[str, Digest]


@dataclass(frozen=True)
class Original:
    root: Path
    protocol: prior.Protocol
    bank: Materials
    report: dict[str, Any]
    identity: dict[str, Any]


@dataclass(frozen=True)
class Run:
    original: Original
    ledger: SupplementLedger
    digest: str
    protocol: Protocol

    @property
    def root(self) -> Path:
        return self.original.root / FOLDER

    def judge_view(self) -> prior.Run:
        # The judge uses its unchanged v3 profile and historical entry SHA.
        return prior.Run(
            self.root,
            self.digest,
            self.ledger,
            self.original.protocol,
            self.original.bank,
        )


def entry_sources() -> dict[str, str]:
    directory = Path(__file__).resolve().parent
    return {source.name: sha_file(source) for source in sorted(directory.glob("*.py"))}


def budget() -> dict[str, Any]:
    return {
        "base_rows": BASE_COUNT,
        "base_records_sha256": BASE_SHA,
        "base_upper_nano_cny": BASE_UPPER,
        "namespace": NAMESPACE,
        "execution": prior.execution(),
    }


def _owned_private(path: Path) -> Path:
    root = private_root(path)
    if root != path or root.stat().st_uid != os.geteuid():
        raise ValueError(
            "supplement directories require their original path and current owner"
        )
    return root


def verify_original(root: Path, ledger: SupplementLedger) -> Original:
    _owned_private(root)
    if ledger.path != root / "budget.sqlite3":
        raise ValueError("the supplement requires the original bound ledger")
    marker = regular_file(root, "round.json")
    _owned_file(marker)
    if json.loads(marker.read_bytes()) != _binding(ledger.path):
        raise ValueError("the original ledger binding differs")
    live = ledger.raw_records()
    for name, wanted in OLD_FILES.items():
        if sha_file(regular_file(root, name)) != wanted:
            raise ValueError(
                "the archived P2.4 evidence differs from the sealed origin"
            )
    snapshot_path = regular_file(root, _SNAPSHOT)
    info = snapshot_path.stat()
    if (
        stat.S_IMODE(info.st_mode) != 0o400
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
    ):
        raise ValueError("the original checkpoint must be an owned read-only file")
    snapshot = Ledger(snapshot_path, ledger.policy, read_only=True)
    if (
        snapshot.records() != live[:BASE_COUNT]
        or snapshot.totals()["total"]["upper_nano"] != BASE_UPPER
    ):
        raise ValueError(
            "the archived checkpoint differs from the original ledger prefix"
        )
    prior.live_approval(root, ORIGINAL_PROTOCOL, ORIGINAL_APPROVAL)
    protocol, bank = prior.read_protocol(
        root, root / "frozen", ORIGINAL_PROTOCOL, purpose="formal"
    )
    if len(protocol.profile.supplements) != 2:
        raise ValueError("the supplement requires the independently reviewed v3 bank")
    prior.preflight(root, snapshot, frozen=True)
    # Audit with the exact historical records. The live reader still independently
    # validates the original inode and matches each of those records above.
    archived = prior_runner.audit(
        prior.Run(root, ORIGINAL_PROTOCOL, snapshot, protocol, bank)
    )
    original = prior.SLOTS[0]
    if (
        archived["closed"]["started"] != [original.slug]
        or archived["closed"]["reason"] != "request_contract"
        or archived["trials"][0]["status"] != "tool_or_environment_error"
        or any(row["status"] != "missing" for row in archived["trials"][1:])
        or archived["decision"]["preregistered_threshold_met"] is not False
    ):
        raise ValueError(
            "the original solver did not leave exactly slots 02 through 16 unused"
        )
    identity = {
        "protocol_sha256": ORIGINAL_PROTOCOL,
        "approval_sha256": ORIGINAL_APPROVAL,
        "archive": OLD_FILES,
        "round_binding_sha256": sha_file(marker),
    }
    return Original(root, protocol, bank, archived, identity)


def _expected(origin: Original) -> Protocol:
    return Protocol(
        format="strata-p24-supplement-1",
        original=origin.identity,
        entry_sources=entry_sources(),
        budget=budget(),
        schedule=tuple(asdict(slot) for slot in SLOTS),
        attachments=origin.protocol.attachments,
    )


def _attachment(origin: Original, name: str) -> bytes:
    source = regular_file(origin.root / "frozen", name)
    content = source.read_bytes()
    if checksum(content) != origin.protocol.attachments[name]:
        raise ValueError("the authorized original attachment differs")
    return content


def propose(origin: Original, ledger: SupplementLedger, output: Path) -> str:
    prior.local_root(output.parent)
    if output.resolve() != output or output.exists() or output.is_symlink():
        raise ValueError(
            "choose a fresh proposal path under the private temporary parent"
        )
    if len(ledger.raw_records()) != BASE_COUNT:
        raise ValueError("proposals require the unused continuation boundary")
    protocol = _expected(origin)
    body = prior.canonical(protocol.model_dump(mode="json")) + b"\n"
    with TemporaryDirectory(
        prefix="p24-supplement-propose-", dir=output.parent
    ) as scratch:
        staging = Path(scratch) / "stage"
        staging.mkdir(mode=0o700)
        for name in sorted(protocol.attachments):
            file = staging / name
            file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            prior.write_new(file, _attachment(origin, name))
        prior.write_new(staging / "protocol.json", body)
        staging.rename(output)
        prior.sync_directory(output.parent)
    return checksum(body)


def read_protocol(origin: Original, directory: Path, expected: str) -> Protocol:
    body = regular_file(directory, "protocol.json").read_bytes()
    if checksum(body) != expected:
        raise ValueError(
            "the supplement differs from the independently approved digest"
        )
    protocol = Protocol.model_validate_json(body)
    if protocol != _expected(origin) or directory.resolve(strict=True) != directory:
        raise ValueError(
            "the schedule, sources or original binding differ from the frozen supplement"
        )
    paths = {"protocol.json", "inputs", "control", *protocol.attachments}
    if {p.relative_to(directory).as_posix() for p in directory.rglob("*")} != paths:
        raise ValueError(
            "supplement attachments differ from the authorized original inventory"
        )
    for name in protocol.attachments:
        if regular_file(directory, name).read_bytes() != _attachment(origin, name):
            raise ValueError(
                "the supplement input or control bytes differ from the original"
            )
    return protocol


def approval(side: Path, expected: str, digest: str) -> prior.Approval:
    _owned_private(side)
    path = regular_file(side, "launch/approval.json")
    _owned_file(path)
    if sha_file(path) != digest:
        raise ValueError(
            "the supplement requires a new separately supplied approval digest"
        )
    record = prior.Approval.model_validate_json(path.read_bytes())
    if (
        record.protocol_sha256 != expected
        or _UNIT.fullmatch(record.unit) is None
        or record.bank_review.path != "bank-review.md"
        or record.entry_review.path != "entry-review.md"
        or record.bank_review.sha256 == record.entry_review.sha256
    ):
        raise ValueError(
            "both reviews and the independent supplemental service must be bound"
        )
    for attachment in (record.bank_review, record.entry_review):
        _owned_file(attachment.verified(path.parent))
    return record


def install(proposal: Path, expected: str, approval_sha: str) -> None:
    with _single_job(private_root(ROUND2_ROOT)):
        ledger = SupplementLedger(open_round2())
        origin = verify_original(ROUND2_ROOT, ledger)
        side = _owned_private(origin.root / FOLDER)
        approval(side, expected, approval_sha)
        if len(ledger.raw_records()) != BASE_COUNT or any(
            (side / name).exists() or (side / name).is_symlink()
            for name in (
                "frozen",
                "trials",
                SOLVE_CLOSED,
                CLOSE_INTENT,
                "judge-bank",
                "score-complete.json",
            )
        ):
            raise ValueError(
                "the supplement cannot be replaced or installed over started work"
            )
        read_protocol(origin, prior.local_root(proposal), expected)
        with TemporaryDirectory(prefix="p24-supplement-install-", dir=side) as scratch:
            staging = Path(scratch) / "stage"
            shutil.copytree(proposal, staging)
            read_protocol(origin, staging, expected)
            staging.rename(side / "frozen")
            prior.sync_directory(side)


def open_run(expected: str, *, read_only: bool = True) -> Run:
    ledger = SupplementLedger(open_round2(read_only=read_only))
    origin = verify_original(ROUND2_ROOT, ledger)
    side = _owned_private(origin.root / FOLDER)
    return Run(
        origin, ledger, expected, read_protocol(origin, side / "frozen", expected)
    )


def live_balance(run: Run, accepted: prior.Approval, digest: str) -> None:
    groups = Path("/proc/self/cgroup").read_text().splitlines()
    if not any(line.endswith("/" + accepted.unit) for line in groups):
        raise ValueError(
            "supplemental dispatch requires the approved independent service"
        )
    original = prior.live_approval(
        run.original.root, ORIGINAL_PROTOCOL, ORIGINAL_APPROVAL
    )
    status = subprocess.run(
        [
            "systemctl",
            "--user",
            "show",
            original.unit,
            "--property=ActiveState",
            "--value",
        ],
        capture_output=True,
        check=True,
        timeout=5,
    )
    if status.stdout.strip() not in {b"inactive", b"failed"}:
        raise ValueError("the original formal service has not stopped")
    require_inactive_scope(
        run.original.root / "trials" / prior.SLOTS[0].slug, confirm=True
    )
    for path, _ in preflight_paths(run.original.root, prior.TOOLCHAINS).values():
        require_inactive_scope(path.parent, confirm=True)
        require_inactive_scope(path.parent / "go-check", confirm=True)
    path = regular_file(run.root, "launch/balance.json")
    _owned_file(path)
    if sha_file(path) != digest:
        raise ValueError(
            "a current, separately supplied official balance proof is required"
        )
    balance = prior.Balance.model_validate_json(path.read_bytes())
    rows = run.ledger.raw_records()
    rows_sha = checksum(prior.canonical(rows))
    minimum = RESERVATION + sum(
        row["charge"] for row in rows if row["input_tokens"] is None
    )
    latest = max(row["finished_ns"] or row["issued_ns"] for row in rows)
    if (
        balance.protocol_sha256 != run.digest
        or balance.ledger_records_sha256 != rows_sha
        or not latest <= balance.observed_unix_ns <= time.time_ns()
        or balance.available_nano_cny < minimum
    ):
        raise ValueError(
            "the balance proof must follow the entire current ledger and cover another reservation"
        )
    history = run.root / "launch" / "balance-history"
    if history.resolve() != history:
        raise ValueError("balance history cannot use an alias")
    history.mkdir(mode=0o700, exist_ok=True)
    evidence = history / (digest + ".json")
    receipt = (
        prior.canonical(
            {
                "balance_sha256": digest,
                "ledger_records_sha256": rows_sha,
                "protocol_sha256": run.digest,
                "unit": accepted.unit,
                "observed_unix_ns": balance.observed_unix_ns,
            }
        )
        + b"\n"
    )
    if evidence.exists() or evidence.is_symlink():
        if regular_file(history, evidence.name).read_bytes() != receipt:
            raise ValueError("the balance history differs from its original proof")
    else:
        prior.write_new(evidence, receipt)
