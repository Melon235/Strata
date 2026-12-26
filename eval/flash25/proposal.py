"""Freeze identical starts, scoped inputs, runtime, and slot order before dispatch."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import model_validator

from eval.flash.budget import POLICY, POLICY_SHA
from eval.flash.protocol import (
    flash_control,
    rootfs_for,
    runtime_identity,
    verified_sol,
)
from eval.flash24.protocol import canonical, execution, write_new
from eval.flash25.bank import VerifiedBank
from eval.flash25.design import (
    Phase,
    SelectedCase,
    Slot,
    formal_schedule,
    preflight_schedule,
)
from eval.flash25.inputs import ExactScope, InputPair
from eval.flash_supplement.protocol import SLOTS as SEALED_SLOTS
from eval.flash_supplement.protocol import open_run as sealed_supplement
from eval.oracle.bank import (
    Artifact,
    CaseID,
    Digest,
    Toolchain,
    _Record,
    private_root,
    regular_file,
)
from eval.p24_followup.origin import PROTOCOL_SHA as ORIGINAL_SUPPLEMENT
from eval.p24_followup.origin import create_output
from eval.pilot.protocol import checksum
from eval.pilot.runtime import sha_file

Mode = Literal["offline", "official"]
CONTROL = ("canary", "catalog.json", "config.toml", "entry.py")


@dataclass(frozen=True, repr=False)
class SourcePair:
    snapshot: Path
    snapshot_sha256: str
    toolchain: Toolchain
    inputs: InputPair


class CaseInputs(_Record):
    case: CaseID
    snapshot: Artifact
    toolchain: Toolchain
    native: Artifact
    oracle: Artifact
    scope: Artifact


def _check_study_bank(phase: Phase, mode: Mode, materials: str, study: str | None) -> None:
    if mode == "official" and study is None:
        raise ValueError("both official batches must bind the independently verified study bank")
    if phase == "formal" and study is not None and study != materials:
        raise ValueError("the formal input inventory must belong to the bound study bank")


class Protocol(_Record):
    format: Literal["strata-p25-protocol-1"] = "strata-p25-protocol-1"
    mode: Mode
    phase: Phase
    materials_sha256: Digest
    design_sha256: Digest
    selected: tuple[SelectedCase, ...]
    schedule: tuple[Slot, ...]
    runtime: dict[str, Digest]
    client: dict[str, str]
    execution: dict[str, Any]
    cases: tuple[CaseInputs, ...]
    control: tuple[Artifact, ...]
    preflight_clearance: Digest | None
    study_bank_sha256: Digest | None = None

    @model_validator(mode="after")
    def bind_bank(self) -> Self:
        _check_study_bank(self.phase, self.mode, self.materials_sha256, self.study_bank_sha256)
        return self


def runtime_sources() -> dict[str, str]:
    base = Path(__file__).resolve().parents[1]
    files = (
        *sorted((base / "flash25").glob("*.py")),
        base / "flash_supplement/native.py",
        base / "flash24/protocol.py",
        base / "flash24/bank.py",
        base / "pilot/experiment.py",
        base / "pilot/protocol.py",
        base / "p24_followup/scoped_inputs.py",
    )
    return runtime_identity() | {
        path.relative_to(base).as_posix(): sha_file(path) for path in files
    }


def formal_inputs(bank: VerifiedBank) -> dict[str, SourcePair]:
    return {
        key: SourcePair(
            material.case.snapshot.verified(material.root),
            material.case.snapshot.sha256,
            material.case.toolchain,
            material.inputs,
        )
        for key, material in bank.cases.items()
    }


def preflight_inputs() -> tuple[str, dict[str, SourcePair]]:
    run = sealed_supplement(ORIGINAL_SUPPLEMENT, read_only=True)
    cases = {case.id: case for case in run.original.bank.cases}
    by_arm = {(slot.case, slot.arm): slot for slot in SEALED_SLOTS}
    result: dict[str, SourcePair] = {}
    for key in {slot.case for slot in preflight_schedule()}:
        case = cases[key]
        projected = {}
        for arm in ("native", "oracle"):
            item = by_arm[key, arm]
            source = regular_file(run.root / "frozen", item.input_path).read_bytes()
            if checksum(source) != run.protocol.attachments[item.input_path]:
                raise ValueError("historical regression input differs from original bytes")
            projected[arm] = ExactScope(source, case.allowed)
        if not projected["oracle"].original.startswith(projected["native"].original):
            raise ValueError("historical Oracle is not an extension of its native task")
        result[key] = SourcePair(
            case.snapshot.verified(Path(run.original.protocol.bank_path)),
            case.snapshot.sha256,
            case.toolchain,
            InputPair(projected["native"], projected["oracle"]),
        )
    return ORIGINAL_SUPPLEMENT, result


def _copy_archive(root: Path, path: str, source: Path, expected: str) -> Artifact:
    if source.is_symlink() or not source.is_file() or sha_file(source) != expected:
        raise ValueError("the approved source archive was replaced")
    import shutil

    with (root / path).open("xb") as destination, source.open("rb") as original:
        shutil.copyfileobj(original, destination)
    record = Artifact.capture(root, path)
    if record.sha256 != expected:
        raise ValueError("the copied start differs from its verified source")
    return record


def _phase_schedule(phase: Phase, selected: tuple[SelectedCase, ...], preflight: str | None) -> tuple[Slot, ...]:
    if phase == "preflight":
        if selected or preflight is not None:
            raise ValueError("the four regression slots are independent of formal selection")
        return preflight_schedule()
    if preflight is None:
        raise ValueError("formal material must name its independently checked preflight")
    return formal_schedule(selected)


def prepare(
    output: Path,
    *,
    phase: Phase,
    mode: Mode,
    materials_sha: str,
    design_sha: str,
    sources: dict[str, SourcePair],
    selected: tuple[SelectedCase, ...] = (),
    preflight: str | None = None,
    study_bank_sha: str | None = None,
) -> str:
    schedule = _phase_schedule(phase, selected, preflight)
    _check_study_bank(phase, mode, materials_sha, study_bank_sha)
    if set(sources) != {slot.case for slot in schedule}:
        raise ValueError("source inventory differs from the exact phase schedule")
    sol = verified_sol(inputs=False)
    for source in sources.values():
        rootfs_for(source.toolchain.model_dump())
    output = create_output(output)
    flash_control(output / "control")
    controls = tuple(Artifact.capture(output, f"control/{name}") for name in CONTROL)
    (output / "inputs").mkdir(mode=0o700)
    files = []
    for key, source in sorted(sources.items()):
        base = f"inputs/{key}"
        native, oracle = source.inputs.native, source.inputs.oracle
        if (
            native.editable != oracle.editable or not oracle.prompt.startswith(native.prompt)
            or oracle.prompt == native.prompt
        ):
            raise ValueError("two arms must share exactly the native task and scope")
        paths = [f"{base}-{suffix}" for suffix in ("native.md", "oracle.md", "scope.txt")]
        for name, raw in zip(paths, (native.prompt, oracle.prompt, native.scope), strict=True):
            write_new(output / name, raw)
        prompt, evidence, scope = (Artifact.capture(output, name) for name in paths)
        snapshot = _copy_archive(output, f"{base}-start.tar.gz", source.snapshot, source.snapshot_sha256)
        files.append(CaseInputs(
            case=key, snapshot=snapshot, toolchain=source.toolchain,
            native=prompt, oracle=evidence, scope=scope,
        ))
    record = Protocol(
        phase=phase, mode=mode, materials_sha256=materials_sha, design_sha256=design_sha,
        selected=selected, schedule=schedule, runtime=runtime_sources(),
        client=sol["client"], execution=execution(), cases=tuple(files),
        control=controls, preflight_clearance=preflight, study_bank_sha256=study_bank_sha,
    )
    payload = canonical(record.model_dump(mode="json")) + b"\n"
    write_new(output / "protocol.json", payload)
    checked = checksum(payload)
    read(output, checked)
    return checked


def read(root: Path, expected: str) -> Protocol:
    root = private_root(root)
    raw = regular_file(root, "protocol.json").read_bytes()
    if checksum(raw) != expected:
        raise ValueError("protocol bytes differ from their approved checksum")
    record = Protocol.model_validate_json(raw)
    official = verified_sol(inputs=False)
    if (
        record.schedule != _phase_schedule(record.phase, record.selected, record.preflight_clearance)
        or record.runtime != runtime_sources()
        or record.client != official["client"]
        or record.execution != execution()
        or record.execution["budget"] != POLICY
        or record.execution["policy_sha256"] != POLICY_SHA
    ):
        raise ValueError("runtime, pricing, or fixed schedule differs")
    if tuple(case.case for case in record.cases) != tuple(sorted({s.case for s in record.schedule})):
        raise ValueError("case inventory and verified schedule differ")
    if tuple(x.path for x in record.control) != tuple(f"control/{name}" for name in CONTROL):
        raise ValueError("unexpected native control inventory")
    for asset in record.control:
        asset.verified(root)
    for case in record.cases:
        rootfs_for(case.toolchain.model_dump())
        case.snapshot.verified(root)
        scope = case.scope.verified(root).read_bytes()
        native = case.native.verified(root).read_bytes()
        oracle = case.oracle.verified(root).read_bytes()
        if not scope or native.count(scope) != 1 or not native.startswith(scope) or oracle.count(scope) != 1:
            raise ValueError("the visible file scope is missing, duplicated, or displaced")
        if not oracle.startswith(native) or native == oracle:
            raise ValueError("Oracle has changed the native task bytes")
    all_files = {
        "protocol.json",
        *(asset.path for asset in record.control),
        *(item.path for case in record.cases for item in (
            case.snapshot, case.native, case.oracle, case.scope,
        )),
    }
    all_entries = all_files | {"inputs", "control"}
    if {path.relative_to(root).as_posix() for path in root.rglob("*")} != all_entries:
        raise ValueError("the frozen launch directory contains an unexpected attachment")
    return record
