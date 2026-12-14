"""Run one preflighted, recoverable Personal workspace synchronization."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from atlasrag.config.fingerprint import pipeline_fingerprint
from atlasrag.domain.ingestion.source import SourceFile
from atlasrag.providers.embedding.base import EmbeddingProvider
from atlasrag.services.indexing.build import settled_operation
from psycopg import AsyncConnection

from strata.adapters.atlasrag_adapter import (
    AtlasRagAdapter,
    PreparedDocument,
    object_path,
    prepare_document,
)
from strata.config import StrataConfig
from strata.ingestion.doc_parser import ScanResult, scan_documents
from strata.ingestion.schema import (
    PersonalCatalog,
    WorkspaceBinding,
    apply_personal_schema,
    is_ready,
    security_matches,
    transaction,
)
from strata.models import DocumentResult, StoredDocument
from strata.pipeline.budget import load_tokenizers
from strata.runtime import (
    MilvusConnection,
    atlas_runtime,
    open_embedding,
    open_milvus,
    open_postgres,
)

PERSONAL_INGEST_LOCK_KEY = int.from_bytes(b"StrataPr", "big")
_ALEMBIC = Path(__file__).resolve().parents[3] / "vendor" / "AtlasRAG" / "alembic.ini"


@asynccontextmanager
async def ingest_lock(dsn: str) -> AsyncIterator[None]:
    async with await AsyncConnection.connect(dsn, autocommit=True) as lease:
        row = await (
            await lease.execute(
                "SELECT pg_try_advisory_lock(%s)",
                (PERSONAL_INGEST_LOCK_KEY,),
            )
        ).fetchone()
        if row != (True,):
            raise ValueError(
                "another Personal ingest is running in this PostgreSQL database"
            )
        yield


async def migrate(dsn: str) -> None:
    await settled_operation(
        asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "alembic", "-c", str(_ALEMBIC), "upgrade", "head"],
            env={**os.environ, "ATLASRAG_POSTGRES_DSN": dsn},
            check=True,
            stdout=subprocess.DEVNULL,
        )
    )


@dataclass(frozen=True)
class SyncPlan:
    conflicts: tuple[StoredDocument, ...]
    missing: tuple[StoredDocument, ...]


def plan_sync(
    scan: ScanResult, old: Sequence[StoredDocument], *, no_sync: bool
) -> SyncPlan:
    incoming = {doc.metadata.file_path: doc.metadata.doc_id for doc in scan.admitted}
    destinations = {doc_id: path for path, doc_id in incoming.items()}
    conflicts = []
    missing = []
    for row in old:
        path, doc_id = row.file_path, row.doc_id
        incoming_id = incoming.get(path)
        incoming_path = destinations.get(doc_id)
        changed_id = incoming_id is not None and incoming_id != doc_id
        changed_path = incoming_path is not None and incoming_path != path
        absent = not no_sync and scan.confirmed_missing(path)
        if changed_id or changed_path:
            if no_sync or not (changed_id or absent):
                raise ValueError(
                    f"cannot replace conflicting document {doc_id!r} at {path!r}; check excludes and --no-sync"
                )
            conflicts.append(row)
        elif absent:
            missing.append(row)
    # The catalog already guarantees one row per physical document_id.
    return SyncPlan(tuple(conflicts), tuple(missing))


async def collection_nonempty(milvus: MilvusConnection) -> bool:
    if not await milvus.exists():
        return False
    async with aclosing(milvus.index.iter_all_projection()) as rows:
        return await anext(rows, None) is not None


def validate_collection(*, has_docs: bool, published: bool, nonempty: bool) -> None:
    if not has_docs and nonempty:
        raise ValueError(
            "a workspace without document records cannot adopt a nonempty Milvus collection"
        )
    if published and not nonempty:
        raise ValueError(
            "published documents require their original Milvus collection; restore it or rebuild with an independent empty PG/Milvus workspace"
        )


def _materialized(root: Path, path: str) -> Path:
    destination = root / path
    if destination.resolve() != destination:
        raise ValueError("materialized object path cannot traverse a symlink")
    return destination


def materialize(root: Path, prepared: PreparedDocument) -> SourceFile:
    destination = _materialized(root, prepared.relative_source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(prepared.raw)
            stream.close()
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    return SourceFile.from_knowledge_directory(root, prepared.relative_source)


class WorkspaceSync:
    def __init__(
        self, catalog: PersonalCatalog, adapter: AtlasRagAdapter, root: Path
    ) -> None:
        self.catalog = catalog
        self.adapter = adapter
        self.root = root

    async def delete(self, doc: StoredDocument) -> DocumentResult:
        d = doc.physical_document_id
        await self.catalog.hide(d)
        await self.adapter.delete_vectors(d)
        await settled_operation(
            asyncio.to_thread(
                _materialized(self.root, object_path(doc.file_path)).unlink,
                missing_ok=True,
            )
        )
        await self.catalog.purge(d)
        return DocumentResult(
            doc_id=doc.doc_id, file_path=doc.file_path, action="deleted"
        )

    async def publish(
        self,
        item: PreparedDocument,
        old: StoredDocument | None,
    ) -> DocumentResult:
        doc = item.row
        stored = await self.catalog.atlas_document(doc.physical_document_id)
        if (
            old is not None
            and old.published
            and old.file_path == doc.file_path
            and old.physical_pair == doc.physical_pair
            and old.content_sha256 == doc.content_sha256
            and old.pipeline_fingerprint == doc.pipeline_fingerprint
            and old.doc_status == doc.doc_status
            and is_ready(stored, doc.physical_revision_id)
            and security_matches(stored)
            and await self.catalog.anchors(doc.physical_pair)
            == {a.chunk_id: a for a in item.anchors}
            and await self.adapter.current_only(item)
        ):
            if old.metadata_hash == doc.metadata_hash:
                return DocumentResult(
                    doc_id=doc.doc_id, file_path=doc.file_path, action="reused"
                )
            await self.catalog.update_metadata(doc)
            return DocumentResult(
                doc_id=doc.doc_id, file_path=doc.file_path, action="metadata_updated"
            )
        await self.catalog.stage(doc)
        source = await settled_operation(
            asyncio.to_thread(materialize, self.root, item)
        )
        await self.adapter.prepare_current(item, source)
        await self.catalog.check_pending(doc)
        await self.adapter.clean_noncurrent(item)
        await self.catalog.publish(doc, item.anchors)
        return DocumentResult(
            doc_id=doc.doc_id,
            file_path=doc.file_path,
            action="created" if old is None else "updated",
        )

    async def run(
        self,
        plan: SyncPlan,
        items: Sequence[PreparedDocument],
        old: Sequence[StoredDocument],
    ) -> tuple[DocumentResult, ...]:
        previous = {doc.doc_id: doc for doc in old}
        results = []
        for doc in plan.conflicts:
            results.append(await self.delete(doc))
            previous.pop(doc.doc_id)
        for item in items:
            results.append(await self.publish(item, previous.get(item.row.doc_id)))
        for doc in plan.missing:
            results.append(await self.delete(doc))
        return tuple(results)


async def ingest(
    config: StrataConfig, *, no_sync: bool = False
) -> tuple[DocumentResult, ...]:
    async with ingest_lock(config.postgres_dsn):
        binding = WorkspaceBinding.from_config(config)
        await migrate(config.postgres_dsn)
        async with AsyncExitStack() as resources:
            pool = await resources.enter_async_context(open_postgres(config))
            async with transaction(pool) as conn:
                await apply_personal_schema(conn)
            catalog = PersonalCatalog(pool, binding)
            bound, previous = await catalog.snapshot()
            scan = await asyncio.to_thread(
                scan_documents, config.docs_dir, config.exclude_globs
            )
            if scan.root != Path(binding.docs_root):
                raise ValueError(
                    "document root changed between the workspace binding check and scan"
                )
            runtime = atlas_runtime(config)
            fingerprint = pipeline_fingerprint(runtime)
            prepared: tuple[PreparedDocument, ...] = ()
            if scan.admitted:
                tokenizers = await asyncio.to_thread(load_tokenizers)
                prepared = await asyncio.to_thread(
                    lambda: tuple(
                        prepare_document(
                            doc,
                            fingerprint,
                            runtime.part_i.representation_version,
                            tokenizers.qwen_input,
                            tokenizers.bge_input,
                        )
                        for doc in scan.admitted
                    )
                )
            milvus = await resources.enter_async_context(open_milvus(config))
            validate_collection(
                has_docs=bool(previous),
                published=any(doc.published for doc in previous),
                nonempty=await collection_nonempty(milvus),
            )
            plan = plan_sync(scan, previous, no_sync=no_sync)
            if bound is None:
                await catalog.bind_first()
            await milvus.index.initialize()

            model: EmbeddingProvider | None = None

            async def embedding() -> EmbeddingProvider:
                nonlocal model
                if model is None:
                    model = await resources.enter_async_context(open_embedding(config))
                return model

            adapter = AtlasRagAdapter(catalog, milvus.index, runtime, embedding)
            return await WorkspaceSync(catalog, adapter, Path(binding.data_dir)).run(
                plan, prepared, previous
            )


async def status(config: StrataConfig) -> dict[str, object]:
    async with open_postgres(config) as pool, open_milvus(config) as milvus:
        catalog = PersonalCatalog(pool, WorkspaceBinding.from_config(config))
        bound, documents = await catalog.snapshot()
        return {
            "workspace_bound": bound is not None,
            "docs_dir": catalog.binding.docs_root,
            "data_dir": catalog.binding.data_dir,
            "milvus_endpoint": catalog.binding.milvus_endpoint,
            "milvus_collection": catalog.binding.milvus_collection,
            "collection_exists": await milvus.exists(),
            "documents": len(documents),
            "published": sum(doc.published for doc in documents),
        }
