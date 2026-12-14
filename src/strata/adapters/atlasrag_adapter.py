"""Build and verify one prepared Personal document through AtlasRAG."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from atlasrag._canonical import canonical_sha256
from atlasrag.application.document_build import DocumentBuildRunner
from atlasrag.application.index_sync import DocumentRecoveryRunner
from atlasrag.config.models import RuntimeConfig
from atlasrag.domain.errors import CanonicalDataError
from atlasrag.domain.indexing.models import StrataMetadataProjection
from atlasrag.domain.ingestion.chunks import ChunkRecord
from atlasrag.domain.ingestion.document import DocumentContainer
from atlasrag.domain.ingestion.source import (
    SourceFile,
    derive_document_id,
    derive_revision_id,
)
from atlasrag.graphs.indexing.contracts import BuildRequest
from atlasrag.providers.embedding.base import EmbeddingProvider
from atlasrag.providers.index.milvus import MilvusIndexProvider
from atlasrag.providers.index.projection import MilvusRevisionProjection
from atlasrag.providers.parsing.docling import DoclingParser
from atlasrag.providers.parsing.mineru import MinerUParser
from atlasrag.providers.parsing.routing import ParserRouter
from atlasrag.providers.parsing.text import TextParser
from atlasrag.repositories.postgres.locks import PostgresAdvisoryLockManager
from atlasrag.repositories.postgres.records import IngestionStatus
from atlasrag.repositories.postgres.records import StoredDocument as AtlasDocument
from atlasrag.repositories.postgres.runtime_metadata import RuntimeMetadataRepository
from atlasrag.repositories.postgres.uow import PostgresUnitOfWork
from atlasrag.services.indexing.build import BuildResources
from atlasrag.services.ingestion.chunking import ChunkingProfile
from atlasrag.services.sync.current_repair import CurrentIndexRepairService
from atlasrag.services.sync.models import RecoveryBoundary, RecoveryTarget
from atlasrag.services.sync.recovery import DocumentRecoveryService
from atlasrag.services.sync.verification import expected_current_projection

from strata.ingestion.doc_parser import (
    ParsedDocument,
    PersonalMarkdownParser,
    canonical_chunks,
    content_hash,
)
from strata.ingestion.schema import (
    PERSONAL_CLASSIFICATION_RANK,
    PERSONAL_DOMAIN,
    PERSONAL_VALID_FROM_TS,
    PERSONAL_VALID_TO_TS,
    PersonalCatalog,
    is_ready,
)
from strata.models import ChunkAnchor, StoredDocument

_BATCH = 128
_RESUMABLE = {IngestionStatus.PARSED, IngestionStatus.CHUNKED, IngestionStatus.INDEXING}
ProjectionState = Literal["exact", "metadata", "repair"]


def _now() -> datetime:
    return datetime.now(UTC)


def object_path(file_path: str) -> str:
    return f"objects/{content_hash(file_path.encode())}/doc.md"


@dataclass(frozen=True)
class PreparedDocument:
    row: StoredDocument
    relative_source: str
    raw: bytes
    document: DocumentContainer
    chunks: tuple[ChunkRecord, ...]
    anchors: tuple[ChunkAnchor, ...]
    metadata: Mapping[str, StrataMetadataProjection]
    projection: Mapping[str, MilvusRevisionProjection]

    async def load(
        self,
        document_id: str,
        revision_id: str,
        chunk_ids: tuple[str, ...],
        *,
        published: bool,
    ) -> dict[str, StrataMetadataProjection]:
        # The recovery/repair path also asks for a "published" projection.
        # Supply the preflight target even while the Personal row is hidden.
        if (document_id, revision_id) != self.row.physical_pair:
            raise CanonicalDataError
        return {key: self.metadata[key] for key in chunk_ids}

    def build_chunks(
        self, document: DocumentContainer, profile: ChunkingProfile
    ) -> tuple[ChunkRecord, ...]:
        if document != self.document:
            raise CanonicalDataError
        return self.chunks


def prepare_document(
    parsed: ParsedDocument,
    fingerprint: str,
    representation_version: str,
    qwen_count: Callable[[str], int],
    bge_count: Callable[[str], int],
) -> PreparedDocument:
    meta = parsed.metadata
    source = object_path(meta.file_path)
    d = derive_document_id(source)
    r = derive_revision_id(d, meta.content_sha256, fingerprint)
    document, chunks, anchors = canonical_chunks(
        parsed, source, d, r, qwen_count, bge_count
    )
    metadata = {
        anchor.chunk_id: StrataMetadataProjection(
            doc_id=meta.doc_id,
            kep_status=meta.doc_status,
            section_role=anchor.section_role,
            valid_from_ts=PERSONAL_VALID_FROM_TS,
            valid_to_ts=PERSONAL_VALID_TO_TS,
        )
        for anchor in anchors
        if anchor.chunk_type == "child"
    }
    expected = expected_current_projection(
        document,
        chunks,
        representation_version=representation_version,
        domain_id=PERSONAL_DOMAIN,
        classification_rank=PERSONAL_CLASSIFICATION_RANK,
        strata_metadata=metadata,
    )
    return PreparedDocument(
        row=StoredDocument(
            **meta.model_dump(),
            metadata_hash=canonical_sha256(
                meta.model_dump(mode="json", exclude={"content_sha256"})
            ),
            physical_document_id=d,
            physical_revision_id=r,
            pipeline_fingerprint=fingerprint,
        ),
        relative_source=source,
        raw=parsed.raw,
        document=document,
        chunks=chunks,
        anchors=anchors,
        metadata=metadata,
        projection={
            key: MilvusRevisionProjection.model_validate_json(value)
            for key, value in expected.items()
        },
    )


def classify_projection(
    expected: Mapping[str, MilvusRevisionProjection],
    rows: Sequence[MilvusRevisionProjection],
) -> ProjectionState:
    actual = {row.chunk_id: row for row in rows}
    if len(actual) != len(rows) or actual.keys() != expected.keys():
        return "repair"
    if all(actual[key] == row for key, row in expected.items()):
        return "exact"
    if all(
        actual[key].model_dump(mode="json", exclude={"structured_metadata"})
        == row.model_dump(mode="json", exclude={"structured_metadata"})
        for key, row in expected.items()
    ):
        return "metadata"
    return "repair"


class AtlasRagAdapter:
    def __init__(
        self,
        catalog: PersonalCatalog,
        index: MilvusIndexProvider,
        runtime: RuntimeConfig,
        embedding: Callable[[], Awaitable[EmbeddingProvider]],
    ) -> None:
        self.catalog = catalog
        self.index = index
        self.runtime = runtime
        self.embedding = embedding

    def _uow(self) -> PostgresUnitOfWork:
        return PostgresUnitOfWork(self.catalog.pool)

    async def projection_state(self, prepared: PreparedDocument) -> ProjectionState:
        async with aclosing(
            self.index.iter_revision_projection(*prepared.row.physical_pair)
        ) as rows:
            actual = [row async for row in rows]
        return classify_projection(prepared.projection, actual)

    async def current_only(self, prepared: PreparedDocument) -> bool:
        async with aclosing(
            self.index.iter_document_projection(prepared.row.physical_document_id)
        ) as rows:
            actual = [row async for row in rows]
        return classify_projection(prepared.projection, actual) == "exact"

    def _recovery(
        self, prepared: PreparedDocument, embedding: EmbeddingProvider
    ) -> DocumentRecoveryRunner:
        return DocumentRecoveryRunner(
            recovery=DocumentRecoveryService(
                self._uow,
                runtime=self.runtime,
                embedding=embedding,
                index=self.index,
                clock=_now,
                chunk_builder=prepared.build_chunks,
                strata_metadata_provider=prepared,
            ),
            pool=self.catalog.pool,
            lock_manager_factory=PostgresAdvisoryLockManager,
            metadata_repository_factory=RuntimeMetadataRepository,
        )

    async def prepare_current(
        self, prepared: PreparedDocument, source: SourceFile
    ) -> None:
        doc = prepared.row
        d, r = doc.physical_pair
        stored = await self.catalog.atlas_document(d)
        if stored is not None and stored.building_revision_id not in (None, r):
            recovery = self._recovery(prepared, await self.embedding())
            await recovery.reset_stale_candidate(d, r)
            stored = await self.catalog.atlas_document(d)
            if stored is not None and stored.building_revision_id not in (None, r):
                raise CanonicalDataError

        if is_ready(stored, r):
            await self._verify_or_repair(prepared)
        else:
            await self._build_or_resume(prepared, source, stored)

    async def _verify_or_repair(self, prepared: PreparedDocument) -> None:
        state = await self.projection_state(prepared)
        if state == "exact":
            return
        if state == "metadata":
            rows = tuple(prepared.projection.values())
            for start in range(0, len(rows), _BATCH):
                await self.index.upsert_structured_metadata_in_place(
                    rows[start : start + _BATCH]
                )
        else:
            await CurrentIndexRepairService(
                self._uow,
                runtime=self.runtime,
                embedding=await self.embedding(),
                index=self.index,
                clock=_now,
                strata_metadata_provider=prepared,
            ).reconcile_current(prepared.row.physical_document_id)
        if await self.projection_state(prepared) != "exact":
            raise CanonicalDataError

    async def _build_or_resume(
        self,
        prepared: PreparedDocument,
        source: SourceFile,
        stored: AtlasDocument | None,
    ) -> None:
        doc = prepared.row
        d, r = doc.physical_pair
        embedding = await self.embedding()
        if (
            stored is not None
            and stored.building_revision_id == r
            and stored.ingestion_status in _RESUMABLE
        ):
            await self._recovery(prepared, embedding).resume(
                RecoveryTarget(
                    document_id=d,
                    revision_id=r,
                    relative_source_path=source.relative_source_path,
                    boundary=RecoveryBoundary.PARSED
                    if stored.ingestion_status is IngestionStatus.PARSED
                    else RecoveryBoundary.CHUNKED,
                    content_hash=doc.content_sha256,
                    pipeline_fingerprint=doc.pipeline_fingerprint,
                ),
                source,
            )
            return
        runner = DocumentBuildRunner(
            resources=BuildResources(
                config=self.runtime,
                uow_factory=self._uow,
                parsers=ParserRouter(
                    mineru=MinerUParser(),
                    docling=DoclingParser(),
                    markdown=PersonalMarkdownParser(prepared.document),
                    text=TextParser(),
                ),
                embedding=embedding,
                index=self.index,
                clock=_now,
                chunk_builder=prepared.build_chunks,
                strata_metadata_provider=prepared,
            ),
            pool=self.catalog.pool,
            lock_manager_factory=PostgresAdvisoryLockManager,
            metadata_repository_factory=RuntimeMetadataRepository,
            max_concurrent_builds=1,
            pool_capacity=self.runtime.runtime.postgres_pool_max_size,
            initial_security=(PERSONAL_DOMAIN, PERSONAL_CLASSIFICATION_RANK),
        )
        result = await runner.build(
            BuildRequest(
                source=source,
                expected_pipeline_fingerprint=doc.pipeline_fingerprint,
                expected_revision_id=r,
            )
        )
        if result.outcome != "READY" or (result.document_id, result.revision_id) != (
            d,
            r,
        ):
            raise ValueError(
                f"AtlasRAG build did not publish the expected revision: {result.outcome}"
            )

    async def clean_noncurrent(self, prepared: PreparedDocument) -> None:
        recovery = self._recovery(prepared, await self.embedding())
        cleaned = await recovery.cleanup_non_current(prepared.row.physical_document_id)
        if cleaned is not True or not await self.current_only(prepared):
            raise CanonicalDataError

    async def delete_vectors(self, document_id: str) -> None:
        await self.index.delete_document(document_id)
        async with aclosing(self.index.iter_document_projection(document_id)) as rows:
            if await anext(rows, None) is not None:
                raise CanonicalDataError
