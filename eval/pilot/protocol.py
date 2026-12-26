"""Verify the original bank and seal both arms before a model sees a real case."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from eval.oracle.bank import Artifact, Bank, Case, open_bank
from eval.oracle.receipt import judge_version
from eval.pilot.gateway import ENDPOINT, MAX_BODY, MAX_TOTAL_BODY
from eval.pilot.runtime import (
    CPU_QUOTA,
    EFFORT,
    ENVIRONMENT,
    MEMORY_MB,
    MODEL,
    REQUEST_LIMIT,
    TASK_LIMIT,
    WALL_SECONDS,
    Client,
    prepare_control,
    sha_file,
    write_json,
)
from strata.ingestion.kep_parser import parse_sections
from strata.models import FrozenDocumentEntry, git_blob_sha

BANK_SHA = "7f514e44566f491cc1989a20bef8e9e78142beab61a9590ad2913ce9acc7a05e"
JUDGE_SHA = "b0a0cbe8bc27e1ee8ca38d407153b4cb1d1cb15c3e97b38e2d4233e7ef1e7b78"
FORMAT = 1
INSTRUCTIONS = (
    "Solve this coding task by editing the working tree. Modify only the production "
    "files listed below. Keep existing public tests and build configuration intact. "
    "Use the local code and tests in the workspace. Leave your final implementation in "
    "the working tree for collection. No commit is needed."
)
Arm = Literal["native", "oracle"]


@dataclass(frozen=True)
class Slot:
    order: int
    case: str
    round: int
    arm: Arm

    @property
    def slug(self) -> str:
        return f"{self.order:02d}-{self.case}-r{self.round}-{self.arm}"

    @property
    def input_path(self) -> str:
        return f"inputs/{self.case}-{self.arm}.md"


def schedule(case_ids: tuple[str, ...]) -> tuple[Slot, ...]:
    if len(case_ids) != 4 or len(set(case_ids)) != 4:
        raise ValueError("the paired pilot requires exactly four distinct cases")
    slots: list[Slot] = []
    for round_number in (1, 2):
        for position, case_id in enumerate(case_ids):
            arms: tuple[Arm, Arm] = ("native", "oracle")
            if (position + round_number) % 2 == 0:
                arms = ("oracle", "native")
            for arm in arms:
                slots.append(Slot(len(slots) + 1, case_id, round_number, arm))
    return tuple(slots)


def checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def source_digest(revision: str | None = None) -> str:
    directory = Path(__file__).resolve().parent
    if revision is None:
        payload = {path.name: sha_file(path) for path in sorted(directory.glob("*.py"))}
    else:
        if re.fullmatch(r"[0-9a-f]{40}", revision) is None:
            raise ValueError("use the full Git SHA of the frozen solver")
        repository = directory.parents[1]
        files = (
            subprocess.check_output(
                ["git", "ls-tree", "-rz", "--name-only", revision, "--", "eval/pilot/"],
                cwd=repository,
            )
            .decode()
            .split("\0")
        )
        payload = {
            Path(name).name: checksum(
                subprocess.check_output(
                    ["git", "show", f"{revision}:{name}"],
                    cwd=repository,
                )
            )
            for name in files
            if Path(name).parent == Path("eval/pilot") and name.endswith(".py")
        }
    return checksum(json.dumps(payload, sort_keys=True).encode())


def verified_bank(root: Path) -> tuple[Path, Bank, bytes]:
    root, bank, raw = open_bank(root)
    if checksum(raw) != BANK_SHA or judge_version() != JUDGE_SHA:
        raise ValueError("the original bank or judge differs from the approved freeze")
    for case in bank.cases:
        for asset in case.assets():
            asset.verified(root)
    return root, bank, raw


def _case_sources(root: Path, case: Case) -> tuple[dict[str, Any], tuple[str, ...]]:
    provenance = json.loads(case.provenance.verified(root).read_bytes())
    listed = {
        "starting_snapshot": case.snapshot,
        "question": case.prompt,
        "reference_patch": case.reference_patch,
        "wrong_patch": case.wrong_patch,
    }
    if (
        provenance["id"] != case.id
        or provenance["source_category"] != case.category
        or any(
            provenance["artifact_digests"][name] != art.model_dump()
            for name, art in listed.items()
        )
        or provenance["public"] != case.public.model_dump(mode="json")
        or provenance["hidden"] != case.hidden.model_dump(mode="json")
        or provenance["toolchain"] != case.toolchain.model_dump(mode="json")
        or provenance["allowed"] != list(case.allowed)
        or len(case.hidden_files) != 1
        or provenance["artifact_digests"]["hidden"]
        != case.hidden_files[0].artifact.model_dump()
    ):
        raise ValueError("case provenance differs from the frozen bank")
    fragments = []
    evidence_assets: set[str] = set()
    for evidence in provenance["evidence"]:
        entry = FrozenDocumentEntry.model_validate(evidence["entry"])
        readme = Artifact.model_validate(evidence["readme"])
        metadata = Artifact.model_validate(evidence["metadata_file"])
        evidence_assets.update((readme.path, metadata.path))
        raw = readme.verified(root).read_bytes()
        if (
            git_blob_sha(raw) != entry.blob_sha
            or git_blob_sha(metadata.verified(root).read_bytes())
            != entry.kep_yaml_blob_sha
        ):
            raise ValueError("design source Git blobs differ from their provenance")
        sections, _ = parse_sections(raw)
        full = {(item.line_start, item.line_end): item for item in sections}
        for parent in evidence["full_parents"]:
            start, end = parent["line_start"], parent["line_end"]
            section = full.get((start, end))
            if (
                section is None
                or section.content != parent["content"]
                or list(section.headings) != parent["headings"]
                or section.section_role != parent["section_role"]
                or section.section_role != "normative"
                or checksum(section.content.encode()) != parent["content_sha256"]
            ):
                raise ValueError("expected the exact full normative source parent")
            label = "Synthetic design source" if entry.synthetic else "Design source"
            fragments.append(
                f"{label} {entry.doc_id}, lines {start}–{end}:\n\n{section.content}"
            )
    if not fragments or evidence_assets != {item.path for item in case.evidence_files}:
        raise ValueError("incomplete frozen case evidence")
    return provenance["code"], tuple(fragments)


def provisional_inputs(
    root: Path, case: Case
) -> tuple[dict[str, Any], bytes, bytes, int]:
    code, parents = _case_sources(root, case)
    original = case.prompt.verified(root).read_bytes().decode("utf-8")
    allowed = "\n".join(f"- {path}" for path in case.allowed)
    base = f"{INSTRUCTIONS}\n\nEditable files:\n{allowed}\n\nTask:\n\n{original}"
    end = (
        "\n\nWork in the provided workspace and return a short implementation summary."
    )
    native = (base + end).encode()
    oracle = (
        base + "\n\nApplicable design source excerpts:\n\n" + "\n\n".join(parents) + end
    ).encode()
    return code, native, oracle, len(parents)


def freeze(
    root: Path,
    bank_root: Path,
    client: Client,
    catalog: bytes,
    preflight: dict[str, dict[str, Any]],
) -> str:
    bank_root, bank, _ = verified_bank(bank_root)
    versions = {case.toolchain.go_version: case.toolchain.image for case in bank.cases}
    identity = client.identity()
    source = source_digest()
    if set(preflight) != set(versions) or any(
        witness["client"] != identity
        or witness["source_sha256"] != source
        or witness["image"] != versions[version]
        or witness["model"] != MODEL
        or witness["effort"] != EFFORT
        for version, witness in preflight.items()
    ):
        raise ValueError(
            "successful isolation preflight is required for both frozen toolchains"
        )
    tool_lists = {tuple(witness["tools"]) for witness in preflight.values()}
    if len(tool_lists) != 1:
        raise ValueError("both Go toolchains must expose the same native tools")
    inputs = {case.id: provisional_inputs(bank_root, case) for case in bank.cases}
    target = root / "frozen"
    target.mkdir(mode=0o700)
    (target / "inputs").mkdir(mode=0o700)
    prepare_control(target / "control", catalog)
    cases = {}
    for case in bank.cases:
        code, native, oracle, parents = inputs[case.id]
        (target / f"inputs/{case.id}-native.md").write_bytes(native)
        (target / f"inputs/{case.id}-oracle.md").write_bytes(oracle)
        cases[case.id] = {
            "category": case.category,
            "code": code,
            "toolchain": case.toolchain.model_dump(),
            "snapshot_sha256": case.snapshot.sha256,
            "original_prompt_sha256": case.prompt.sha256,
            "provenance_sha256": case.provenance.sha256,
            "oracle_parents": parents,
        }
    attachments = [
        Artifact.capture(target, path.relative_to(target).as_posix()).model_dump()
        for path in sorted(target.glob("*/*"))
    ]
    write_json(
        target / "protocol.json",
        {
            "version": FORMAT,
            "bank_sha256": BANK_SHA,
            "judge_sha256": JUDGE_SHA,
            "source_sha256": source,
            "client": identity,
            "model": MODEL,
            "effort": EFFORT,
            "endpoint": ENDPOINT,
            "tool_names": list(next(iter(tool_lists))),
            "cases": cases,
            "preflight": preflight,
            "attachments": attachments,
            "schedule": [asdict(slot) for slot in schedule(tuple(sorted(cases)))],
            "environment": ENVIRONMENT,
            "cpu_quota": CPU_QUOTA,
            "memory_mb": MEMORY_MB,
            "tasks": TASK_LIMIT,
            "wall_seconds": WALL_SECONDS,
            "max_requests": REQUEST_LIMIT,
            "body_limit": MAX_BODY,
            "aggregate_body_limit": MAX_TOTAL_BODY,
            "infrastructure_retries": 0,
            "solver_cache": "empty per trial",
        },
    )
    digest = sha_file(target / "protocol.json")
    (root / "protocol.sha256").write_text(digest + "\n", encoding="ascii")
    return digest


def read_protocol(
    root: Path,
    expected: str | None = None,
    *,
    solver_revision: str | None = None,
) -> dict[str, Any]:
    path = root / "frozen/protocol.json"
    digest = (root / "protocol.sha256").read_text(encoding="ascii").strip()
    if sha_file(path) != digest or (expected is not None and digest != expected):
        raise ValueError("protocol digest differs from the recorded freeze")
    protocol = json.loads(path.read_bytes())
    if protocol["source_sha256"] != source_digest(solver_revision):
        raise ValueError("solver source differs from the freeze")
    for attachment in protocol["attachments"]:
        Artifact.model_validate(attachment).verified(path.parent)
    if protocol["schedule"] != [
        asdict(slot) for slot in schedule(tuple(sorted(protocol["cases"])))
    ]:
        raise ValueError("schedule differs from the frozen crossover")
    return protocol
