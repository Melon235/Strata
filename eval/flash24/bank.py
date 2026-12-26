"""Explicit P2.4 bank profile and isolated P2.1 receipt adapter."""

from __future__ import annotations

import json
import re
import shutil
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal, Self

from pydantic import model_validator

from eval.flash.budget import POLICY_SHA, Ledger
from eval.flash.evidence import verify_gateway
from eval.flash.synthetic import COMPACT_THRESHOLD
from eval.oracle.__main__ import _calibrate, _capture, _result_dir, _single_job
from eval.oracle.bank import (
    Artifact,
    Bank,
    Case,
    CaseID,
    Digest,
    _Record,
    private_root,
    regular_file,
)
from eval.oracle.judge import TestRunEvidence
from eval.oracle.receipt import (
    Receipt,
    RunPlan,
    Trial,
    _recompute_trial,
    judge_version,
    matches_calibration,
    seal_receipt,
)
from eval.oracle.workspace import PatchRejected, read_patch
from eval.pilot.protocol import JUDGE_SHA, checksum

CASE_IDS = ("Q01", "Q02", "Q03", "Q04")


class Materials(Bank):
    """The approved fallback is parsed only behind the P2.4 entry."""

    @model_validator(mode="after")
    def validate_cases(self) -> Self:
        if tuple(case.id for case in self.cases) != CASE_IDS or Counter(
            case.category for case in self.cases
        ) != {"B": 2, "C": 2}:
            raise ValueError(
                "P2.4 requires the fixed four cases and the exact 2B2C profile"
            )
        return self


class ReceiptPin(_Record):
    id: str
    sha256: Digest


class Supplement(_Record):
    finding: Literal["H-01", "M-01"]
    patch: Artifact
    failed_leaf: str


class SupplementPin(_Record):
    case: CaseID
    before: ReceiptPin
    after: ReceiptPin


class Profile(_Record):
    format: Literal["strata-p24-bank-1"]
    material_sha256: Digest
    blind_sha256: Digest
    evidence_sha256: Digest
    cold: ReceiptPin
    warm: ReceiptPin
    target_leaves: dict[str, tuple[str, ...]]
    previous_material_sha256: Digest | None = None
    supplements: tuple[SupplementPin, ...] = ()


def materials(root: Path, expected: str) -> tuple[Materials, bytes]:
    if judge_version() != JUDGE_SHA:
        raise ValueError("P2.4 requires the original P2.1 judge")
    raw = regular_file(private_root(root), "bank.json").read_bytes()
    if checksum(raw) != expected:
        raise ValueError("P2.4 material digest differs")
    bank = Materials.model_validate_json(raw)
    for case in bank.cases:
        for artifact in case.assets():
            artifact.verified(root)
    return bank, raw


def _provenance(root: Path, case: Case) -> dict[str, Any]:
    value = json.loads(case.provenance.verified(root).read_bytes())
    if (
        value["id"] != case.id
        or value["category"] != case.category
        or value["allowed"] != list(case.allowed)
    ):
        raise ValueError("case provenance differs from the frozen case")
    return value


def _planned_leaves(case: Case, raw: list[str]) -> tuple[str, ...]:
    tests = tuple(name for name in case.hidden.expected if "/" in name)
    targets = tuple(re.sub(r"\s", "_", name) for name in raw)
    selected = tuple(
        next(iter(matches))
        for target in targets
        if len(matches := [name for name in tests if name.split("/", 1)[1] == target])
        == 1
    )
    if (
        not selected
        or len(selected) != len(targets)
        or len(set(selected)) != len(selected)
    ):
        raise ValueError("the target assertion leaves are not a unique planned subset")
    return selected


def _supplement(root: Path, case: Case) -> Supplement | None:
    value = _provenance(root, case).get("supplement")
    return Supplement.model_validate(value) if value is not None else None


def _calibration_leaves(root: Path, case: Case) -> dict[str, tuple[str, ...]]:
    record = _provenance(root, case)
    targets = _planned_leaves(case, record["relevant_negative_leaves"])
    expected = {"baseline": targets, "wrong": targets}
    if case.category == "C":
        if len(targets) != 2:
            raise ValueError(
                "the original synthetic calibration requires two distinct leaves"
            )
        expected = {
            "baseline": targets[:1],
            "wrong": targets[1:],
            "upstream": targets[:1],
        }
    if override := record.get("calibration_negative_leaves"):
        if set(override) != set(expected) or (extra := _supplement(root, case)) is None:
            raise ValueError(
                "the revised calibration requires the original roles and an extra control"
            )
        supplement_leaf = set(_planned_leaves(case, [extra.failed_leaf]))
        for variant, leaves in override.items():
            replacement = _planned_leaves(case, leaves)
            if (
                not set(expected[variant])
                <= set(replacement)
                <= (set(expected[variant]) | supplement_leaf)
            ):
                raise ValueError(
                    "the revised calibration may only add its new target leaf"
                )
            expected[variant] = replacement
    return expected


