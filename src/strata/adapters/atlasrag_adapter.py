"""Own the PostgreSQL and AtlasRAG operations for a frozen Strata corpus."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from typing import Literal, cast

from atlasrag.application.document_build import DocumentBuildRunner
from atlasrag.application.index_sync import DocumentRecoveryRunner
from atlasrag.config.fingerprint import pipeline_fingerprint
from atlasrag.config.models import RuntimeConfig
from atlasrag.domain.base import validate_domain_id
from atlasrag.domain.enums import (
    CandidateOrdering,
    EvidenceType,
    RetrievalBranch,
    RetrievalBranchStatus,
    RetrievalChunkType,
)
from atlasrag.domain.errors import CanonicalDataError, DependencyUnavailableError
from atlasrag.domain.evidence import EvidenceRef
from atlasrag.domain.indexing.models import StrataMetadataProjection
from atlasrag.domain.ingestion.chunks import ChunkType
from atlasrag.domain.ingestion.source import (
    CandidateBuildContext,
    SourceFile,
    derive_document_id,
    derive_revision_id,
)
from atlasrag.domain.mcp import (
    EffectiveAuthorizationScope,
    McpReasonCode,
    McpScopeDeniedError,
    PrincipalContext,
)
from atlasrag.domain.requests import StrataScopeFilter
from atlasrag.domain.retrieval import (
    CandidateScores,
    RetrievalBranchResult,
    RetrievalCandidate,
)
from atlasrag.graphs.indexing.contracts import BuildRequest
from atlasrag.mcp.auth import McpAuthenticationError
from atlasrag.mcp.revalidation import McpEpochRevokedError, McpEpochUnavailableError
from atlasrag.providers.embedding.base import EmbeddingProvider
from atlasrag.providers.index.milvus import MilvusIndexProvider
from atlasrag.providers.index.projection import MilvusRevisionProjection
from atlasrag.providers.index.schema import MILVUS_SCHEMA_VERSION_V2_ACL
from atlasrag.providers.parsing.docling import DoclingParser
from atlasrag.providers.parsing.mineru import MinerUParser
from atlasrag.providers.parsing.routing import ParserRouter
from atlasrag.providers.parsing.text import TextParser
from atlasrag.providers.reranker.base import RerankerProvider
from atlasrag.repositories.postgres.documents import DocumentRepository
from atlasrag.repositories.postgres.domain_security import DomainSecurityRepository
from atlasrag.repositories.postgres.locks import PostgresAdvisoryLockManager
from atlasrag.repositories.postgres.pool import PostgresPool
from atlasrag.repositories.postgres.records import IngestionStatus, StoredDocument
from atlasrag.repositories.postgres.runtime_metadata import RuntimeMetadataRepository
from atlasrag.repositories.postgres.uow import PostgresUnitOfWork
from atlasrag.services.indexing.build import BuildResources, settled_operation
from atlasrag.services.ingestion.chunking import ChunkingProfile
from atlasrag.services.ingestion.mapping import (
    map_chunks_from_stored,
    map_current_document_from_stored,
)
from atlasrag.services.local_evidence.fusion import fuse
from atlasrag.services.local_evidence.parent_context import ParentContextService
from atlasrag.services.local_evidence.ports import QueryEmbeddingProvider
from atlasrag.services.local_evidence.profile import LocalEvidenceProfile
from atlasrag.services.local_evidence.reranking import RerankerService
from atlasrag.services.local_evidence.retrieval import BM25Retriever, DenseRetriever
from atlasrag.services.local_evidence.scope import (
    PublishedRevisionSet,
    PublishedRevisionSnapshotService,
    RetrievalFilterCompiler,
    RetrievalScopeBuilder,
)
from atlasrag.services.sync.current_repair import (
    CurrentIndexRepairService,
    CurrentRepairOutcome,
)
from atlasrag.services.sync.models import (
    BuildExecutionSummary,
    DeletionSummary,
    GlobalSafetyResult,
    RecoveryBoundary,
    RecoveryTarget,
    ServingSafety,
)
from atlasrag.services.sync.recovery import DocumentRecoveryService
from atlasrag.services.sync.verification import (
    GlobalKnowledgeVerificationService,
    expected_current_projection,
)
from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from pydantic import TypeAdapter

from strata.auth import ReadContext, StrataAuthenticator
from strata.config import TargetSnapshotContext
from strata.ingestion.kep_parser import (
    CHUNKER_VERSION,
    PARSER_VERSION,
    KepMarkdownParser,
    build_kep_chunks,
    canonical_kep_document,
)
from strata.ingestion.schema import apply_strata_schema
from strata.models import (
    KEP_CLASSIFICATION,
    KEP_DOMAIN,
    OPEN_ENDED_TS,
    EvidenceItem,
    FetchParentsResult,
    FrozenObservation,
    FrozenSnapshotManifest,
    IngestDocReport,
    KepId,
    ObservationDependency,
    ParentRef,
    ParsedKepDocument,
    ProbeMetadataRecord,
    PublishedObservation,
    RankedParentEvidence,
    RecallReason,
    RelatedExpansionResult,
    ScoredChild,
    SearchChildrenResult,
    SectionRole,
    Timestamp,
    find_referenced_kep_ids,
    is_active_kep,
    unique_dependencies,
)
from strata.pipeline.budget import select_parent_refs

ProvenanceRow = tuple[str, str | None, str, str, str, str, int, int]

PROJECTION_FORMAT_VERSION = "strata-projection-v1"
_PROJECTION_BATCH = 128
_KEP_ID = TypeAdapter(KepId)
_TIMESTAMP = TypeAdapter(Timestamp)


def _now() -> datetime:
    return datetime.now(UTC)


def _new_content_path(document: ParsedKepDocument) -> str:
    entry = document.entry
    name = f"{entry.file_path}|{entry.blob_sha}|{document.metadata.kep_status}"
    return f"objects/{hashlib.sha256(name.encode()).hexdigest()}/README.md"


def _write_source(root: Path, relative_path: str, content: bytes) -> SourceFile:
    destination = root / relative_path
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.resolve() != destination:
        raise ValueError("materialized object path must not be a symlink")
    if destination.exists() and destination.read_bytes() != content:
        raise ValueError("materialized README bytes differ from their content key")
    if not destination.exists():
        with NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(content)
                stream.close()
                temporary.replace(destination)
            finally:
                temporary.unlink(missing_ok=True)
    return SourceFile.from_knowledge_directory(root, relative_path)


class ObservationConflict(ValueError):
    """The requested observation conflicts with frozen or published facts."""


def match_frozen_observation(
    observation: FrozenObservation, persisted: Mapping[str, object]
) -> None:
    fields = observation.model_dump(
        exclude={"physical_document_id", "physical_revision_id"}
    )
    frozen = FrozenObservation.model_validate(
        {name: persisted[name] for name in FrozenObservation.model_fields}
    )
    if fields != frozen.model_dump(
        exclude={"physical_document_id", "physical_revision_id"}
    ):
        raise ObservationConflict(
            "conflicting frozen metadata for (snapshot_id, doc_id)"
        )


async def _existing(
    conn: AsyncConnection[DictRow], observation: FrozenObservation
) -> DictRow | None:
    row = await (
        await conn.execute(
            "SELECT * FROM strata_observations WHERE snapshot_id=%s AND doc_id=%s",
            (observation.snapshot_id, observation.doc_id),
        )
    ).fetchone()
    if row is not None:
        match_frozen_observation(observation, row)
    return row


async def _has_published(conn: AsyncConnection[DictRow], document_id: str) -> bool:
    row = await (
        await conn.execute(
            "SELECT 1 FROM strata_observations WHERE physical_document_id=%s AND published LIMIT 1",
            (document_id,),
        )
    ).fetchone()
    return row is not None


async def _lock_acl(conn: AsyncConnection[DictRow], doc_id: str) -> DictRow:
    await conn.execute(
        "INSERT INTO strata_kep_acl (doc_id) VALUES (%s) ON CONFLICT (doc_id) DO NOTHING",
        (doc_id,),
    )
    row = await (
        await conn.execute(
            "SELECT * FROM strata_kep_acl WHERE doc_id=%s FOR UPDATE",
            (doc_id,),
        )
    ).fetchone()
    if row is None:
        raise CanonicalDataError
    if (row["domain_id"], row["classification_rank"]) != (
        KEP_DOMAIN,
        KEP_CLASSIFICATION,
    ):
        raise ValueError("Strata P1.1 uses a fixed domain and classification")
    return row


async def _predecessor(
    conn: AsyncConnection[DictRow], pending: FrozenObservation
) -> DictRow | None:
    overlaps = await (
        await conn.execute(
            """
        SELECT * FROM strata_observations
        WHERE doc_id=%s AND published
          AND valid_from_ts < %s AND valid_to_ts > %s
        """,
            (pending.doc_id, pending.declared_valid_to_ts, pending.valid_from_ts),
        )
    ).fetchall()
    if not overlaps:
        return None
    old = overlaps[0]
    if (
        len(overlaps) != 1
        or old["closed_at_ts"] is not None
        or old["valid_to_ts"] != OPEN_ENDED_TS
        or old["valid_from_ts"] >= pending.valid_from_ts
        or old["doc_commit_ts"] >= pending.doc_commit_ts
    ):
        raise ObservationConflict(
            "overlapping observations require a unique open predecessor and a newer snapshot"
        )
    return old


async def _record_envelope(
    conn: AsyncConnection[DictRow], document_id: str
) -> tuple[int, int]:
    row = await (
        await conn.execute(
            """
        UPDATE strata_content_versions AS v
        SET state='READY', envelope_valid_from_ts=sub.lo, envelope_valid_to_ts=sub.hi
        FROM (
            SELECT min(valid_from_ts) AS lo, max(valid_to_ts) AS hi
            FROM strata_observations WHERE physical_document_id=%s AND published
        ) AS sub
        WHERE v.physical_document_id=%s AND sub.lo IS NOT NULL
        RETURNING envelope_valid_from_ts, envelope_valid_to_ts
        """,
            (document_id, document_id),
        )
    ).fetchone()
    if row is None:
        raise CanonicalDataError
    return row["envelope_valid_from_ts"], row["envelope_valid_to_ts"]


@asynccontextmanager
async def _transaction(pool: PostgresPool) -> AsyncIterator[AsyncConnection[DictRow]]:
    conn = await pool.getconn()
    try:
        async with conn.transaction():
            yield conn
    finally:
        await settled_operation(pool.putconn(conn))


class PgStrataMetadata:
    """Recompute the envelope and each child's role from canonical PG rows."""

    def __init__(self, pool: PostgresPool, observation_id: str | None = None) -> None:
        self._pool = pool
        self._pending = observation_id

    async def load(
        self,
        document_id: str,
        revision_id: str,
        chunk_ids: tuple[str, ...],
        *,
        published: bool,
    ) -> dict[str, StrataMetadataProjection]:
        async with _transaction(self._pool) as conn:
            rows = await (
                await conn.execute(
                    """
                SELECT v.physical_revision_id, v.doc_id, v.kep_status, e.lo, e.hi,
                       p.chunk_id, p.section_role
                FROM strata_content_versions AS v
                CROSS JOIN LATERAL (
                    SELECT min(o.valid_from_ts) AS lo, max(o.valid_to_ts) AS hi
                    FROM strata_observations AS o
                    WHERE o.physical_document_id=v.physical_document_id
                      AND o.physical_revision_id=v.physical_revision_id
                      AND (o.published OR o.observation_id=%s)
                ) AS e
                LEFT JOIN strata_chunk_provenance AS p
                  ON p.physical_document_id=v.physical_document_id
                 AND p.physical_revision_id=v.physical_revision_id AND p.chunk_type='child'
                WHERE v.physical_document_id=%s
                """,
                    (None if published else self._pending, document_id),
                )
            ).fetchall()
        if not rows and (published or self._pending is None):
            return {}
        if (
            not rows
            or {row["chunk_id"] for row in rows} != set(chunk_ids)
            or rows[0]["physical_revision_id"] != revision_id
            or rows[0]["lo"] is None
        ):
            raise CanonicalDataError
        return {
            row["chunk_id"]: StrataMetadataProjection(
                doc_id=row["doc_id"],
                kep_status=row["kep_status"],
                section_role=row["section_role"],
                valid_from_ts=row["lo"],
                valid_to_ts=row["hi"],
            )
            for row in rows
        }


