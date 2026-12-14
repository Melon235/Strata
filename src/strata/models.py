"""Public Personal MCP contracts and persisted document identities."""

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    model_validator,
)

from strata.paths import relative_path, validate_pattern

RelativePosixPath = Annotated[StrictStr, AfterValidator(relative_path)]
PathPattern = Annotated[StrictStr, AfterValidator(validate_pattern)]
Nonblank = Annotated[StrictStr, Field(pattern=r"\S")]
TokenBudget = Annotated[StrictInt, Field(ge=100, le=16000)]
Sha256 = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]
SectionRole = Literal["normative", "rejected_alternatives"]
DocStatus = Literal["active", "draft", "deprecated", "superseded"]
Mode = Literal["auto", "active", "history"]
RecallReason = Literal["direct_match", "superseded_by", "see_also_1hop"]


class FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class StrataStatus(StrEnum):
    OK = "OK"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    EXPIRED_OR_DRAFT_ONLY = "EXPIRED_OR_DRAFT_ONLY"
    SERVICE_ERROR = "SERVICE_ERROR"


class DocumentMetadata(FrozenModel):
    doc_id: Nonblank
    file_path: RelativePosixPath
    content_sha256: Sha256
    title: Nonblank
    doc_status: DocStatus
    raw_status: Nonblank
    version: StrictStr = ""
    applies_to: tuple[PathPattern, ...] = ()
    see_also: tuple[Nonblank, ...] = ()
    supersedes: tuple[Nonblank, ...] = ()
    superseded_by: tuple[Nonblank, ...] = ()

    @property
    def is_current(self) -> bool:
        return self.doc_status == "active" and not self.superseded_by


class StoredDocument(DocumentMetadata):
    metadata_hash: Sha256
    physical_document_id: Annotated[StrictStr, Field(pattern=r"^doc_[0-9a-f]{64}$")]
    physical_revision_id: Annotated[StrictStr, Field(pattern=r"^rev_[0-9a-f]{64}$")]
    pipeline_fingerprint: Sha256
    published: bool = False

    @property
    def physical_pair(self) -> tuple[str, str]:
        return self.physical_document_id, self.physical_revision_id


class ChunkAnchor(FrozenModel):
    chunk_id: Nonblank
    parent_id: Nonblank | None
    chunk_type: Literal["parent", "child"]
    section_path: Nonblank
    section_role: SectionRole
    content_sha256: Sha256
    line_start: Annotated[StrictInt, Field(ge=1)]
    line_end: Annotated[StrictInt, Field(ge=1)]

    @model_validator(mode="after")
    def check_anchor(self) -> Self:
        if self.line_end < self.line_start or (self.chunk_type == "child") != (
            self.parent_id is not None
        ):
            raise ValueError("invalid chunk anchor")
        return self


class ProbeDesignConstraintsRequest(FrozenModel):
    file_paths: Annotated[
        tuple[RelativePosixPath, ...], Field(min_length=1, max_length=20)
    ]


class ProbeConstraintItem(FrozenModel):
    doc_id: str
    title: str
    file_path: RelativePosixPath
    doc_status: DocStatus
    version: str
    matched_paths: tuple[RelativePosixPath, ...]


class ProbeDesignConstraintsResponse(FrozenModel):
    status: Literal[StrataStatus.OK, StrataStatus.SERVICE_ERROR]
    constraints: tuple[ProbeConstraintItem, ...] = ()


class QueryDesignContextRequest(FrozenModel):
    decision_question: Annotated[Nonblank, Field(max_length=1024)]
    file_paths: Annotated[tuple[RelativePosixPath, ...], Field(max_length=20)] = ()
    symbols: Annotated[tuple[Nonblank, ...], Field(max_length=20)] = ()
    mode: Mode = "auto"
    include_alternatives: StrictBool | None = None
    token_budget: TokenBudget | None = None


class EvidenceItem(FrozenModel):
    doc_id: str
    title: str
    file_path: RelativePosixPath
    content_sha256: Sha256
    section_path: str
    section_role: SectionRole
    line_start: int
    line_end: int
    doc_status: DocStatus
    version: str
    is_current: bool
    recall_reason: RecallReason
    content: str


class QueryDesignContextResponse(FrozenModel):
    status: StrataStatus
    evidences: Annotated[tuple[EvidenceItem, ...], Field(max_length=3)] = ()

    @model_validator(mode="after")
    def check_status(self) -> Self:
        if (self.status is StrataStatus.OK) != bool(self.evidences):
            raise ValueError("response evidence disagrees with status")
        return self


class DocumentResult(FrozenModel):
    doc_id: str
    file_path: str
    action: Literal["created", "updated", "reused", "metadata_updated", "deleted"]
