"""Local prepare, isolated judge and verification commands. No model invocation."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from eval.oracle.bank import Bank, Case, open_bank, private_root
from eval.oracle.judge import run_container, run_tests
from eval.oracle.receipt import (
    CALIBRATION,
    RunPlan,
    Trial,
    TrialKey,
    Verdict,
    audit_receipt,
    capture_trial,
    matches_calibration,
    seal_receipt,
    test_verdict,
)
from eval.oracle.workspace import (
    PatchRejected,
    apply_candidate,
    install_hidden,
    make_solver_commit,
    read_patch,
    unpack_snapshot,
)

_REPOSITORY = Path(__file__).resolve().parents[2]


@contextmanager
def _single_job(root: Path) -> Iterator[None]:
    with (root / ".judge.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _result_dir(root: Path) -> Path:
    target = root / "results" / uuid4().hex
    target.mkdir(parents=True, mode=0o700)
    return target


def _stage_cache(cache: Path, seed: Path | None, stage: str) -> Path:
    if seed is None:
        return cache
    target = cache / stage
    if seed.is_dir():
        shutil.copytree(seed, target, symlinks=True)
    return target


def evaluate(
    root: Path,
    case: Case,
    patch: bytes,
    cache: Path,
    logs: Path,
    *,
    seed: Path | None = None,
) -> Verdict:
    logs.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(prefix="strata-judge-", dir=root) as temporary:
        source = Path(temporary) / "source"
        unpack_snapshot(case.snapshot.verified(root), source)
        try:
            apply_candidate(source, patch, case.allowed)
        except PatchRejected as exc:
            (logs / "patch.txt").write_text(str(exc) + "\n", encoding="utf-8")
            return Verdict("patch_rejected")
        public = run_tests(
            case.toolchain,
            source,
            _stage_cache(cache, seed, "public"),
            case.public,
            logs / "public.jsonl",
        )
        if public.status != "passed":
            return test_verdict(public)
        for hidden_file in case.hidden_files:
            install_hidden(
                source, hidden_file.destination, hidden_file.artifact.verified(root)
            )
        hidden = run_tests(
            case.toolchain,
            source,
            _stage_cache(cache, seed, "hidden"),
            case.hidden,
            logs / "hidden.jsonl",
        )
        return test_verdict(public, hidden)


def _capture(
    root: Path,
    case: Case,
    trial: TrialKey,
    patch: bytes | None,
    cache: Path,
    logs: Path,
    *,
    seed: Path | None = None,
) -> Trial:
    logs.mkdir(mode=0o700)
    if patch is None:
        (logs / "patch.txt").write_text(
            "Patch input rejected before reading.\n", encoding="utf-8"
        )
        return capture_trial(logs, trial, Verdict("patch_rejected"))
    (logs / "patch.diff").write_bytes(patch)
    try:
        result = evaluate(root, case, patch, cache, logs, seed=seed)
    except (
        OSError,
        ValueError,
        RuntimeError,
        tarfile.TarError,
        subprocess.SubprocessError,
    ) as exc:
        (logs / "infrastructure.txt").write_text(repr(exc) + "\n", encoding="utf-8")
        result = Verdict("infrastructure_error")
    return capture_trial(logs, trial, result)


def _baseline_or_patch(root: Path, case: Case, variant: str) -> bytes:
    if variant == "reference":
        return read_patch(case.reference_patch.verified(root))
    if variant == "wrong":
        return read_patch(case.wrong_patch.verified(root))
    return b""


def _calibrate(root: Path, bank: Bank, manifest: bytes, plan: RunPlan) -> int:
    keys = plan.trials(bank)
    logs = _result_dir(root)
    cache_root = logs / "cache" if plan.cold else root / "cache" / "judge"
    trials = []
    cases = {case.id: case for case in bank.cases}
    for key in keys:
        case = cases[key.case]
        trial = _capture(
            root,
            case,
            key,
            _baseline_or_patch(root, case, key.variant),
            cache_root / case.toolchain.cache_path,
            logs / key.directory,
        )
        trials.append(trial)
        print(
            json.dumps(
                {**key.model_dump(), "receipt": logs.name, **asdict(trial.verdict)}
            ),
            flush=True,
        )
    digest = seal_receipt(logs, manifest, plan, trials)
    print(
        json.dumps(
            {
                "receipt": logs.name,
                "receipt_sha256": digest,
                "sealed_trials": len(trials),
            }
        )
    )
    return int(
        not all(
            matches_calibration(trial.verdict, trial.key.variant) for trial in trials
        )
    )


def _export(root: Path, case: Case, output: Path) -> None:
    output = output.parent.resolve(strict=True) / output.name
    if output.is_relative_to(_REPOSITORY) or output.is_relative_to(root):
        raise ValueError(
            "export to a new directory separate from the bank and Strata checkout"
        )
    snapshot = case.snapshot.verified(root)
    prompt = case.prompt.verified(root)
    output.mkdir(mode=0o700)
    try:
        source = output / "source"
        unpack_snapshot(snapshot, source)
        make_solver_commit(source)
        shutil.copyfile(prompt, output / "task.md")
    except BaseException:
        shutil.rmtree(output)
        raise


_ISOLATION_CHECK = """
test -d /workspace/.git
test ! -e /workspace/.git/objects/info/alternates
test ! -e /workspace/.git/refs/remotes
test ! -e /var/run/docker.sock
test ! -e /run/secrets
test ! -w /workspace
test -z "${GITHUB_TOKEN-}${GH_TOKEN-}${OPENAI_API_KEY-}${AWS_ACCESS_KEY_ID-}"
test "$(ls /sys/class/net)" = lo
test "$(go version)" = "go version $1 $2"
test ! -e "/gocache/$3"
printf 'isolation checks passed\\n'
"""


def _isolate(root: Path, case: Case) -> int:
    logs = _result_dir(root)
    cache = root / "cache" / "solver" / case.toolchain.cache_path
    judge_cache = root / "cache" / "judge" / case.toolchain.cache_path / "go-build"
    judge_cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker = judge_cache / f"isolation-{uuid4().hex}"
    marker.touch(exist_ok=False)
    try:
        with TemporaryDirectory(prefix="strata-solver-") as temporary:
            output = Path(temporary) / "export"
            _export(root, case, output)
            process = run_container(
                case.toolchain,
                output / "source",
                cache,
                "/bin/sh",
                [
                    "-ec",
                    _ISOLATION_CHECK,
                    "isolation",
                    case.toolchain.go_version,
                    case.toolchain.platform,
                    marker.name,
                ],
                logs / "isolation.txt",
                timeout=45,
            )
            (logs / "isolation.run.json").write_text(
                process.model_dump_json() + "\n", encoding="utf-8"
            )
    finally:
        marker.unlink()
    print(
        json.dumps(
            {"case": case.id, "isolated": process.returncode == 0, "receipt": logs.name}
        )
    )
    return int(process.returncode != 0)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m eval.oracle")
    parser.add_argument("--bank", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("verify")
    audit = commands.add_parser("audit")
    audit.add_argument("receipt")
    audit.add_argument("--sha256")
    calibrate = commands.add_parser("calibrate")
    calibrate.add_argument("--case")
    calibrate.add_argument("--variant", choices=CALIBRATION)
    calibrate.add_argument("--cold", action="store_true")
    judge = commands.add_parser("judge")
    judge.add_argument("case")
    judge.add_argument("patch", type=Path)
    export = commands.add_parser("export")
    export.add_argument("case")
    export.add_argument("output", type=Path)
    isolation = commands.add_parser("isolation")
    isolation.add_argument("case")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        if args.command == "audit":
            receipt = audit_receipt(private_root(args.bank), args.receipt, args.sha256)
            if receipt.plan.kind == "calibrate":
                qualified = all(
                    matches_calibration(trial.verdict, trial.key.variant)
                    for trial in receipt.trials
                )
                print(
                    json.dumps(
                        {
                            "receipt": args.receipt,
                            "verified_trials": len(receipt.trials),
                            "qualified": qualified,
                        }
                    )
                )
                return int(not qualified)
            (trial,) = receipt.trials
            print(
                json.dumps(
                    {
                        "receipt": args.receipt,
                        "verified_trials": 1,
                        "status": trial.verdict.status,
                    }
                )
            )
            return 0
        root, bank, manifest = open_bank(args.bank)
        case_id = getattr(args, "case", None)
        cases = tuple(
            case for case in bank.cases if case_id is None or case.id == case_id
        )
        if not cases:
            raise ValueError("unknown case ID")
        patch = None
        if args.command == "judge":
            try:
                patch = read_patch(args.patch)
            except PatchRejected:
                pass
        with _single_job(root):
            if args.command == "verify":
                for case in cases:
                    for artifact in case.assets():
                        artifact.verified(root)
                print(json.dumps({"verified_cases": len(cases)}))
                return 0
            if args.command == "calibrate":
                plan = RunPlan(
                    kind="calibrate", case=case_id, variant=args.variant, cold=args.cold
                )
                return _calibrate(root, bank, manifest, plan)
            (case,) = cases
            if args.command == "export":
                _export(root, case, args.output)
                return 0
            if args.command == "isolation":
                return _isolate(root, case)
            plan = RunPlan(kind="judge", case=case.id)
            (key,) = plan.trials(bank)
            logs = _result_dir(root)
            with TemporaryDirectory(
                prefix="strata-candidate-cache-", dir=root
            ) as temporary:
                trial = _capture(
                    root,
                    case,
                    key,
                    patch,
                    Path(temporary),
                    logs / key.directory,
                    seed=root / "cache" / "judge" / case.toolchain.cache_path,
                )
            digest = seal_receipt(logs, manifest, plan, [trial])
            print(
                json.dumps(
                    {
                        "case": case.id,
                        "receipt": logs.name,
                        "receipt_sha256": digest,
                        **asdict(trial.verdict),
                    }
                )
            )
            return int(trial.verdict.status != "passed")
    except (
        OSError,
        ValueError,
        RuntimeError,
        tarfile.TarError,
        subprocess.SubprocessError,
    ) as exc:
        print(f"Oracle command failed ({type(exc).__name__})", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