@dataclass(frozen=True)
class AuthorizedObservations:
    published: PublishedRevisionSet
    observations: Mapping[tuple[str, str], PublishedObservation]
    epochs: Mapping[str, int]

    @property
    def by_doc_id(self) -> dict[str, PublishedObservation]:
        return {
            observation.doc_id: observation
            for observation in self.observations.values()
        }

    def require(
        self, document_id: str, revision_id: str, observation_id: str
    ) -> PublishedObservation:
        observation = self.observations.get((document_id, revision_id))
        if observation is None or observation.observation_id != observation_id:
            raise McpEpochRevokedError
        return observation


def _reference_check(
    text: str,
    source: PublishedObservation,
    authorized: Mapping[str, PublishedObservation],
) -> tuple[bool, tuple[ObservationDependency, ...]]:
    raw_relations = {*source.see_also, *source.supersedes, *source.superseded_by}
    references = find_referenced_kep_ids(text, raw_relations)
    if references.difference(authorized):
        return False, (ObservationDependency.from_observation(source),)
    return True, tuple(
        ObservationDependency.from_observation(authorized[doc_id])
        for doc_id in sorted(references)
    )


def _branch(
    branch: RetrievalBranch, candidates: tuple[RetrievalCandidate, ...]
) -> RetrievalBranchResult:
    return RetrievalBranchResult(
        branch=branch,
        status=RetrievalBranchStatus.OK if candidates else RetrievalBranchStatus.EMPTY,
        candidates=candidates,
    )


def _check_candidate_identity(
    left: RetrievalCandidate, right: RetrievalCandidate
) -> None:
    if left.model_dump(exclude={"scores"}) != right.model_dump(exclude={"scores"}):
        raise CanonicalDataError


def _merge_dense_queries(
    branches: Sequence[RetrievalBranchResult], *, rrf_k: int
) -> RetrievalBranchResult:
    scores: dict[str, float] = {}
    best: dict[str, tuple[int, RetrievalCandidate]] = {}
    for branch in branches:
        for rank, candidate in enumerate(branch.candidates, start=1):
            key = candidate.chunk_id
            scores[key] = scores.get(key, 0) + 1 / (rrf_k + rank)
            previous = best.get(key)
            if previous is not None:
                _check_candidate_identity(previous[1], candidate)
            if previous is None or rank < previous[0]:
                best[key] = (rank, candidate)
    ordered = sorted(best, key=lambda key: (-scores[key], best[key][0], key))
    return _branch(RetrievalBranch.DENSE, tuple(best[key][1] for key in ordered))


