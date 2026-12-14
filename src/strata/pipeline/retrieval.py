"""Published-current hybrid retrieval and verified parent expansion."""

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass

from atlasrag.domain.enums import (
    CandidateOrdering,
    EvidenceType,
    RetrievalBranchStatus,
    RetrievalChunkType,
)
from atlasrag.domain.errors import CanonicalDataError, DependencyUnavailableError
from atlasrag.domain.evidence import EvidenceRef
from atlasrag.domain.requests import LocalRetrievalRequest, StrataScopeFilter
from atlasrag.domain.retrieval import CandidatePool, CandidateScores, RetrievalCandidate
from atlasrag.providers.index.milvus import MilvusIndexProvider
from atlasrag.providers.reranker.base import RerankerProvider
from atlasrag.repositories.postgres.uow import PostgresUnitOfWork
from atlasrag.services.local_evidence.fusion import fuse
from atlasrag.services.local_evidence.parent_context import ParentContextService
from atlasrag.services.local_evidence.ports import QueryEmbeddingProvider
from atlasrag.services.local_evidence.profile import LocalEvidenceProfile
from atlasrag.services.local_evidence.reranking import RerankerService
from atlasrag.services.local_evidence.retrieval import (
    BM25Retriever,
    DenseRetriever,
    HybridRetrievalService,
)
from atlasrag.services.local_evidence.scope import (
    PublishedRevision,
    PublishedRevisionSet,
    PublishedRevisionSnapshotService,
    RetrievalFilterCompiler,
    RetrievalScopeBuilder,
)

from strata.ingestion.doc_parser import content_hash
from strata.ingestion.schema import (
    PERSONAL_CLASSIFICATION_LEVEL,
    PERSONAL_CLASSIFICATION_RANK,
    PERSONAL_DOMAIN,
    PersonalCatalog,
)
from strata.models import (
    EvidenceItem,
    QueryDesignContextRequest,
    RecallReason,
    SectionRole,
    StoredDocument,
)
from strata.pipeline.budget import LocalTokenizers, QwenLocalTokenCounter

_BGE_LIMIT = 8192


@dataclass(frozen=True)
class RankedParent:
    item: EvidenceItem
    parent_id: str
    score: float


def fuse_literal(
    pool: CandidatePool, exact: Sequence[RetrievalCandidate], rrf_k: int
) -> CandidatePool:
    by_id = {candidate.chunk_id: candidate for candidate in pool.candidates}
    for rank, candidate in enumerate(exact, 1):
        old = by_id.get(candidate.chunk_id, candidate)
        if old.model_dump(exclude={"scores"}) != candidate.model_dump(
            exclude={"scores"}
        ):
            raise CanonicalDataError
        slots = old.scores.model_copy(
            update={
                "fusion_score": (old.scores.fusion_score or 0.0) + 1 / (rrf_k + rank)
            }
        )
        by_id[candidate.chunk_id] = old.model_copy(update={"scores": slots})
    return pool.model_copy(
        update={
            "candidates": tuple(
                sorted(
                    by_id.values(),
                    key=lambda item: (
                        -(item.scores.fusion_score or 0.0),
                        item.chunk_id,
                    ),
                )
            )
        }
    )