def _targets(root: Path, case: Case) -> tuple[str, ...]:
    leaves = {
        leaf for group in _calibration_leaves(root, case).values() for leaf in group
    }
    if extra := _supplement(root, case):
        leaves.update(_planned_leaves(case, [extra.failed_leaf]))
    return tuple(name for name in case.hidden.expected if name in leaves)


def failed_leaves(directory: Path, trial: Trial) -> set[str]:
    if trial.hidden is None:
        return set()
    evidence = TestRunEvidence.model_validate_json(
        trial.hidden.verified(directory).read_bytes()
    )
    failures = {
        event["Test"]
        for line in evidence.stdout.verified(directory).read_bytes().splitlines()
        if (event := json.loads(line)).get("Action") == "fail" and "Test" in event
    }
    return {
        name
        for name in failures
        if not any(other.startswith(name + "/") for other in failures)
    }


def audit_receipt(
    root: Path,
    bank: Materials,
    material_sha: str,
    pin: ReceiptPin,
    plan: RunPlan,
) -> Receipt:
    if re.fullmatch(r"[a-f0-9]{32}", pin.id) is None:
        raise ValueError("invalid P2.4 receipt identifier")
    base = root / "results" / pin.id
    raw = regular_file(root, f"results/{pin.id}/receipt.json").read_bytes()
    if checksum(raw) != pin.sha256:
        raise ValueError("P2.4 receipt digest differs")
    receipt = Receipt.model_validate_json(raw)
    if (
        receipt.judge_version != JUDGE_SHA
        or receipt.manifest.path != "bank.json"
        or receipt.manifest.sha256 != material_sha
        or checksum(receipt.manifest.verified(base).read_bytes()) != material_sha
        or receipt.plan != plan
        or tuple(trial.key for trial in receipt.trials) != plan.trials(bank)
    ):
        raise ValueError("P2.4 receipt does not match its judge, bank or exact plan")
    cases = {case.id: case for case in bank.cases}
    for trial in receipt.trials:
        files = base / trial.key.directory
        if files.resolve(strict=True) != files:
            raise ValueError("unexpected trial directory alias")
        if _recompute_trial(files, cases[trial.key.case], trial) != trial.verdict:
            raise ValueError("P2.4 receipt verdict differs from the raw Go events")
    return receipt


def verify_calibration(root: Path, profile: Profile, bank: Materials) -> None:
    for case in bank.cases:
        inventory = Artifact.model_validate(_provenance(root, case)["inventory"])
        if inventory.path != f"public-inventory/{case.id}/public.run.json":
            raise ValueError("the full public inventory path differs")
        path = inventory.verified(root)
        evidence = TestRunEvidence.model_validate_json(path.read_bytes())
        if (
            evidence.recompute(
                path.parent, "public", case.public, case.toolchain
            ).status
            != "passed"
        ):
            raise ValueError("the full public inventory did not pass")
    cases = {case.id: case for case in bank.cases}
    for pin, plan in (
        (profile.cold, RunPlan(kind="calibrate", cold=True)),
        (profile.warm, RunPlan(kind="calibrate", variant="reference")),
    ):
        receipt = audit_receipt(root, bank, profile.material_sha256, pin, plan)
        for trial in receipt.trials:
            key = trial.key
            if not matches_calibration(trial.verdict, key.variant):
                raise ValueError(
                    "P2.4 calibration did not meet the original scoring contract"
                )
            expected = (
                ()
                if key.variant == "reference"
                else _calibration_leaves(root, cases[key.case])[key.variant]
            )
            parent = root / "results" / pin.id / key.directory
            if failed_leaves(parent, trial) != set(expected):
                raise ValueError("calibration did not fail on the exact target leaves")