async def _literal_symbol_candidates(
    conn: AsyncConnection[DictRow],
    *,
    published: PublishedRevisionSet,
    symbols: Sequence[str],
    roles: Sequence[SectionRole],
    limit: int,
) -> tuple[RetrievalCandidate, ...]:
    if not symbols:
        return ()
    rows = await (
        await conn.execute(
            """
            SELECT c.chunk_id, c.document_id, c.revision_id, c.parent_id, c.content
            FROM chunks AS c
            JOIN strata_chunk_provenance AS p
              ON (c.document_id, c.revision_id, c.chunk_id) =
                 (p.physical_document_id, p.physical_revision_id, p.chunk_id)
            WHERE (c.document_id, c.revision_id) IN (
                SELECT * FROM unnest(%s::text[], %s::text[])
            ) AND c.chunk_type='TEXT_CHILD' AND p.chunk_type='child'
              AND p.section_role=ANY(%s)
            """,
            (
                [doc_id for doc_id, _ in published.pairs],
                [rev_id for _, rev_id in published.pairs],
                list(roles),
            ),
        )
    ).fetchall()
    patterns = tuple(
        re.compile(rf"(?<!\w){re.escape(symbol)}(?!\w)")
        for symbol in dict.fromkeys(symbols)
    )
    ranked: list[tuple[int, int, str, DictRow]] = []
    for row in rows:
        hits = [
            sum(1 for _ in pattern.finditer(row["content"])) for pattern in patterns
        ]
        total = sum(hits)
        if total:
            ranked.append(
                (-sum(count > 0 for count in hits), -total, row["chunk_id"], row)
            )
    ranked.sort(key=lambda hit: hit[:3])
    return tuple(
        RetrievalCandidate(
            chunk_id=row["chunk_id"],
            document_id=row["document_id"],
            revision_id=row["revision_id"],
            parent_id=row["parent_id"],
            chunk_type=RetrievalChunkType.TEXT_CHILD,
            retrieval_text=row["content"],
            scores=CandidateScores(),
        )
        for _, _, _, row in ranked[:limit]
    )


def _merge_lexical(
    exact: tuple[RetrievalCandidate, ...], bm25: RetrievalBranchResult
) -> RetrievalBranchResult:
    merged = {candidate.chunk_id: candidate for candidate in exact}
    for candidate in bm25.candidates:
        existing = merged.get(candidate.chunk_id)
        if existing is not None:
            _check_candidate_identity(existing, candidate)
        merged[candidate.chunk_id] = candidate
    return _branch(RetrievalBranch.BM25, tuple(merged.values()))


async def _read_chunk_provenance(
    conn: AsyncConnection[DictRow], chunk_ids: Sequence[str]
) -> dict[str, DictRow]:
    rows = await (
        await conn.execute(
            """
            SELECT p.*, c.content, c.chunk_type AS canonical_type, c.parent_id AS canonical_parent
            FROM strata_chunk_provenance AS p
            JOIN chunks AS c ON (c.document_id, c.revision_id, c.chunk_id) =
                                (p.physical_document_id, p.physical_revision_id, p.chunk_id)
            WHERE p.chunk_id=ANY(%s)
            """,
            (list(chunk_ids),),
        )
    ).fetchall()
    by_id = {row["chunk_id"]: row for row in rows}
    if len(by_id) != len(rows) or by_id.keys() != set(chunk_ids):
        raise CanonicalDataError
    return by_id


def _active_observation(observation: PublishedObservation, target_version: str) -> bool:
    return is_active_kep(
        kep_status=observation.kep_status,
        latest_milestone=observation.latest_milestone,
        target_version=target_version,
        is_superseded=bool(observation.superseded_by),
    )


def _related_observations(
    source: PublishedObservation,
    authorized: Mapping[str, PublishedObservation],
    *,
    relation: Literal["see_also", "superseded_by"],
    target_version: str,
    active_only: bool,
) -> tuple[set[str], list[ObservationDependency]]:
    dependencies = [ObservationDependency.from_observation(source)]
    targets: set[str] = set()
    visited = {source.doc_id}
    edges = source.see_also if relation == "see_also" else source.superseded_by
    pending = deque((doc_id, 1) for doc_id in edges)
    while pending:
        doc_id, depth = pending.popleft()
        if doc_id in visited or doc_id not in authorized:
            continue
        visited.add(doc_id)
        observation = authorized[doc_id]
        dependencies.append(ObservationDependency.from_observation(observation))
        if relation == "superseded_by" and observation.superseded_by:
            if depth < 5:
                pending.extend(
                    (successor, depth + 1) for successor in observation.superseded_by
                )
        elif not active_only or _active_observation(observation, target_version):
            targets.add(doc_id)
    return targets, dependencies


