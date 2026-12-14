"""Immutable contracts for a local, frozen KEP corpus."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Iterable
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, Self
from unicodedata import category

import yaml  # type: ignore[import-untyped]
from atlasrag.domain.ingestion.source import canonical_relative_source_path
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

OPEN_ENDED_TS = 253402300799
KEP_DOMAIN = "strata-sig-apps"
KEP_CLASSIFICATION = 0

Nonblank = Annotated[StrictStr, Field(pattern=r"\S")]
GitSha = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{40}$")]
KepStatus = Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9_-]*$")]
KepNumber = Annotated[StrictStr, Field(pattern=r"^[0-9]+$")]
KepId = Annotated[StrictStr, Field(pattern=r"^KEP-[0-9]+$")]
Timestamp = Annotated[StrictInt, Field(ge=0, le=OPEN_ENDED_TS)]
LineNumber = Annotated[StrictInt, Field(ge=1)]
SectionRole = Literal["normative", "rejected_alternatives"]


class FrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, revalidate_instances="always"
    )


class ChunkMetadata(FrozenModel):
    doc_id: KepId
    kep_id: KepNumber
    repo: Nonblank
    doc_commit_sha: GitSha
    file_path: Nonblank
    blob_sha: GitSha
    section_path: Nonblank
    section_role: SectionRole
    line_start: LineNumber | None
    line_end: LineNumber | None
    parent_id: str | None
    chunk_type: Literal["parent", "child"]
    kep_status: KepStatus
    stage: Nonblank
    latest_milestone: Nonblank
    see_also: tuple[KepId, ...] = ()
    supersedes: tuple[KepId, ...] = ()
    superseded_by: tuple[KepId, ...] = ()
    valid_from_ts: Timestamp
    valid_to_ts: Timestamp
    acl_principals: tuple[Nonblank, ...] = ()

    @model_validator(mode="after")
    def check_metadata(self) -> Self:
        if (
            self.doc_id != f"KEP-{self.kep_id}"
            or self.valid_from_ts >= self.valid_to_ts
        ):
            raise ValueError("inconsistent KEP identity or interval")
        if (self.line_start is None) != (self.line_end is None) or (
            self.line_start is not None
            and self.line_end is not None
            and self.line_start > self.line_end
        ):
            raise ValueError("invalid source line range")
        if (self.chunk_type == "child") != (self.parent_id is not None):
            raise ValueError("only child chunks require a parent ID")
        canonical_relative_source_path(self.file_path)
        return self


class FrozenTargetCode(FrozenModel):
    repo: Nonblank
    tag: Nonblank
    commit_sha: GitSha
    commit_ts: Timestamp
    version: Nonblank


class FrozenDocumentEntry(FrozenModel):
    doc_id: KepId
    kep_id: KepNumber
    repo: Nonblank
    doc_commit_sha: GitSha
    file_path: Nonblank
    kep_yaml_path: Nonblank
    blob_sha: GitSha
    kep_yaml_blob_sha: GitSha
    valid_from_ts: Timestamp
    valid_to_ts: Timestamp
    valid_from_source: Nonblank
    synthetic: bool = False

    @model_validator(mode="after")
    def check_frozen_document(self) -> Self:
        if (
            self.doc_id != f"KEP-{self.kep_id}"
            or self.valid_from_ts >= self.valid_to_ts
        ):
            raise ValueError("inconsistent KEP identity or interval")
        readme = Path(canonical_relative_source_path(self.file_path))
        yaml_path = Path(canonical_relative_source_path(self.kep_yaml_path))
        if readme.name != "README.md" or yaml_path != readme.with_name("kep.yaml"):
            raise ValueError("KEP paths must name sibling README.md and kep.yaml")
        return self


class FrozenSnapshotManifest(FrozenModel):
    schema_version: Literal[1]
    snapshot_id: Nonblank
    source_repo: Nonblank
    doc_commit_sha: GitSha
    doc_commit_ts: Timestamp
    raw_root: Nonblank
    default_target_code: FrozenTargetCode
    documents: Annotated[tuple[FrozenDocumentEntry, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def check_snapshot(self) -> Self:
        canonical_relative_source_path(self.raw_root)
        if len({doc.doc_id for doc in self.documents}) != len(self.documents):
            raise ValueError("duplicate (snapshot_id, doc_id) observation")
        for doc in self.documents:
            if (doc.repo, doc.doc_commit_sha) != (
                self.source_repo,
                self.doc_commit_sha,
            ):
                raise ValueError(
                    "document repository and commit must match the snapshot"
                )
        return self


class ParsedKepMetadata(FrozenModel):
    kep_id: KepNumber
    title: Nonblank
    kep_status: KepStatus
    stage: Nonblank
    latest_milestone: Nonblank
    see_also: tuple[KepId, ...] = ()
    supersedes: tuple[KepId, ...] = ()
    superseded_by: tuple[KepId, ...] = ()


class ParsedChild(FrozenModel):
    start_char: int
    end_char: int
    line_start: LineNumber
    line_end: LineNumber
    content: Nonblank


class ParsedSection(FrozenModel):
    headings: tuple[str, ...]
    section_role: SectionRole
    line_start: LineNumber
    line_end: LineNumber
    content: Nonblank
    children: tuple[ParsedChild, ...]

    @property
    def section_path(self) -> str:
        return " > ".join(self.headings)


class ParsedKepDocument(FrozenModel):
    entry: FrozenDocumentEntry
    metadata: ParsedKepMetadata
    readme_bytes: bytes
    kep_yaml_bytes: bytes
    sections: tuple[ParsedSection, ...]
    excluded_line_ranges: tuple[tuple[int, int], ...]


class FrozenObservation(FrozenModel):
    observation_id: str
    snapshot_id: Nonblank
    doc_commit_ts: Timestamp
    doc_id: KepId
    kep_id: KepNumber
    repo: Nonblank
    doc_commit_sha: GitSha
    file_path: Nonblank
    blob_sha: GitSha
    kep_yaml_blob_sha: GitSha
    kep_status: KepStatus
    title: Nonblank
    stage: Nonblank
    latest_milestone: Nonblank
    see_also: tuple[KepId, ...]
    supersedes: tuple[KepId, ...]
    superseded_by: tuple[KepId, ...]
    synthetic: bool
    valid_from_ts: Timestamp
    declared_valid_to_ts: Timestamp
    physical_document_id: str
    physical_revision_id: str

    @classmethod
    def from_document(
        cls,
        manifest: FrozenSnapshotManifest,
        document: ParsedKepDocument,
        physical_document_id: str,
        physical_revision_id: str,
    ) -> Self:
        entry = document.entry
        identity = (
            manifest.snapshot_id,
            entry.doc_id,
            entry.file_path,
            entry.blob_sha,
            entry.kep_yaml_blob_sha,
            document.metadata.kep_status,
            entry.valid_from_ts,
            entry.valid_to_ts,
        )
        observation_id = hashlib.sha256(
            json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest()
        return cls(
            observation_id=observation_id,
            snapshot_id=manifest.snapshot_id,
            doc_commit_ts=manifest.doc_commit_ts,
            doc_id=entry.doc_id,
            repo=entry.repo,
            doc_commit_sha=entry.doc_commit_sha,
            file_path=entry.file_path,
            blob_sha=entry.blob_sha,
            kep_yaml_blob_sha=entry.kep_yaml_blob_sha,
            synthetic=entry.synthetic,
            valid_from_ts=entry.valid_from_ts,
            declared_valid_to_ts=entry.valid_to_ts,
            physical_document_id=physical_document_id,
            physical_revision_id=physical_revision_id,
            **document.metadata.model_dump(),
        )


class PublishedObservation(FrozenObservation):
    valid_to_ts: Timestamp
    closed_at_ts: Timestamp | None = None


class IngestDocReport(FrozenModel):
    doc_id: KepId
    observation_id: str
    physical_document_id: str
    physical_revision_id: str
    reused: bool


class IngestSnapshotResult(FrozenModel):
    snapshot_id: str
    documents: tuple[IngestDocReport, ...]

    @property
    def reused(self) -> int:
        return sum(document.reused for document in self.documents)

    @property
    def created(self) -> int:
        return len(self.documents) - self.reused


def git_blob_sha(data: bytes) -> str:
    header = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


def _frozen_file(root: Path, relative_path: str, expected_sha: str) -> bytes:
    path = (root / relative_path).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError(
            f"snapshot path escapes raw_root or is not a file: {relative_path}"
        )
    data = path.read_bytes()
    if git_blob_sha(data) != expected_sha:
        raise ValueError(f"Git blob mismatch: {relative_path}")
    return data


def _relation_ids(values: object) -> tuple[str, ...]:
    if not isinstance(values, list):
        raise TypeError("KEP relations must be YAML sequences")
    ids: dict[str, None] = {}
    for value in values:
        if type(value) not in (str, int):
            raise ValueError("invalid KEP relation ID")
        match = re.fullmatch(r"(?:KEP-)?([0-9]+)", str(value))
        if not match:
            match = re.fullmatch(r"/keps/[^/]+/([0-9]+)(?:-[^/]+)?/?", str(value))
        if not match:
            raise ValueError("invalid KEP relation ID")
        ids[f"KEP-{match[1]}"] = None
    return tuple(ids)


def read_frozen_bytes(
    raw_root: Path, entry: FrozenDocumentEntry
) -> tuple[bytes, bytes]:
    """Read and verify both Git blobs before parsing either one."""
    root = raw_root.resolve(strict=True)
    entry = FrozenDocumentEntry.model_validate(entry)
    readme = _frozen_file(root, entry.file_path, entry.blob_sha)
    yaml_bytes = _frozen_file(root, entry.kep_yaml_path, entry.kep_yaml_blob_sha)
    return readme, yaml_bytes


def parse_kep_metadata(
    entry: FrozenDocumentEntry, yaml_bytes: bytes
) -> ParsedKepMetadata:
    try:
        data = yaml.safe_load(yaml_bytes)
        if not isinstance(data, dict) or str(data.get("kep-number")) != entry.kep_id:
            raise ValueError(f"kep-number mismatch for {entry.doc_id}")
        return ParsedKepMetadata.model_validate(
            {
                "kep_id": entry.kep_id,
                "title": data.get("title"),
                "kep_status": data.get("status"),
                "stage": data.get("stage"),
                "latest_milestone": data.get("latest-milestone"),
                "see_also": _relation_ids(data.get("see-also", [])),
                "supersedes": _relation_ids(data.get("replaces", [])),
                "superseded_by": _relation_ids(data.get("superseded-by", [])),
            }
        )
    except (TypeError, yaml.YAMLError) as exc:
        raise ValueError(f"invalid kep.yaml for {entry.doc_id}") from exc


def read_frozen_document(
    raw_root: Path, entry: FrozenDocumentEntry
) -> tuple[bytes, ParsedKepMetadata]:
    readme, yaml_bytes = read_frozen_bytes(raw_root, entry)
    return readme, parse_kep_metadata(entry, yaml_bytes)


class StrataStatus(StrEnum):
    OK = "OK"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    CONFLICT_DETECTED = "CONFLICT_DETECTED"
    EXPIRED_OR_DRAFT_ONLY = "EXPIRED_OR_DRAFT_ONLY"
    AUTH_OR_SERVICE_ERROR = "AUTH_OR_SERVICE_ERROR"


QueryMode = Literal["auto", "active", "history"]
DisplayPolicy = Literal["active", "history"]
RecallReason = Literal["direct_match", "see_also_1hop", "superseded_by"]
_Count = Annotated[StrictInt, Field(ge=0)]


def normalize_relative_posix_path(path: str) -> str:
    while path.startswith("./"):
        path = path[2:]
    if (
        not path
        or "\\" in path
        or any(part in {"", ".", ".."} for part in path.split("/"))
        or any(char.isspace() or category(char) == "Cc" for char in path)
    ):
        raise ValueError("expected a relative POSIX path")
    return path


def _normalize_paths(paths: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(normalize_relative_posix_path(path) for path in paths)


class ProbeDesignConstraintsRequest(FrozenModel):
    file_paths: Annotated[tuple[Nonblank, ...], Field(max_length=64)]

    _paths = field_validator("file_paths")(_normalize_paths)


class ProbeConstraintItem(FrozenModel):
    kep_id: KepId
    title: Nonblank
    stage: Nonblank
    latest_milestone: Nonblank
    matched_paths: tuple[Nonblank, ...]


class ProbeDesignConstraintsResponse(FrozenModel):
    status: Literal["OK", "AUTH_OR_SERVICE_ERROR"]
    target_commit: GitSha
    constraints: tuple[ProbeConstraintItem, ...] = ()

    @model_validator(mode="after")
    def check_status(self) -> Self:
        if self.status == StrataStatus.AUTH_OR_SERVICE_ERROR and self.constraints:
            raise ValueError("error responses must have empty constraints")
        return self


class QueryDesignContextRequest(FrozenModel):
    decision_question: Annotated[Nonblank, Field(max_length=4096)]
    symbols: Annotated[
        tuple[Annotated[Nonblank, Field(max_length=128)], ...], Field(max_length=32)
    ] = ()
    file_paths: Annotated[tuple[Nonblank, ...], Field(max_length=32)] = ()
    mode: QueryMode = "auto"

    _paths = field_validator("file_paths")(_normalize_paths)


class EvidenceItem(FrozenModel):
    doc_id: KepId
    repo: Nonblank
    doc_commit_sha: GitSha
    file_path: Nonblank
    blob_sha: GitSha
    section_path: Nonblank
    section_role: SectionRole
    line_start: LineNumber
    line_end: LineNumber
    kep_status: KepStatus
    stage: Nonblank
    latest_milestone: Nonblank
    recall_reason: RecallReason
    content: Nonblank
    is_current_at_target: bool

    _path = field_validator("file_path")(normalize_relative_posix_path)

    @model_validator(mode="after")
    def check_range(self) -> Self:
        if self.line_start > self.line_end:
            raise ValueError("invalid source line range")
        return self


class QueryMetrics(FrozenModel):
    router_used: bool = False
    router_tokens: _Count = 0
    verifier_tokens: _Count = 0
    latency_ms: _Count = 0


class QueryDesignContextResponse(FrozenModel):
    status: StrataStatus
    target_commit: GitSha
    evidences: Annotated[tuple[EvidenceItem, ...], Field(max_length=3)] = ()
    conflict_summary: Nonblank | None = None
    missing_decision: Nonblank | None = None
    metrics: QueryMetrics

    @model_validator(mode="after")
    def check_status(self) -> Self:
        n = len(self.evidences)
        summary = self.conflict_summary is not None
        missing = self.missing_decision is not None
        match self.status:
            case StrataStatus.OK:
                valid = n > 0 and not summary and not missing
            case StrataStatus.CONFLICT_DETECTED:
                valid = n == 2 and summary and not missing
            case (
                StrataStatus.INSUFFICIENT_EVIDENCE | StrataStatus.EXPIRED_OR_DRAFT_ONLY
            ):
                valid = n == 0 and not summary and missing
            case StrataStatus.AUTH_OR_SERVICE_ERROR:
                valid = n == 0 and not summary and not missing
        if not valid:
            raise ValueError("response fields do not match the status")
        return self


class ObservationDependency(FrozenModel):
    doc_id: KepId
    physical_document_id: Nonblank
    physical_revision_id: Nonblank
    observation_id: Nonblank

    @classmethod
    def from_observation(cls, observation: PublishedObservation) -> Self:
        return cls(
            doc_id=observation.doc_id,
            physical_document_id=observation.physical_document_id,
            physical_revision_id=observation.physical_revision_id,
            observation_id=observation.observation_id,
        )


def unique_dependencies(
    dependencies: Iterable[ObservationDependency],
) -> tuple[ObservationDependency, ...]:
    return tuple(
        sorted(
            set(dependencies),
            key=lambda dep: (
                dep.doc_id,
                dep.physical_document_id,
                dep.physical_revision_id,
                dep.observation_id,
            ),
        )
    )


class ProbeMetadataRecord(FrozenModel):
    doc_id: KepId
    title: Nonblank
    kep_status: KepStatus
    stage: Nonblank
    latest_milestone: Nonblank
    is_superseded: bool
    dependency: ObservationDependency


class ScoredChild(FrozenModel):
    chunk_id: Nonblank
    document_id: Nonblank
    revision_id: Nonblank
    parent_id: Nonblank
    observation_id: Nonblank
    doc_id: KepId
    kep_status: KepStatus
    stage: Nonblank
    latest_milestone: Nonblank
    is_superseded: bool
    section_role: SectionRole
    rerank_score: Annotated[float, Field(allow_inf_nan=False)]
    dense_score: float | None = None
    bm25_score: float | None = None
    fusion_score: float | None = None


class SearchChildrenResult(FrozenModel):
    children: tuple[ScoredChild, ...]
    reference_dependencies: tuple[ObservationDependency, ...] = ()


class ParentRef(FrozenModel):
    document_id: Nonblank
    revision_id: Nonblank
    parent_id: Nonblank
    observation_id: Nonblank


class RankedParentEvidence(FrozenModel):
    ref: ParentRef
    item: EvidenceItem
    score: Annotated[float, Field(allow_inf_nan=False)]
    is_superseded: bool
    dependency: ObservationDependency
    authorized_see_also: tuple[KepId, ...] = ()
    authorized_superseded_by: tuple[KepId, ...] = ()


class FetchParentsResult(FrozenModel):
    parents: tuple[RankedParentEvidence, ...]
    reference_dependencies: tuple[ObservationDependency, ...] = ()


class RelatedExpansionResult(FrozenModel):
    parents: tuple[RankedParentEvidence, ...]
    dependencies: tuple[ObservationDependency, ...] = ()


class ReadContextStamp(FrozenModel):
    scope_hash: Nonblank
    target_commit: GitSha
    target_commit_ts: Timestamp
    target_version: Nonblank
    epochs: tuple[tuple[str, int], ...]
    corpus_generation: int
    request_mode: QueryMode | None = None
    display_policy: DisplayPolicy | None = None


class ProbeExecution(FrozenModel):
    response: ProbeDesignConstraintsResponse
    dependencies: tuple[ObservationDependency, ...]
    stamp: ReadContextStamp | None = None
    cache_status: Literal["HIT", "MISS", "BYPASSED"] = "BYPASSED"

    @model_validator(mode="after")
    def check_receipt(self) -> Self:
        invalid = self.response.status == StrataStatus.AUTH_OR_SERVICE_ERROR
        if invalid and (
            self.stamp is not None
            or self.dependencies
            or self.cache_status != "BYPASSED"
        ):
            raise ValueError("error receipts must not carry read context")
        if not invalid and self.stamp is None:
            raise ValueError("business receipts require a read context")
        return self


class QueryExecution(FrozenModel):
    response: QueryDesignContextResponse
    dependencies: tuple[ObservationDependency, ...]
    stamp: ReadContextStamp | None = None
    cache_status: Literal["HIT", "MISS", "BYPASSED"] = "BYPASSED"

    @model_validator(mode="after")
    def check_receipt(self) -> Self:
        invalid = self.response.status is StrataStatus.AUTH_OR_SERVICE_ERROR
        if invalid and (
            self.stamp is not None
            or self.dependencies
            or self.cache_status != "BYPASSED"
        ):
            raise ValueError("error receipts must not carry read context")
        if not invalid and self.stamp is None:
            raise ValueError("business receipts require a read context")
        return self


def parse_milestone_version(value: str | None) -> tuple[int, int, int] | None:
    if value is None:
        return None
    match = re.fullmatch(r"v?([0-9]+)\.([0-9]+)(?:\.([0-9]+))?", value)
    if match is None:
        return None
    try:
        return int(match[1]), int(match[2]), int(match[3] or "0")
    except ValueError:
        return None


def is_active_kep(
    *,
    kep_status: str,
    latest_milestone: str | None,
    target_version: str | None,
    is_superseded: bool,
) -> bool:
    if kep_status != "implemented" or is_superseded:
        return False
    milestone = parse_milestone_version(latest_milestone)
    target = parse_milestone_version(target_version)
    return milestone is not None and target is not None and milestone <= target


_KEP_REFERENCE = re.compile(
    r"(?<![A-Za-z0-9_])KEP-(?P<prefixed>[0-9]+)(?![A-Za-z0-9_])"
    r"(?P<parallel>(?:\s*/\s*(?:KEP-)?[0-9]+(?![A-Za-z0-9_]))*)"
    r"|(?<![A-Za-z0-9_])(?P<slug>[0-9]+)-[a-z][a-z0-9-]*"
    r"|(?:/|\.\./)keps/[^/\s)]+/(?P<path>[0-9]+)(?![0-9])",
    re.IGNORECASE | re.ASCII,
)


def extract_all_kep_references(text: str) -> frozenset[str]:
    numbers = set()
    for match in _KEP_REFERENCE.finditer(text):
        numbers.add(match["prefixed"] or match["slug"] or match["path"])
        numbers.update(re.findall(r"[0-9]+", match["parallel"] or ""))
    return frozenset(f"KEP-{number}" for number in numbers)


def find_referenced_kep_ids(
    text: str, candidate_kep_ids: Collection[str]
) -> frozenset[str]:
    candidates = set(candidate_kep_ids)
    references = set(extract_all_kep_references(text))
    for kep_id in candidates - references:
        match = re.fullmatch(r"KEP-([0-9]+)", kep_id)
        if match and re.search(rf"(?<![A-Za-z0-9_]){match[1]}(?![A-Za-z0-9_])", text):
            references.add(kep_id)
    return frozenset(references & candidates)
