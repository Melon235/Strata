"""Bind an offline run to its inputs and recompute its verdicts from Go evidence."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from eval.oracle.bank import Artifact, Bank, Case, CaseID, Digest, _Record, regular_file
from eval.oracle.judge import GroupResult, TestRunEvidence

CalibrationVariant = Literal["baseline", "wrong", "reference", "upstream"]
Variant = Literal["baseline", "wrong", "reference", "upstream", "candidate"]
CALIBRATION = {
    "baseline": "contract_failure",
    "wrong": "contract_failure",
    "reference": "passed",
    "upstream": "contract_failure",
}
_EMPTY_PATCH = hashlib.sha256(b"").hexdigest()


@dataclass(frozen=True)
class Verdict:
    status: str
    public: GroupResult | None = None
    hidden: GroupResult | None = None


def test_verdict(public: GroupResult, hidden: GroupResult | None = None) -> Verdict:
    if public.status != "passed":
        status = "public_failure" if public.status == "failed" else public.status
        return Verdict(status, public)
    if hidden is None:
        raise ValueError("passing public tests require hidden test evidence")
    status = "contract_failure" if hidden.status == "failed" else hidden.status
    return Verdict(status, public, hidden)


def matches_calibration(verdict: Verdict, variant: str) -> bool:
    hidden = verdict.hidden
    return (
        verdict.status == CALIBRATION[variant]
        and hidden is not None
        and hidden.completed == hidden.executed == hidden.expected > 0
        and hidden.skipped == 0
        and (
            variant == "reference"
            or (hidden.reason == "test_failure" and hidden.failed_leaves > 0)
        )
    )


def judge_version() -> str:
    checksum = hashlib.sha256()
    for source in sorted(Path(__file__).resolve().parent.glob("*.py")):
        checksum.update(source.name.encode() + b"\0")
        checksum.update(hashlib.sha256(source.read_bytes()).digest())
    return checksum.hexdigest()


class TrialKey(_Record):
    case: CaseID
    ordinal: Annotated[int, Field(ge=1)]
    variant: Variant

    @property
    def directory(self) -> str:
        return f"{self.case}-{self.ordinal}-{self.variant}"


class RunPlan(_Record):
    kind: Literal["calibrate", "judge"]
    case: CaseID | None = None
    variant: CalibrationVariant | None = None
    cold: bool = False

    def trials(self, bank: Bank) -> tuple[TrialKey, ...]:
        if self.kind == "judge" and (
            self.case is None or self.variant is not None or self.cold
        ):
            raise ValueError("candidate runs require exactly one case")
        trials = []
        for case in bank.cases:
            if self.case is not None and self.case != case.id:
                continue
            variants: tuple[Variant, ...] = ("candidate",)
            if self.kind == "calibrate":
                variants = ("baseline", "wrong", "reference", "reference")
                if case.category == "C":
                    variants += ("upstream",)
            for ordinal, variant in enumerate(variants, 1):
                if self.variant is None or self.variant == variant:
                    trials.append(
                        TrialKey(case=case.id, ordinal=ordinal, variant=variant)
                    )
        if not trials:
            raise ValueError("empty run plan")
        return tuple(trials)


class Trial(_Record):
    key: TrialKey
    patch: Artifact | None
    public: Artifact | None
    hidden: Artifact | None
    diagnostic: Artifact | None
    verdict: Verdict


class Receipt(_Record):
    version: Literal[2] = 2
    judge_version: Digest
    manifest: Artifact
    plan: RunPlan
    trials: tuple[Trial, ...]


def seal_receipt(
    root: Path, manifest: bytes, plan: RunPlan, trials: list[Trial]
) -> str:
    (root / "bank.json").write_bytes(manifest)
    receipt = Receipt(
        judge_version=judge_version(),
        manifest=Artifact.capture(root, "bank.json"),
        plan=plan,
        trials=tuple(trials),
    )
    payload = receipt.model_dump_json().encode() + b"\n"
    with (root / "receipt.json").open("xb") as handle:
        handle.write(payload)
    return hashlib.sha256(payload).hexdigest()


def capture_trial(root: Path, key: TrialKey, verdict: Verdict) -> Trial:
    def present(name: str) -> Artifact | None:
        return Artifact.capture(root, name) if (root / name).is_file() else None

    return Trial(
        key=key,
        patch=present("patch.diff"),
        public=present("public.run.json"),
        hidden=present("hidden.run.json"),
        diagnostic=present("patch.txt") or present("infrastructure.txt"),
        verdict=verdict,
    )


def _read_stage(
    root: Path,
    case: Case,
    artifact: Artifact | None,
    stage: Literal["public", "hidden"],
) -> GroupResult | None:
    if artifact is None:
        return None
    if artifact.path != f"{stage}.run.json":
        raise ValueError("unexpected test execution record path")
    evidence = TestRunEvidence.model_validate_json(artifact.verified(root).read_bytes())
    group = case.public if stage == "public" else case.hidden
    return evidence.recompute(root, stage, group, case.toolchain)


def _recompute_trial(root: Path, case: Case, trial: Trial) -> Verdict:
    patch = trial.patch
    if patch is not None:
        if patch.path != "patch.diff":
            raise ValueError("unexpected patch attachment path")
        patch.verified(root)
    if trial.key.variant != "candidate":
        fixed = {
            "reference": case.reference_patch.sha256,
            "wrong": case.wrong_patch.sha256,
        }
        if patch is None or patch.sha256 != fixed.get(trial.key.variant, _EMPTY_PATCH):
            raise ValueError("wrong patch for calibration trial")
    public = _read_stage(root, case, trial.public, "public")
    hidden = _read_stage(root, case, trial.hidden, "hidden")
    if hidden is not None and (public is None or public.status != "passed"):
        raise ValueError("hidden tests require passing public evidence")
    if trial.diagnostic is not None:
        trial.diagnostic.verified(root)
        if trial.diagnostic.path == "patch.txt" and public is None:
            return Verdict("patch_rejected")
        if trial.diagnostic.path == "infrastructure.txt" and patch is not None:
            return Verdict("infrastructure_error")
        raise ValueError("unexpected diagnostic for trial")
    if patch is None or public is None:
        raise ValueError("missing patch or public evidence")
    return test_verdict(public, hidden)


def audit_receipt(root: Path, receipt_id: str, checksum: str | None = None) -> Receipt:
    if not re.fullmatch(r"[a-f0-9]{32}", receipt_id):
        raise ValueError("invalid receipt identifier")
    directory = root / "results" / receipt_id
    payload = regular_file(root, f"results/{receipt_id}/receipt.json").read_bytes()
    if checksum is not None and hashlib.sha256(payload).hexdigest() != checksum:
        raise ValueError("receipt digest does not match")
    receipt = Receipt.model_validate_json(payload)
    if receipt.judge_version != judge_version() or receipt.manifest.path != "bank.json":
        raise ValueError("receipt requires its original judge version and manifest")
    bank = Bank.model_validate_json(receipt.manifest.verified(directory).read_bytes())
    expected = receipt.plan.trials(bank)
    if tuple(trial.key for trial in receipt.trials) != expected:
        raise ValueError("receipt does not cover the exact run plan")
    cases = {case.id: case for case in bank.cases}
    for case_id in {key.case for key in expected}:
        for asset in cases[case_id].assets():
            asset.verified(root)
    for trial in receipt.trials:
        trial_root = directory / trial.key.directory
        if trial_root.resolve(strict=True) != trial_root:
            raise ValueError("unexpected trial directory")
        result = _recompute_trial(trial_root, cases[trial.key.case], trial)
        if trial.verdict != result:
            raise ValueError("trial verdict does not match the recorded Go events")
    return receipt