def verify_supplements(root: Path, profile: Profile, bank: Materials) -> None:
    cases = {case.id: case for case in bank.cases}
    declared = {
        case.id: extra for case in bank.cases if (extra := _supplement(root, case))
    }
    received = {pin.case for pin in profile.supplements}
    if received != declared.keys() or len(received) != len(profile.supplements):
        raise ValueError("incomplete or duplicate supplemental differential controls")
    if not declared and profile.previous_material_sha256 is None:
        return
    if (
        profile.previous_material_sha256 is None
        or len(declared) != 2
        or {extra.finding for extra in declared.values()} != {"H-01", "M-01"}
    ):
        raise ValueError(
            "the revised bank requires both reviewed differential controls"
        )
    old_root = root / "previous-bank"
    previous, _ = materials(old_root, profile.previous_material_sha256)
    old_cases = {case.id: case for case in previous.cases}
    for pin in profile.supplements:
        if cases[pin.case].snapshot.sha256 != old_cases[pin.case].snapshot.sha256:
            raise ValueError("the comparison must start from the same blind code")
        plan = RunPlan(kind="judge", case=pin.case)
        (old,) = audit_receipt(
            old_root, previous, profile.previous_material_sha256, pin.before, plan
        ).trials
        (new,) = audit_receipt(
            root, bank, profile.material_sha256, pin.after, plan
        ).trials
        extra = declared[pin.case]
        extra.patch.verified(root)
        if (
            old.patch is None
            or new.patch is None
            or old.patch.sha256 != extra.patch.sha256
            or new.patch.sha256 != extra.patch.sha256
            or old.verdict.status != "passed"
            or not matches_calibration(new.verdict, "wrong")
            or failed_leaves(root / "results" / pin.after.id / new.key.directory, new)
            != set(_planned_leaves(cases[pin.case], [extra.failed_leaf]))
        ):
            raise ValueError(
                "the same supplemental patch must pass before and fail on only its new leaf"
            )


def authorized_inputs(
    root: Path, blind: Path, profile: Profile, bank: Materials
) -> dict[str, bytes]:
    raw = regular_file(private_root(blind), "manifest.json").read_bytes()
    if checksum(raw) != profile.blind_sha256:
        raise ValueError("the reviewed blind projection differs")
    rows = [
        {
            "id": case.id,
            "allowed": list(case.allowed),
            "prompt": {"path": f"{case.id}/task.md", "sha256": case.prompt.sha256},
            "snapshot": {
                "path": f"{case.id}/start.tar.gz",
                "sha256": case.snapshot.sha256,
            },
        }
        for case in bank.cases
    ]
    if json.loads(raw) != {"format": 1, "cases": rows}:
        raise ValueError(
            "blind projection must agree with the four case starts and scopes"
        )
    inputs = {}
    for case, row in zip(bank.cases, rows, strict=True):
        for name in ("prompt", "snapshot"):
            Artifact.model_validate(row[name]).verified(blind)
        record = _provenance(root, case)
        origin = Artifact.model_validate(record["original_construction"])
        if origin.path != f"cases/{case.id}/construction.json":
            raise ValueError("the original construction is outside its case")
        construction = json.loads(origin.verified(root).read_bytes())
        if any(
            construction[field] != record[field]
            for field in ("id", "category", "allowed", "source", "parent", "inputs")
        ):
            raise ValueError("the case input differs from its attached construction")
        native, oracle = (Artifact.model_validate(item) for item in record["inputs"])
        if (native.path, oracle.path) != (
            f"cases/{case.id}/native.txt",
            f"cases/{case.id}/oracle.txt",
        ):
            raise ValueError("arm input belongs to a different case")
        parent_ref = Artifact.model_validate(record["parent"])
        source = record["source"]
        prefix = f"cases/{case.id}"
        if parent_ref.path != f"{prefix}/parent.md":
            raise ValueError("the normative parent belongs to a different case")
        parent = parent_ref.verified(root).read_bytes()
        header = parent.decode().splitlines()[0].lstrip("# ")
        first, last = source["lines"]
        if not 0 < first <= last:
            raise ValueError("invalid normative line span")
        if source["synthetic"] is True and case.category == "C":
            document = "design.md"
            label = f"Fictional operational design, Design Details, {header}"
        elif source["synthetic"] is False and case.category == "B":
            document = "README.md"
            kep = re.fullmatch(r"keps/sig-apps/([1-9][0-9]*)-[^/]+", source["path"])
            if (
                kep is None
                or source["repository"] != "kubernetes/enhancements"
                or source["status"] != "implemented"
                or not re.fullmatch(r"[0-9a-f]{40}", source["commit"])
            ):
                raise ValueError(
                    "upstream source metadata differs from the projected parent"
                )
            label = f"Kubernetes Enhancements, KEP-{kep[1]}, {header} ({source['commit'][:12]})"
        else:
            raise ValueError("case category differs from the source kind")
        lines = (
            regular_file(root, f"{prefix}/evidence/{document}")
            .read_bytes()
            .splitlines(keepends=True)
        )
        if (
            last > len(lines)
            or not parent
            or b"".join(lines[first - 1 : last]) != parent
        ):
            raise ValueError("Oracle requires the complete frozen source slice")
        task = native.verified(root).read_bytes()
        full = oracle.verified(root).read_bytes()
        if (
            task != case.prompt.verified(root).read_bytes()
            or full != task + f"\nDesign reference\n{label}\n\n".encode() + parent
            or full.count(task) != 1
        ):
            raise ValueError(
                "the authorized Oracle addition differs or contains extra context"
            )
        inputs[f"inputs/{case.id}-native.md"] = task
        inputs[f"inputs/{case.id}-oracle.md"] = full
    if len({checksum(payload) for payload in inputs.values()}) != 8:
        raise ValueError("all eight arm inputs must be distinct")
    return inputs


