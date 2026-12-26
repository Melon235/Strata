"""Run cold and warm P2.1 plans and make exact, auditable receipt pins."""

from __future__ import annotations

from pathlib import Path

from eval.flash25.bank import ReceiptPin, Shard, verified_receipt
from eval.oracle.__main__ import _baseline_or_patch, _capture, _result_dir, _single_job
from eval.oracle.bank import CaseID, open_bank
from eval.oracle.receipt import RunPlan, judge_version, seal_receipt
from eval.oracle.workspace import read_patch
from eval.pilot.protocol import JUDGE_SHA, checksum


def _run(
    root: Path,
    manifest_sha: str,
    plan: RunPlan,
    *,
    warm_of: ReceiptPin | None = None,
    candidate: Path | None = None,
) -> ReceiptPin:
    root, bank, manifest = open_bank(root)
    if judge_version() != JUDGE_SHA or checksum(manifest) != manifest_sha:
        raise ValueError("calibration requires the frozen judge and exact shard manifest")
    if (plan.kind == "judge") != (candidate is not None):
        raise ValueError("only a judge plan may supply an external candidate patch")
    with _single_job(root):
        logs = _result_dir(root)
        if warm_of is None:
            cache = logs / "cache"
        else:
            verified_receipt(root, manifest_sha, warm_of, RunPlan(kind="calibrate", cold=True))
            cache = root / "results" / warm_of.id / "cache"
            if not cache.is_dir() or cache.resolve(strict=True) != cache:
                raise ValueError("the verified cold plan did not produce a reusable cache")
        inventory = {case.id: case for case in bank.cases}
        trials = []
        for key in plan.trials(bank):
            case = inventory[key.case]
            patch = (
                _baseline_or_patch(root, case, key.variant)
                if candidate is None
                else read_patch(candidate)
            )
            trials.append(
                _capture(
                    root,
                    case,
                    key,
                    patch,
                    cache / case.toolchain.cache_path / case.snapshot.sha256,
                    logs / key.directory,
                )
            )
        pin = ReceiptPin(id=logs.name, sha256=seal_receipt(logs, manifest, plan, trials))
    verified_receipt(root, manifest_sha, pin, plan)
    return pin


def calibrate(root: Path, manifest_sha: str) -> Shard:
    cold = _run(root, manifest_sha, RunPlan(kind="calibrate", cold=True))
    warm = _run(root, manifest_sha, RunPlan(kind="calibrate"), warm_of=cold)
    return Shard(manifest=manifest_sha, cold=cold, warm=warm)


def score_patch(
    root: Path, manifest_sha: str, case: CaseID, candidate: Path
) -> ReceiptPin:
    return _run(root, manifest_sha, RunPlan(kind="judge", case=case), candidate=candidate)