class AtlasRagAdapter:
    def __init__(
        self,
        *,
        postgres_dsn: str,
        pool: PostgresPool,
        index: MilvusIndexProvider,
        embedding: EmbeddingProvider,
        runtime: RuntimeConfig,
        materialized_root: Path,
        reranker: RerankerProvider | None = None,
        evidence_profile: LocalEvidenceProfile | None = None,
        parent_context: ParentContextService | None = None,
        clock: Callable[[], float] = time,
    ) -> None:
        self._dsn = postgres_dsn
        self.pool = pool
        self.index = index
        self.embedding = embedding
        self.materialized_root = materialized_root.resolve()
        self._reranker = reranker
        self._evidence_profile = evidence_profile or LocalEvidenceProfile()
        self._parent_context = parent_context or ParentContextService(self._uow)
        self._clock = clock
        self.runtime = RuntimeConfig.model_validate(runtime)
        part_i = self.runtime.part_i
        if (
            part_i.milvus_schema_version != MILVUS_SCHEMA_VERSION_V2_ACL
            or part_i.strata_parser_version != PARSER_VERSION
            or part_i.strata_chunker_version != CHUNKER_VERSION
            or part_i.strata_projection_format_version != PROJECTION_FORMAT_VERSION
        ):
            raise ValueError("Strata requires its pinned pipeline on the v2 ACL schema")
        self._fingerprint = pipeline_fingerprint(self.runtime)
        self._initialized = False
        self._initialization_lock = asyncio.Lock()
        self._build_slot = asyncio.Lock()

    @property
    def evidence_profile(self) -> LocalEvidenceProfile:
        return self._evidence_profile

    def _uow(self) -> PostgresUnitOfWork:
        return PostgresUnitOfWork(self.pool)

    async def initialize(self) -> None:
        async with self._initialization_lock:
            if self._initialized:
                return
            async with _transaction(self.pool) as conn:
                await apply_strata_schema(conn)
                await DomainSecurityRepository(conn).ensure_domain(KEP_DOMAIN)
            self._initialized = True

    @asynccontextmanager
    async def _kep_write_lock(self, doc_id: str) -> AsyncIterator[AsyncConnection[DictRow]]:
        # This dedicated session leaves the bounded vendor pool available for its
        # lease, canonical transaction and projection loader.
        digest = hashlib.sha256(f"strata_kep_write:{doc_id}".encode()).digest()
        key = int.from_bytes(digest[:8], byteorder="big", signed=True)
        conn = await AsyncConnection.connect(
            self._dsn, row_factory=dict_row, autocommit=True
        )
        try:
            await conn.execute("SELECT pg_advisory_lock(%s)", (key,))
            yield conn
        finally:
            # Closing also releases the lock after cancellation or driver errors.
            await settled_operation(conn.close())

    async def _logical_doc_id(self, document_id: str) -> str:
        async with _transaction(self.pool) as conn:
            row = await (
                await conn.execute(
                    "SELECT doc_id FROM strata_content_versions WHERE physical_document_id=%s",
                    (document_id,),
                )
            ).fetchone()
        if row is None:
            raise CanonicalDataError
        return row["doc_id"]

    def observation(
        self, manifest: FrozenSnapshotManifest, document: ParsedKepDocument
    ) -> FrozenObservation:
        doc_id = derive_document_id(_new_content_path(document))
        revision = derive_revision_id(
            doc_id,
            hashlib.sha256(document.readme_bytes).hexdigest(),
            self._fingerprint,
        )
        return FrozenObservation.from_document(manifest, document, doc_id, revision)

    async def check_frozen(self, observations: Sequence[FrozenObservation]) -> None:
        await self.initialize()
        async with _transaction(self.pool) as conn:
            for item in observations:
                await _existing(conn, item)

    async def _stage(
        self, pending: FrozenObservation, provenance: Sequence[ProvenanceRow]
    ) -> tuple[StoredDocument | None, tuple[int, int]]:
        d, r = pending.physical_document_id, pending.physical_revision_id
        async with _transaction(self.pool) as conn:
            await _lock_acl(conn, pending.doc_id)
            # Check the committed observation and overlaps before any vendor build.
            old = await _existing(conn, pending)
            if old is not None and (
                old["published"]
                or (old["physical_document_id"], old["physical_revision_id"]) != (d, r)
            ):
                raise ObservationConflict(
                    "frozen observation is already bound to another revision"
                )
            # Reserve the interval of an interrupted vendor current for its replay.
            unfinished = await (
                await conn.execute(
                    """
                    SELECT o.snapshot_id FROM strata_observations AS o
                    JOIN documents AS doc ON doc.document_id=o.physical_document_id
                    WHERE o.doc_id=%s AND NOT o.published
                      AND o.observation_id<>%s AND o.physical_document_id<>%s
                      AND doc.current_revision_id IS NOT NULL
                      AND o.valid_from_ts < %s AND o.valid_to_ts > %s
                      AND NOT EXISTS (
                          SELECT 1 FROM strata_observations AS p
                          WHERE p.physical_document_id=o.physical_document_id AND p.published
                      )
                    ORDER BY o.snapshot_id LIMIT 1
                    """,
                    (
                        pending.doc_id,
                        pending.observation_id,
                        d,
                        pending.declared_valid_to_ts,
                        pending.valid_from_ts,
                    ),
                )
            ).fetchone()
            if unfinished is not None:
                raise ObservationConflict(
                    "overlapping unfinished current: "
                    f"recover snapshot {unfinished['snapshot_id']!r} first"
                )
            await _predecessor(conn, pending)
            stored = await DocumentRepository(conn).get_by_id(d)
            await conn.execute(
                """
                INSERT INTO strata_content_versions (
                    file_path, blob_sha, kep_status, doc_id, kep_id, physical_document_id,
                    physical_revision_id, pipeline_fingerprint, envelope_valid_from_ts, envelope_valid_to_ts
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (file_path, blob_sha, kep_status) DO NOTHING
                """,
                (
                    pending.file_path,
                    pending.blob_sha,
                    pending.kep_status,
                    pending.doc_id,
                    pending.kep_id,
                    d,
                    r,
                    self._fingerprint,
                    pending.valid_from_ts,
                    pending.declared_valid_to_ts,
                ),
            )
            version = await (
                await conn.execute(
                    """
                SELECT physical_document_id, physical_revision_id, pipeline_fingerprint, doc_id, kep_id
                FROM strata_content_versions WHERE file_path=%s AND blob_sha=%s AND kep_status=%s
                """,
                    (pending.file_path, pending.blob_sha, pending.kep_status),
                )
            ).fetchone()
            if version is None or (version["doc_id"], version["kep_id"]) != (
                pending.doc_id,
                pending.kep_id,
            ):
                raise ObservationConflict("content key belongs to another KEP")
            if (
                version["physical_revision_id"] != r
                or version["pipeline_fingerprint"] != self._fingerprint
            ):
                raise ObservationConflict(
                    "content key uses different build rules and requires an explicit rebuild"
                )
            if version["physical_document_id"] != d:
                raise CanonicalDataError
            if stored is not None:
                if (stored.domain_id, stored.classification_rank) != (
                    KEP_DOMAIN,
                    KEP_CLASSIFICATION,
                ):
                    raise CanonicalDataError
                published = await _has_published(conn, d)
                if not published and stored.acl_principals:
                    raise CanonicalDataError
                if published and stored.current_revision_id not in (None, r):
                    raise ObservationConflict(
                        "published revision requires an explicit rebuild"
                    )
            if old is None:
                fields = pending.model_dump(mode="json")
                fields["valid_to_ts"] = pending.declared_valid_to_ts
                # Names come only from the closed FrozenObservation model.
                columns = ", ".join(fields)
                placeholders = ", ".join("%s" for _ in fields)
                await conn.execute(
                    f"INSERT INTO strata_observations ({columns}) VALUES ({placeholders})",
                    tuple(fields.values()),
                )
            await self._persist_provenance(conn, d, r, provenance)
            # Only this invocation's pending observation participates in the envelope.
            span = await (
                await conn.execute(
                    """
                SELECT min(valid_from_ts) AS lo, max(valid_to_ts) AS hi FROM strata_observations
                WHERE physical_document_id=%s AND physical_revision_id=%s
                  AND (published OR observation_id=%s)
                """,
                    (d, r, pending.observation_id),
                )
            ).fetchone()
            if span is None or span["lo"] is None:
                raise CanonicalDataError
            return stored, (span["lo"], span["hi"])

    @staticmethod
    async def _persist_provenance(
        conn: AsyncConnection[DictRow],
        d: str,
        r: str,
        provenance: Sequence[ProvenanceRow],
    ) -> None:
        fields = "chunk_id, parent_id, chunk_type, section_path, section_role, blob_sha, line_start, line_end"
        existing = await (
            await conn.execute(
                f"""
            SELECT {fields} FROM strata_chunk_provenance
            WHERE physical_document_id=%s AND physical_revision_id=%s
            """,
                (d, r),
            )
        ).fetchall()
        if existing:
            if {tuple(row.values()) for row in existing} != set(provenance):
                raise ObservationConflict(
                    "persisted chunk provenance differs from frozen input"
                )
            return
        async with conn.cursor() as cursor:
            await cursor.executemany(
                f"""
                INSERT INTO strata_chunk_provenance (physical_document_id, physical_revision_id, {fields})
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                [(d, r, *row) for row in provenance],
            )

    async def _publish(
        self, pending: FrozenObservation
    ) -> tuple[str | None, tuple[int, int]]:
        d, r = pending.physical_document_id, pending.physical_revision_id
        async with _transaction(self.pool) as conn:
            acl = await _lock_acl(conn, pending.doc_id)
            version = await (
                await conn.execute(
                    "SELECT * FROM strata_content_versions WHERE physical_document_id=%s FOR UPDATE",
                    (d,),
                )
            ).fetchone()
            observation = await _existing(conn, pending)
            repo = DocumentRepository(conn)
            stored = await repo.get_by_id(d)
            if (
                version is None
                or version["physical_revision_id"] != r
                or observation is None
                or observation["published"]
                or not _ready(stored, r)
            ):
                raise CanonicalDataError
            predecessor = await _predecessor(conn, pending)
            previous_d = None
            if predecessor is not None:
                previous_d = predecessor["physical_document_id"]
                await conn.execute(
                    """
                    UPDATE strata_observations SET valid_to_ts=%s, closed_at_ts=%s
                    WHERE observation_id=%s
                    """,
                    (
                        pending.valid_from_ts,
                        pending.valid_from_ts,
                        predecessor["observation_id"],
                    ),
                )
                if previous_d != d:
                    await _record_envelope(conn, previous_d)
            await repo.update_security_metadata(
                d,
                domain_id=acl["domain_id"],
                classification_rank=acl["classification_rank"],
                acl_principals=acl["acl_principals"],
                updated_at=_now(),
            )
            await conn.execute(
                "UPDATE strata_observations SET published=TRUE WHERE observation_id=%s",
                (pending.observation_id,),
            )
            envelope = await _record_envelope(conn, d)
            await conn.execute(
                "UPDATE strata_corpus_state SET generation=generation+1, updated_at=NOW() WHERE id=1"
            )
            return previous_d, envelope

    async def set_kep_acl(
        self,
        doc_id: str,
        acl_principals: Sequence[str],
        *,
        domain_id: str | None = None,
        classification_rank: int | None = None,
    ) -> None:
        """Update live logical and published physical ACLs in one UoW."""
        doc_id = _KEP_ID.validate_python(doc_id)
        if domain_id is not None:
            domain_id = validate_domain_id(domain_id)
        if isinstance(acl_principals, (str, bytes)) or any(
            not isinstance(principal, str) or not principal.strip() or "\0" in principal
            for principal in acl_principals
        ):
            raise ValueError("ACL principals must be nonempty strings")
        principals = sorted(set(acl_principals))
        if domain_id not in (None, KEP_DOMAIN) or (
            classification_rank is not None
            and (
                type(classification_rank) is not int
                or classification_rank != KEP_CLASSIFICATION
            )
        ):
            raise ValueError("Strata P1.1 uses a fixed domain and classification")
        await self.initialize()
        async with _transaction(self.pool) as conn:
            acl = await _lock_acl(conn, doc_id)
            if acl["acl_principals"] == principals:
                return
            await conn.execute(
                """
                UPDATE strata_kep_acl SET acl_principals=%s, acl_version=acl_version+1, updated_at=NOW()
                WHERE doc_id=%s
                """,
                (principals, doc_id),
            )
            rows = await (
                await conn.execute(
                    """
                SELECT v.physical_document_id FROM strata_content_versions AS v
                WHERE v.doc_id=%s AND v.state='READY' AND EXISTS (
                    SELECT 1 FROM strata_observations AS o
                    WHERE o.physical_document_id=v.physical_document_id AND o.published
                )
                ORDER BY v.physical_document_id
                """,
                    (doc_id,),
                )
            ).fetchall()
            if not rows:
                await DomainSecurityRepository(conn).bump_epochs([KEP_DOMAIN])
                return
            repo = DocumentRepository(conn)
            for row in rows:
                await repo.update_security_metadata(
                    row["physical_document_id"],
                    domain_id=KEP_DOMAIN,
                    classification_rank=KEP_CLASSIFICATION,
                    acl_principals=principals,
                    updated_at=_now(),
                )
            # The vendor trigger advances the domain epoch and advances the token
            # watermark on grant removal, in this same transaction.

    async def authorized_at(
        self,
        scope: EffectiveAuthorizationScope,
        *,
        issued_at: int,
        target_commit_ts: int,
    ) -> AuthorizedObservations:
        """Use current grants to preselect exact, previously published PG intervals."""
        scope = EffectiveAuthorizationScope.model_validate(scope)
        ts = _TIMESTAMP.validate_python(target_commit_ts)
        async with _transaction(self.pool) as conn:
            authorized, _ = await self._read_security_and_authorized(
                conn,
                scope,
                issued_at=issued_at,
                expires_at=None,
                target_commit_ts=ts,
                lock_security=True,
                clock=self._clock,
            )
        return authorized

    @staticmethod
    async def _read_security_and_authorized(
        conn: AsyncConnection[DictRow],
        scope: EffectiveAuthorizationScope,
        *,
        issued_at: int,
        expires_at: int | None,
        target_commit_ts: int,
        lock_security: bool,
        expected_epochs: Mapping[str, int] | None = None,
        expected_generation: int | None = None,
        clock: Callable[[], float],
    ) -> tuple[AuthorizedObservations, int]:
        states = await DomainSecurityRepository(conn).get_states(
            scope.effective_domains, for_share=lock_security
        )
        state_row = await (
            await conn.execute(
                "SELECT generation FROM strata_corpus_state WHERE id=1 FOR SHARE"
                if lock_security
                else "SELECT generation FROM strata_corpus_state WHERE id=1"
            )
        ).fetchone()
        now = clock()
        if expires_at is not None and not now < expires_at:
            raise McpAuthenticationError("Bearer token has expired.")
        epochs = {state.domain_id: state.domain_epoch for state in states}
        if epochs.keys() != set(scope.effective_domains) or state_row is None:
            raise McpEpochUnavailableError
        if type(issued_at) is not int or issued_at <= 0:
            raise McpScopeDeniedError(
                McpReasonCode.AUTHORIZATION_DENIED, "Invalid issue time."
            )
        if any(issued_at <= state.min_token_iat for state in states):
            raise McpScopeDeniedError(
                McpReasonCode.AUTHORIZATION_DENIED, "Token grants require renewal."
            )
        generation = state_row["generation"]
        if (expected_epochs is not None and expected_epochs != epochs) or (
            expected_generation is not None and expected_generation != generation
        ):
            raise McpEpochRevokedError
        rows = await (
            await conn.execute(
                """
                SELECT o.* FROM strata_observations AS o
                JOIN strata_kep_acl AS acl ON o.doc_id=acl.doc_id
                JOIN strata_content_versions AS v
                  ON o.physical_document_id=v.physical_document_id
                 AND o.physical_revision_id=v.physical_revision_id
                WHERE o.published AND v.state='READY' AND o.valid_from_ts <= %s AND %s < o.valid_to_ts
                  AND acl.domain_id=ANY(%s) AND acl.classification_rank<=%s
                  AND acl.acl_principals && %s::text[]
                """,
                (
                    target_commit_ts,
                    target_commit_ts,
                    list(scope.effective_domains),
                    scope.classification_ceiling.classification_rank(),
                    list(scope.acl_principals),
                ),
            )
        ).fetchall()
        docs = await DocumentRepository(conn).list_published_in_domains(
            scope.effective_domains,
            sorted({row["physical_document_id"] for row in rows}),
        )
        observations = {
            (
                row["physical_document_id"],
                row["physical_revision_id"],
            ): PublishedObservation.model_validate(
                {field: row[field] for field in PublishedObservation.model_fields}
            )
            for row in rows
        }
        if len({row["doc_id"] for row in rows}) != len(rows):
            raise CanonicalDataError
        allowed = set(scope.acl_principals)
        published = PublishedRevisionSnapshotService.from_documents(
            tuple(
                doc
                for doc in docs
                if (doc.document_id, doc.current_revision_id) in observations
                and doc.classification_rank
                <= scope.classification_ceiling.classification_rank()
                and not allowed.isdisjoint(doc.acl_principals)
            )
        )
        return AuthorizedObservations(
            published, {key: observations[key] for key in published.pairs}, epochs
        ), generation

    async def open_read_context(
        self,
        principal: PrincipalContext,
        scope: EffectiveAuthorizationScope,
        target: TargetSnapshotContext,
    ) -> ReadContext:
        if scope != StrataAuthenticator.resolve_scope(principal):
            raise McpScopeDeniedError(
                McpReasonCode.AUTHORIZATION_DENIED, "Authorization denied."
            )
        async with _transaction(self.pool) as conn:
            authorized, generation = await self._read_security_and_authorized(
                conn,
                scope,
                issued_at=principal.issued_at_epoch_seconds,
                expires_at=principal.expires_at_epoch_seconds,
                target_commit_ts=target.commit_ts,
                lock_security=True,
                clock=self._clock,
            )
        return ReadContext(
            principal=principal,
            scope=scope,
            target=target,
            epochs=tuple(sorted(authorized.epochs.items())),
            corpus_generation=generation,
        )

    @asynccontextmanager
    async def _read_gate(
        self, ctx: ReadContext, *, dependencies: Sequence[ObservationDependency] = ()
    ) -> AsyncIterator[tuple[AsyncConnection[DictRow], AuthorizedObservations]]:
        async with _transaction(self.pool) as conn:
            authorized, _ = await self._read_security_and_authorized(
                conn,
                ctx.scope,
                issued_at=ctx.principal.issued_at_epoch_seconds,
                expires_at=ctx.principal.expires_at_epoch_seconds,
                target_commit_ts=ctx.target.commit_ts,
                lock_security=True,
                expected_epochs=ctx.epochs_map,
                expected_generation=ctx.corpus_generation,
                clock=self._clock,
            )
            for dep in dependencies:
                observation = authorized.require(
                    dep.physical_document_id,
                    dep.physical_revision_id,
                    dep.observation_id,
                )
                if observation.doc_id != dep.doc_id:
                    raise McpEpochRevokedError
            if not self._clock() < ctx.principal.expires_at_epoch_seconds:
                raise McpAuthenticationError("Bearer token has expired.")
            yield conn, authorized

    @asynccontextmanager
    async def hold_verifier_gate(
        self, ctx: ReadContext, *, dependencies: Sequence[ObservationDependency]
    ) -> AsyncIterator[None]:
        async with self._read_gate(ctx, dependencies=dependencies):
            yield

    async def revalidate_before_publication(
        self,
        ctx: ReadContext,
        *,
        dependencies: Sequence[ObservationDependency],
        publication: AsyncExitStack | None = None,
    ) -> None:
        gate = self._read_gate(ctx, dependencies=dependencies)
        if publication is None:
            async with gate:
                return
        await publication.enter_async_context(gate)

    async def probe_metadata(
        self, ctx: ReadContext, kep_ids: Sequence[str]
    ) -> tuple[ProbeMetadataRecord, ...]:
        requested = set(kep_ids)
        async with self._read_gate(ctx) as (_, authorized):
            return tuple(
                ProbeMetadataRecord(
                    doc_id=obs.doc_id,
                    title=obs.title,
                    kep_status=obs.kep_status,
                    stage=obs.stage,
                    latest_milestone=obs.latest_milestone,
                    is_superseded=bool(obs.superseded_by),
                    dependency=ObservationDependency.from_observation(obs),
                )
                for doc_id, obs in sorted(authorized.by_doc_id.items())
                if doc_id in requested
            )

    async def search_children(
        self,
        ctx: ReadContext,
        *,
        question: str,
        queries: tuple[str, ...],
        symbols: tuple[str, ...],
        roles: tuple[SectionRole, ...],
        logical_doc_ids: tuple[str, ...] | None = None,
    ) -> SearchChildrenResult:
        profile = self._evidence_profile
        async with self._read_gate(ctx) as (conn, authorized):
            selected = None if logical_doc_ids is None else set(logical_doc_ids)
            published = PublishedRevisionSet(
                revisions=tuple(
                    revision
                    for revision in authorized.published.revisions
                    if selected is None
                    or authorized.observations[
                        revision.document_id, revision.revision_id
                    ].doc_id
                    in selected
                )
            )
            scope = RetrievalScopeBuilder().build_strata_scope(
                StrataScopeFilter(
                    target_commit_ts=ctx.target.commit_ts,
                    section_roles=roles,
                    logical_doc_ids=logical_doc_ids,
                ),
                authorized_domains=ctx.scope.effective_domains,
                classification_ceiling=ctx.scope.classification_ceiling,
            )
            compiled = RetrievalFilterCompiler().compile(scope, published)
            if compiled.empty:
                return SearchChildrenResult(children=())
            exact = await _literal_symbol_candidates(
                conn,
                published=published,
                symbols=symbols,
                roles=roles,
                limit=profile.bm25_top_k,
            )
        if not callable(getattr(self.embedding, "embed_query", None)):
            raise DependencyUnavailableError
        dense = DenseRetriever(
            embedding=cast(QueryEmbeddingProvider, self.embedding),
            search=self.index,
            profile=profile,
        )
        dense_results = []
        for query in dict.fromkeys(queries):
            result = await dense.retrieve(
                query, filter_expression=compiled.expression, published=published
            )
            if result.status is RetrievalBranchStatus.UNAVAILABLE:
                raise DependencyUnavailableError
            dense_results.append(result)
        bm25 = await BM25Retriever(search=self.index, profile=profile).retrieve(
            " ".join((question, *symbols)),
            filter_expression=compiled.expression,
            published=published,
        )
        if bm25.status is RetrievalBranchStatus.UNAVAILABLE:
            raise DependencyUnavailableError
        pool = fuse(
            _merge_dense_queries(dense_results, rrf_k=profile.rrf_k),
            _merge_lexical(exact, bm25),
            profile=profile,
        )
        if pool.degraded:
            raise DependencyUnavailableError

        reference_dependencies: list[ObservationDependency] = []
        retained: list[RetrievalCandidate] = []
        sources: dict[str, PublishedObservation] = {}
        by_doc_id = authorized.by_doc_id
        for candidate in pool.candidates:
            pair = (candidate.document_id, candidate.revision_id)
            if (
                not published.contains(*pair)
                or candidate.chunk_type is not RetrievalChunkType.TEXT_CHILD
            ):
                raise CanonicalDataError
            observation = authorized.observations[pair]
            permitted, refs = _reference_check(
                candidate.retrieval_text, observation, by_doc_id
            )
            reference_dependencies.extend(refs)
            if permitted:
                retained.append(candidate)
                sources[candidate.chunk_id] = observation
        reference_deps = unique_dependencies(reference_dependencies)
        if not retained:
            return SearchChildrenResult(
                children=(), reference_dependencies=reference_deps
            )

        deps = unique_dependencies(
            (
                *reference_deps,
                *(
                    ObservationDependency.from_observation(obs)
                    for obs in sources.values()
                ),
            )
        )
        async with self._read_gate(ctx, dependencies=deps) as (conn, _):
            provenance = await _read_chunk_provenance(conn, tuple(sources))
            for candidate in retained:
                row = provenance[candidate.chunk_id]
                if (
                    row["physical_document_id"] != candidate.document_id
                    or row["physical_revision_id"] != candidate.revision_id
                    or row["blob_sha"] != sources[candidate.chunk_id].blob_sha
                    or row["chunk_type"] != "child"
                    or row["canonical_type"] != "TEXT_CHILD"
                    or row["parent_id"] != candidate.parent_id
                    or row["canonical_parent"] != candidate.parent_id
                    or row["section_role"] not in roles
                    or row["content"] != candidate.retrieval_text
                ):
                    raise CanonicalDataError
        if self._reranker is None:
            raise DependencyUnavailableError
        ranked = await RerankerService(provider=self._reranker, profile=profile).rerank(
            pool.model_copy(update={"candidates": tuple(retained)}),
            original_query=question,
        )
        if ranked.degraded or ranked.ordering is not CandidateOrdering.RERANKER:
            raise DependencyUnavailableError
        scored = []
        for candidate in ranked.candidates:
            scores = candidate.scores
            if scores.rerank_score is None:
                continue
            if candidate.parent_id is None:
                raise CanonicalDataError
            obs = sources[candidate.chunk_id]
            scored.append(
                ScoredChild(
                    chunk_id=candidate.chunk_id,
                    document_id=candidate.document_id,
                    revision_id=candidate.revision_id,
                    parent_id=candidate.parent_id,
                    observation_id=obs.observation_id,
                    doc_id=obs.doc_id,
                    kep_status=obs.kep_status,
                    stage=obs.stage,
                    latest_milestone=obs.latest_milestone,
                    is_superseded=bool(obs.superseded_by),
                    section_role=provenance[candidate.chunk_id]["section_role"],
                    rerank_score=scores.rerank_score,
                    dense_score=scores.dense_score,
                    bm25_score=scores.bm25_score,
                    fusion_score=scores.fusion_score,
                )
            )
        return SearchChildrenResult(
            children=tuple(scored), reference_dependencies=reference_deps
        )

    async def fetch_parents(
        self,
        ctx: ReadContext,
        refs_with_scores: Sequence[tuple[ParentRef, float]],
        *,
        allowed_roles: tuple[SectionRole, ...],
        recall_reason: RecallReason,
    ) -> FetchParentsResult:
        if not refs_with_scores:
            return FetchParentsResult(parents=())
        async with self._read_gate(ctx) as (conn, authorized):
            sources = tuple(
                authorized.require(ref.document_id, ref.revision_id, ref.observation_id)
                for ref, _ in refs_with_scores
            )
            provenance = await _read_chunk_provenance(
                conn, tuple(ref.parent_id for ref, _ in refs_with_scores)
            )
        evidence = await self._parent_context.expand(
            tuple(
                EvidenceRef(
                    evidence_type=EvidenceType.TEXT_PARENT,
                    context_id=ref.parent_id,
                    document_id=ref.document_id,
                    revision_id=ref.revision_id,
                )
                for ref, _ in refs_with_scores
            )
        )
        by_doc_id = authorized.by_doc_id
        parents: list[RankedParentEvidence] = []
        reference_dependencies: list[ObservationDependency] = []
        for (ref, score), obs, parent in zip(
            refs_with_scores, sources, evidence, strict=True
        ):
            row = provenance[ref.parent_id]
            if (
                parent.identity
                != (
                    ref.document_id,
                    ref.revision_id,
                    EvidenceType.TEXT_PARENT,
                    ref.parent_id,
                )
                or row["physical_document_id"] != ref.document_id
                or row["physical_revision_id"] != ref.revision_id
                or row["chunk_type"] != "parent"
                or row["canonical_type"] != "TEXT_PARENT"
                or row["parent_id"] is not None
                or row["canonical_parent"] is not None
                or row["blob_sha"] != obs.blob_sha
                or row["section_role"] not in allowed_roles
                or row["section_path"] != " > ".join(parent.provenance.section_path)
                or row["content"] != parent.content
            ):
                raise CanonicalDataError
            permitted, refs = _reference_check(
                f"{row['section_path']}\n{parent.content}", obs, by_doc_id
            )
            reference_dependencies.extend(refs)
            if not permitted:
                continue
            parents.append(
                RankedParentEvidence(
                    ref=ref,
                    score=score,
                    is_superseded=bool(obs.superseded_by),
                    dependency=ObservationDependency.from_observation(obs),
                    authorized_see_also=tuple(
                        doc_id for doc_id in obs.see_also if doc_id in by_doc_id
                    ),
                    authorized_superseded_by=tuple(
                        doc_id for doc_id in obs.superseded_by if doc_id in by_doc_id
                    ),
                    item=EvidenceItem(
                        doc_id=obs.doc_id,
                        repo=obs.repo,
                        doc_commit_sha=obs.doc_commit_sha,
                        file_path=obs.file_path,
                        blob_sha=obs.blob_sha,
                        section_path=row["section_path"],
                        section_role=row["section_role"],
                        line_start=row["line_start"],
                        line_end=row["line_end"],
                        kep_status=obs.kep_status,
                        stage=obs.stage,
                        latest_milestone=obs.latest_milestone,
                        recall_reason=recall_reason,
                        content=parent.content,
                        is_current_at_target=_active_observation(
                            obs, ctx.target.version
                        ),
                    ),
                )
            )
        return FetchParentsResult(
            parents=tuple(parents),
            reference_dependencies=unique_dependencies(reference_dependencies),
        )

    async def fetch_related(
        self,
        ctx: ReadContext,
        *,
        source_obs_ref: ObservationDependency,
        relation: Literal["see_also", "superseded_by"],
        question: str,
        queries: tuple[str, ...],
        symbols: tuple[str, ...],
        roles: tuple[SectionRole, ...],
        rerank_min_score: float,
        active_only: bool,
    ) -> RelatedExpansionResult:
        async with self._read_gate(ctx, dependencies=(source_obs_ref,)) as (
            _,
            authorized,
        ):
            source = authorized.require(
                source_obs_ref.physical_document_id,
                source_obs_ref.physical_revision_id,
                source_obs_ref.observation_id,
            )
            targets, deps = _related_observations(
                source,
                authorized.by_doc_id,
                relation=relation,
                target_version=ctx.target.version,
                active_only=active_only,
            )
        if not targets:
            return RelatedExpansionResult(
                parents=(), dependencies=unique_dependencies(deps)
            )
        children = await self.search_children(
            ctx,
            question=question,
            queries=queries,
            symbols=symbols,
            roles=roles,
            logical_doc_ids=tuple(sorted(targets)),
        )
        loaded = await self.fetch_parents(
            ctx,
            select_parent_refs(children.children, min_score=rerank_min_score),
            allowed_roles=roles,
            recall_reason="see_also_1hop"
            if relation == "see_also"
            else "superseded_by",
        )
        return RelatedExpansionResult(
            parents=loaded.parents,
            dependencies=unique_dependencies(
                (
                    *deps,
                    *children.reference_dependencies,
                    *loaded.reference_dependencies,
                    *(item.dependency for item in loaded.parents),
                )
            ),
        )

    @staticmethod
    def _provenance(
        pending: FrozenObservation,
        parsed: ParsedKepDocument,
        source: SourceFile,
        fingerprint: str,
    ) -> list[ProvenanceRow]:
        context = CandidateBuildContext(
            source=source,
            document_id=pending.physical_document_id,
            content_hash=hashlib.sha256(parsed.readme_bytes).hexdigest(),
            pipeline_fingerprint=fingerprint,
            revision_id=pending.physical_revision_id,
        )
        document = canonical_kep_document(source, context, parsed.sections)
        chunks = iter(build_kep_chunks(document, ChunkingProfile()))
        rows: list[ProvenanceRow] = []
        for section in parsed.sections:
            parent = next(chunks)
            rows.append(
                (
                    parent.chunk_id,
                    None,
                    "parent",
                    section.section_path,
                    section.section_role,
                    pending.blob_sha,
                    section.line_start,
                    section.line_end,
                )
            )
            for anchor in section.children:
                child = next(chunks)
                if (
                    child.parent_id != parent.chunk_id
                    or child.raw_content != anchor.content
                ):
                    raise CanonicalDataError
                rows.append(
                    (
                        child.chunk_id,
                        parent.chunk_id,
                        "child",
                        section.section_path,
                        section.section_role,
                        pending.blob_sha,
                        anchor.line_start,
                        anchor.line_end,
                    )
                )
        if next(chunks, None) is not None:
            raise CanonicalDataError
        return rows

    def _recovery(self, metadata: PgStrataMetadata) -> DocumentRecoveryRunner:
        return DocumentRecoveryRunner(
            recovery=DocumentRecoveryService(
                self._uow,
                runtime=self.runtime,
                embedding=self.embedding,
                index=self.index,
                clock=_now,
                chunk_builder=build_kep_chunks,
                strata_metadata_provider=metadata,
            ),
            pool=self.pool,
            lock_manager_factory=PostgresAdvisoryLockManager,
            metadata_repository_factory=RuntimeMetadataRepository,
        )

    async def _build(
        self,
        stored: StoredDocument | None,
        source: SourceFile,
        pending: FrozenObservation,
    ) -> None:
        metadata = PgStrataMetadata(self.pool, pending.observation_id)
        revision = pending.physical_revision_id
        recovery = self._recovery(metadata)
        if (
            stored is not None
            and stored.building_revision_id == revision
            and stored.ingestion_status
            in {
                IngestionStatus.PARSED,
                IngestionStatus.CHUNKED,
                IngestionStatus.INDEXING,
            }
        ):
            if stored.building_content_hash is None:
                raise CanonicalDataError
            target = RecoveryTarget(
                document_id=pending.physical_document_id,
                revision_id=revision,
                relative_source_path=source.relative_source_path,
                boundary=(
                    RecoveryBoundary.PARSED
                    if stored.ingestion_status is IngestionStatus.PARSED
                    else RecoveryBoundary.CHUNKED
                ),
                content_hash=stored.building_content_hash,
                pipeline_fingerprint=self._fingerprint,
            )
            await recovery.resume(target, source)
        else:
            if stored is not None and stored.building_revision_id not in (
                None,
                revision,
            ):
                await recovery.reset_stale_candidate(
                    pending.physical_document_id, revision
                )
            runner = DocumentBuildRunner(
                resources=BuildResources(
                    config=self.runtime,
                    uow_factory=self._uow,
                    parsers=ParserRouter(
                        mineru=MinerUParser(),
                        docling=DoclingParser(),
                        markdown=KepMarkdownParser(),
                        text=TextParser(),
                    ),
                    embedding=self.embedding,
                    index=self.index,
                    clock=_now,
                    chunk_builder=build_kep_chunks,
                    strata_metadata_provider=metadata,
                ),
                pool=self.pool,
                lock_manager_factory=PostgresAdvisoryLockManager,
                metadata_repository_factory=RuntimeMetadataRepository,
                max_concurrent_builds=1,
                pool_capacity=self.runtime.runtime.postgres_pool_max_size,
                initial_security=(KEP_DOMAIN, KEP_CLASSIFICATION),
            )
            result = await runner.build(
                BuildRequest(
                    source=source,
                    expected_pipeline_fingerprint=self._fingerprint,
                    expected_revision_id=revision,
                )
            )
            if result.outcome != "READY" or result.revision_id != revision:
                raise ValueError(
                    f"AtlasRAG build did not become READY: {result.outcome}"
                )
            if (
                stored is not None
                and stored.current_revision_id not in (None, revision)
                and not await recovery.cleanup_non_current(pending.physical_document_id)
            ):
                raise CanonicalDataError
        # _publish independently checks the committed READY/current pair.

    async def _refresh_projection(
        self, document_id: str, *, pending: FrozenObservation | None = None
    ) -> None:
        async with self._uow() as unit:
            doc = await unit.documents.get_by_id(document_id)
            if (
                doc is None
                or doc.current_revision_id is None
                or doc.ingestion_status is not IngestionStatus.READY
            ):
                raise CanonicalDataError
            revision = doc.current_revision_id
            elements = await unit.elements.list_for_revision(document_id, revision)
            chunks = map_chunks_from_stored(
                await unit.chunks.list_for_revision(document_id, revision)
            )
        if pending is not None and revision != pending.physical_revision_id:
            raise CanonicalDataError
        canonical = map_current_document_from_stored(
            doc, elements, revision_id=revision
        )
        ids = tuple(
            chunk.chunk_id
            for chunk in chunks
            if chunk.chunk_type is ChunkType.TEXT_CHILD
        )
        metadata = await PgStrataMetadata(
            self.pool, None if pending is None else pending.observation_id
        ).load(document_id, revision, ids, published=pending is None)
        if not metadata:
            raise CanonicalDataError
        expected = expected_current_projection(
            canonical,
            chunks,
            representation_version=self.runtime.part_i.representation_version,
            domain_id=doc.domain_id,
            classification_rank=doc.classification_rank,
            strata_metadata=metadata,
        )
        projections = tuple(
            MilvusRevisionProjection.model_validate_json(row)
            for row in expected.values()
        )
        for start in range(0, len(projections), _PROJECTION_BATCH):
            await self.index.upsert_structured_metadata_in_place(
                projections[start : start + _PROJECTION_BATCH]
            )
        seen: set[str] = set()
        async with aclosing(
            self.index.iter_revision_projection(document_id, revision)
        ) as rows:
            async for row in rows:
                serialized = json.dumps(
                    row.model_dump(mode="json"),
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
                if row.chunk_id in seen or expected.get(row.chunk_id) != serialized:
                    raise CanonicalDataError
                seen.add(row.chunk_id)
        if seen != expected.keys():
            raise CanonicalDataError

    async def ingest_document(
        self, pending: FrozenObservation, parsed: ParsedKepDocument
    ) -> IngestDocReport:
        await self.initialize()
        d, r = pending.physical_document_id, pending.physical_revision_id
        async with self._kep_write_lock(pending.doc_id) as lease:
            async with _transaction(self.pool) as conn:
                old = await _existing(conn, pending)
            if old is not None and old["published"]:
                return IngestDocReport(
                    doc_id=pending.doc_id,
                    observation_id=pending.observation_id,
                    physical_document_id=old["physical_document_id"],
                    physical_revision_id=old["physical_revision_id"],
                    reused=True,
                )

            source = await settled_operation(
                asyncio.to_thread(
                    _write_source,
                    self.materialized_root,
                    _new_content_path(parsed),
                    parsed.readme_bytes,
                )
            )
            provenance = self._provenance(pending, parsed, source, self._fingerprint)
            stored, staged_envelope = await self._stage(pending, provenance)
            if stored is not None and stored.current_revision_id == r:
                await self._refresh_projection(d, pending=pending)
            else:
                # A build owns a vendor session lease and can need a separate
                # PG connection to load projection facts during verification.
                async with self._build_slot:
                    await self._build(stored, source, pending)
            await lease.execute("SELECT 1")
            try:
                previous_d, envelope = await self._publish(pending)
            except ObservationConflict:
                # Restore the authoritative envelope on a failed publication
                # when this physical version already has a visible observation.
                async with _transaction(self.pool) as conn:
                    published = await _has_published(conn, d)
                if published:
                    await self._refresh_projection(d)
                raise
            if envelope != staged_envelope:
                await self._refresh_projection(d)
            if previous_d is not None and previous_d != d:
                await self._refresh_projection(previous_d)
        return IngestDocReport(
            doc_id=pending.doc_id,
            observation_id=pending.observation_id,
            physical_document_id=d,
            physical_revision_id=r,
            reused=False,
        )

    async def verify(self) -> GlobalSafetyResult:
        await self.initialize()
        result = await GlobalKnowledgeVerificationService(
            self._uow,
            self.index,
            self.runtime,
            strata_metadata_provider=PgStrataMetadata(self.pool),
        ).verify(
            deletion_summary=DeletionSummary(), build_summary=BuildExecutionSummary()
        )
        async with _transaction(self.pool) as conn:
            missing_current = await (
                await conn.execute(
                    """
                    SELECT DISTINCT o.physical_document_id, o.physical_revision_id
                    FROM strata_observations AS o
                    LEFT JOIN documents AS d ON d.document_id=o.physical_document_id
                    WHERE o.published
                      AND d.current_revision_id IS DISTINCT FROM o.physical_revision_id
                    LIMIT 1
                    """
                )
            ).fetchone()
        if missing_current is None:
            return result
        return GlobalSafetyResult.model_validate(
            {
                **result.model_dump(),
                "serving_safety": ServingSafety.UNSAFE_TO_SERVE,
                "unsafe_reasons": tuple(
                    sorted(
                        {*result.unsafe_reasons, "STRATA_PUBLISHED_CURRENT_MISMATCH"}
                    )
                ),
            }
        )

    async def reconcile_envelope(self, document_id: str) -> None:
        """Resume a post-publication envelope correction without rebuilding vectors."""
        await self.initialize()
        doc_id = await self._logical_doc_id(document_id)
        async with self._kep_write_lock(doc_id):
            await self._refresh_projection(document_id)

    async def repair_current(self, document_id: str) -> CurrentRepairOutcome:
        await self.initialize()
        doc_id = await self._logical_doc_id(document_id)
        async with self._kep_write_lock(doc_id):
            return await CurrentIndexRepairService(
                self._uow,
                runtime=self.runtime,
                embedding=self.embedding,
                index=self.index,
                clock=_now,
                strata_metadata_provider=PgStrataMetadata(self.pool),
            ).reconcile_current(document_id)


def _ready(document: StoredDocument | None, revision: str) -> bool:
    return (
        document is not None
        and document.current_revision_id == revision
        and document.ingestion_status is IngestionStatus.READY
    )