class PersonalSearch:
    def __init__(
        self,
        catalog: PersonalCatalog,
        index: MilvusIndexProvider,
        embedding: QueryEmbeddingProvider,
        reranker: RerankerProvider,
        tokenizers: LocalTokenizers,
    ) -> None:
        self.catalog = catalog
        self.tokenizers = tokenizers
        self.parent_counter = QwenLocalTokenCounter(tokenizers.qwen)
        self.profile = LocalEvidenceProfile()
        self.scope_builder = RetrievalScopeBuilder()
        self.parent_context = ParentContextService(self._uow)
        self.hybrid = HybridRetrievalService(
            scope_builder=self.scope_builder,
            snapshot=PublishedRevisionSnapshotService(self._uow),
            compiler=RetrievalFilterCompiler(),
            dense=DenseRetriever(
                embedding=embedding, search=index, profile=self.profile
            ),
            bm25=BM25Retriever(search=index, profile=self.profile),
        )
        self.reranker = RerankerService(provider=reranker, profile=self.profile)

    def _uow(self) -> PostgresUnitOfWork:
        return PostgresUnitOfWork(self.catalog.pool)

    async def _exact(
        self,
        documents: Sequence[StoredDocument],
        symbols: tuple[str, ...],
        roles: tuple[SectionRole, ...],
    ) -> tuple[RetrievalCandidate, ...]:
        if not symbols:
            return ()
        patterns = tuple(
            rf"(?<![A-Za-z0-9_]){re.escape(symbol)}(?![A-Za-z0-9_])"
            for symbol in dict.fromkeys(symbols)
        )
        rows = await self.catalog.literal_children(documents, "|".join(patterns), roles)
        ranked = []
        for row in rows:
            counts = [len(re.findall(pattern, row["content"])) for pattern in patterns]
            if sum(counts):
                ranked.append(
                    (
                        -sum(count > 0 for count in counts),
                        -sum(counts),
                        row["chunk_id"],
                        row,
                    )
                )
        ranked.sort(key=lambda item: item[:3])
        return tuple(
            RetrievalCandidate(
                chunk_id=row["chunk_id"],
                document_id=row["document_id"],
                revision_id=row["revision_id"],
                chunk_type=RetrievalChunkType.TEXT_CHILD,
                parent_id=row["parent_id"],
                retrieval_text=row["content"],
                scores=CandidateScores(),
            )
            for _, _, _, row in ranked[: self.profile.bm25_top_k]
        )

    async def _rank(
        self,
        request: QueryDesignContextRequest,
        documents: Sequence[StoredDocument],
        roles: tuple[SectionRole, ...],
    ) -> tuple[RetrievalCandidate, ...]:
        if not documents:
            return ()
        visible = {doc.physical_pair: doc for doc in documents}
        published = PublishedRevisionSet(
            revisions=tuple(
                PublishedRevision(
                    document_id=d,
                    revision_id=r,
                    file_name="doc.md",
                    source_type="md",
                    domain_id=PERSONAL_DOMAIN,
                    classification_rank=PERSONAL_CLASSIFICATION_RANK,
                )
                for d, r in visible
            )
        )
        scope = self.scope_builder.build_strata_scope(
            StrataScopeFilter(target_commit_ts=1, section_roles=roles),
            authorized_domains=(PERSONAL_DOMAIN,),
            classification_ceiling=PERSONAL_CLASSIFICATION_LEVEL,
        )
        hybrid = await self.hybrid.retrieve(
            LocalRetrievalRequest(
                original_query=request.decision_question,
                retrieval_query=request.decision_question,
            ),
            published=published,
            scope=scope,
        )
        if any(
            branch.status is RetrievalBranchStatus.UNAVAILABLE
            for branch in (hybrid.dense, hybrid.bm25)
        ):
            raise DependencyUnavailableError
        pool = fuse(hybrid.dense, hybrid.bm25, profile=self.profile)
        if pool.degraded:
            raise DependencyUnavailableError
        exact = await self._exact(documents, request.symbols, roles)
        pool = fuse_literal(pool, exact, self.profile.rrf_k)
        if not pool.candidates:
            return ()
        sent = pool.candidates[: self.profile.max_rerank_candidates]
        anchors = await self.catalog.visible_anchors(
            tuple(candidate.chunk_id for candidate in sent)
        )
        for candidate in sent:
            record = anchors.get(candidate.chunk_id)
            if record is None:
                raise CanonicalDataError
            doc, anchor = record
            if (
                visible.get((candidate.document_id, candidate.revision_id)) != doc
                or candidate.chunk_type is not RetrievalChunkType.TEXT_CHILD
                or anchor.chunk_type != "child"
                or anchor.parent_id != candidate.parent_id
                or anchor.section_role not in roles
                or anchor.content_sha256
                != content_hash(candidate.retrieval_text.encode())
            ):
                raise CanonicalDataError
        if await asyncio.to_thread(
            lambda: any(
                self.tokenizers.bge_pair(
                    request.decision_question, candidate.retrieval_text
                )
                > _BGE_LIMIT
                for candidate in sent
            )
        ):
            raise ValueError("BGE query/child pair exceeds the token limit")
        ranked = await self.reranker.rerank(
            pool, original_query=request.decision_question
        )
        if ranked.degraded or ranked.ordering is not CandidateOrdering.RERANKER:
            raise DependencyUnavailableError
        return tuple(
            candidate
            for candidate in ranked.candidates
            if candidate.scores.rerank_score is not None
        )

    async def parents(
        self,
        request: QueryDesignContextRequest,
        documents: Sequence[StoredDocument],
        roles: tuple[SectionRole, ...],
        threshold: float,
        reason: RecallReason,
    ) -> tuple[RankedParent, ...]:
        best: dict[str, tuple[EvidenceRef, float]] = {}
        for candidate in await self._rank(request, documents, roles):
            score = candidate.scores.rerank_score
            if score is None or score < threshold:
                continue
            parent_id = candidate.parent_id
            if parent_id is None:
                raise CanonicalDataError
            if parent_id not in best or best[parent_id][1] < score:
                best[parent_id] = (
                    EvidenceRef(
                        evidence_type=EvidenceType.TEXT_PARENT,
                        document_id=candidate.document_id,
                        revision_id=candidate.revision_id,
                        context_id=parent_id,
                    ),
                    score,
                )
        if not best:
            return ()
        anchors = await self.catalog.visible_anchors(tuple(best))
        expanded = await self.parent_context.expand(
            tuple(ref for ref, _ in best.values())
        )
        if {item.context_id for item in expanded} != best.keys() or len(
            expanded
        ) != len(best):
            raise CanonicalDataError
        visible = {doc.physical_pair: doc for doc in documents}
        parents = []
        for item in expanded:
            record = anchors.get(item.context_id)
            if record is None:
                raise CanonicalDataError
            doc, anchor = record
            if (
                doc != visible.get((item.document_id, item.revision_id))
                or anchor.chunk_type != "parent"
                or anchor.section_role not in roles
                or anchor.section_path != " > ".join(item.provenance.section_path)
                or anchor.content_sha256 != content_hash(item.content.encode())
                or anchor.line_end - anchor.line_start != item.content.count("\n")
            ):
                raise CanonicalDataError
            parents.append(
                RankedParent(
                    item=EvidenceItem(
                        doc_id=doc.doc_id,
                        title=doc.title,
                        file_path=doc.file_path,
                        content_sha256=doc.content_sha256,
                        section_path=anchor.section_path,
                        section_role=anchor.section_role,
                        line_start=anchor.line_start,
                        line_end=anchor.line_end,
                        doc_status=doc.doc_status,
                        version=doc.version,
                        is_current=doc.is_current,
                        recall_reason=reason,
                        content=item.content,
                    ),
                    parent_id=item.context_id,
                    score=best[item.context_id][1],
                )
            )
        return tuple(parents)