def form_profile(
    root: Path,
    blind: Path,
    material_sha: str,
    blind_sha: str,
    evidence_sha: str,
    cold: ReceiptPin,
    warm: ReceiptPin,
) -> tuple[Profile, Materials, dict[str, bytes]]:
    bank, _ = materials(root, material_sha)
    evidence = Artifact(path="evidence-index.json", sha256=evidence_sha).verified(root)
    index = json.loads(evidence.read_bytes())
    if index["format"] != 1 or index["blind_manifest_sha256"] != blind_sha:
        raise ValueError(
            "the evidence index differs from the reviewed blind projection"
        )
    attached = {
        item.path: item
        for raw in index["inventory"]
        if (item := Artifact.model_validate(raw))
    }
    if len(attached) != len(index["inventory"]):
        raise ValueError("duplicate evidence paths")
    for item in attached.values():
        item.verified(root)
    for pin in (cold, warm):
        if attached[f"results/{pin.id}/receipt.json"].sha256 != pin.sha256:
            raise ValueError(
                "the calibration receipt is absent from the approved evidence index"
            )
    profile = Profile(
        format="strata-p24-bank-1",
        material_sha256=material_sha,
        blind_sha256=blind_sha,
        evidence_sha256=evidence_sha,
        cold=cold,
        warm=warm,
        target_leaves={case.id: _targets(root, case) for case in bank.cases},
        previous_material_sha256=index.get("previous_material_sha256"),
        supplements=tuple(
            SupplementPin.model_validate(pin) for pin in index.get("supplements", ())
        ),
    )
    verify_calibration(root, profile, bank)
    for supplement in profile.supplements:
        for name, pin in (
            (
                f"previous-bank/results/{supplement.before.id}/receipt.json",
                supplement.before,
            ),
            (f"results/{supplement.after.id}/receipt.json", supplement.after),
        ):
            if attached[name].sha256 != pin.sha256:
                raise ValueError(
                    "the supplemental receipt is missing from the approved index"
                )
    verify_supplements(root, profile, bank)
    return profile, bank, authorized_inputs(root, blind, profile, bank)


def verify_input_witness(
    root: Path, profile: Profile, inputs: dict[str, bytes]
) -> None:
    """Recompute the prior offline evidence for exactly these eight inputs."""
    index = Artifact(path="evidence-index.json", sha256=profile.evidence_sha256)
    items = json.loads(index.verified(root).read_bytes())["inventory"]
    (entry,) = [item for item in items if item["path"] == "offline-client/witness.json"]
    witness = json.loads(Artifact.model_validate(entry).verified(root).read_bytes())
    if witness["provider"] != "in-memory fixture" or set(witness["isolations"]) != {
        "go1.19.5",
        "go1.26.2",
    }:
        raise ValueError("input admission requires the original offline client checks")
    stages = ["solve", "compact", "solve"]
    expected = [(case, arm) for case in CASE_IDS for arm in ("native", "oracle")]
    if [(row["case"], row["arm"]) for row in witness["inputs"]] != expected:
        raise ValueError("offline client proof does not cover the eight frozen inputs")
    for row in witness["inputs"]:
        case, arm = row["case"], row["arm"]
        task = Artifact.model_validate(row["input"])
        sha = checksum(inputs[f"inputs/{case}-{arm}.md"])
        if task.path != f"cases/{case}/{arm}.txt" or task.sha256 != sha:
            raise ValueError("the tested offline input differs from the formal input")
        task.verified(root)
        prefix = f"offline-client/{case}-{arm}"
        files = {}
        for item in [row["stdout"], row["stderr"], *row["annex"]]:
            artifact = Artifact.model_validate(item)
            files[artifact.path] = artifact.verified(root)
        ledger = Ledger(
            files[f"{prefix}/synthetic-budget.sqlite3"], POLICY_SHA, read_only=True
        )
        records = ledger.records()
        events = [
            json.loads(line)
            for line in files[f"{prefix}/gateway.jsonl"].read_bytes().splitlines()
        ]
        proof = verify_gateway(events, records, sha)
        result = json.loads(files[f"{prefix}.stdout.jsonl"].read_bytes())
        if (
            [record["request_kind"] for record in records] != stages
            or any(
                record["http"] != 200 or record["outcome"] != "response.completed"
                for record in records
            )
            or proof.dispatches != 3
            or proof.terminals != 3
            or records[0]["input_tokens"] + records[0]["output_tokens"]
            <= COMPACT_THRESHOLD
            or row["process_returncode"] != 0
            or not row["scope_contains_no_live_process"]
            or [call["kind"] for call in result["forwarded"]] != stages
            or [call["task_copies"] for call in result["forwarded"]] != [1, 1, 1]
            or not result["forwarded"][-1]["compact_items_preserved"]
        ):
            raise ValueError(
                "offline input witness does not prove compaction and exact continuation"
            )


def judge_bank(root: Path, expected: str) -> tuple[Profile, Materials, bytes]:
    payload = regular_file(private_root(root), "profile.json").read_bytes()
    if checksum(payload) != expected:
        raise ValueError("P2.4 judge profile digest differs")
    profile = Profile.model_validate_json(payload)
    bank, raw = materials(root, profile.material_sha256)
    if profile.target_leaves != {case.id: _targets(root, case) for case in bank.cases}:
        raise ValueError("frozen judge target leaves differ")
    return profile, bank, raw


def copy_judge_bank(
    source: Path, parent: Path, profile: Profile, bank: Materials
) -> Path:
    target = parent / "judge-bank"
    if not target.exists():
        with TemporaryDirectory(prefix="p24-judge-copy-", dir=parent) as scratch:
            copy = Path(scratch) / "bank"
            copy.mkdir(mode=0o700)
            for case in bank.cases:
                for item in case.assets():
                    path = copy / item.path
                    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    shutil.copyfile(item.verified(source), path)
            shutil.copyfile(regular_file(source, "bank.json"), copy / "bank.json")
            (copy / "profile.json").write_bytes(profile.model_dump_json().encode())
            source_cache = source / "cache" / "judge"
            if source_cache.is_dir():
                shutil.copytree(source_cache, copy / "cache" / "judge", symlinks=True)
            judge_bank(copy, profile_sha(profile))
            copy.rename(target)
    judge_bank(target, profile_sha(profile))
    return target


def profile_sha(profile: Profile) -> str:
    return checksum(profile.model_dump_json().encode())


def candidate_patch(path: Path) -> bytes | None:
    try:
        return read_patch(path)
    except PatchRejected:
        return None


def judge(root: Path, expected: str, case_id: str, path: Path) -> tuple[dict, int]:
    profile, bank, raw = judge_bank(root, expected)
    plan = RunPlan(kind="judge", case=case_id)
    (key,) = plan.trials(bank)
    case = next(case for case in bank.cases if case.id == key.case)
    with _single_job(root):
        logs = _result_dir(root)
        with TemporaryDirectory(prefix="p24-judge-cache-", dir=root) as scratch:
            trial = _capture(
                root,
                case,
                key,
                candidate_patch(path),
                Path(scratch),
                logs / key.directory,
                seed=root / "cache" / "judge" / case.toolchain.cache_path,
            )
        digest = seal_receipt(logs, raw, plan, [trial])
    return {
        "case": case.id,
        "receipt": logs.name,
        "receipt_sha256": digest,
        "profile_sha256": profile_sha(profile),
        **asdict(trial.verdict),
    }, int(trial.verdict.status != "passed")


def calibrate(root: Path, expected: str, *, cold: bool) -> int:
    _, bank, raw = judge_bank(root, expected)
    plan = (
        RunPlan(kind="calibrate", cold=True)
        if cold
        else RunPlan(kind="calibrate", variant="reference")
    )
    with _single_job(root):
        return _calibrate(root, bank, raw, plan)
