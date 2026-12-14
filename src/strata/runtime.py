"""Shared resource factories and per-process lazy MCP ownership."""

from __future__ import annotations

import asyncio
import gc
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from anyio import CancelScope

from strata.config import StrataConfig

if TYPE_CHECKING:
    from atlasrag.config.models import RuntimeConfig
    from atlasrag.providers.embedding.qwen import QwenEmbeddingProvider
    from atlasrag.providers.index.milvus import MilvusIndexProvider
    from atlasrag.providers.reranker.bge import BgeRerankerProvider
    from atlasrag.repositories.postgres.pool import PostgresPool

    from strata.ingestion.schema import PersonalCatalog
    from strata.pipeline.retrieval import PersonalSearch


@contextmanager
def _preserve_cancellation(
    cancelled: asyncio.CancelledError | None, resource: str
) -> Iterator[None]:
    try:
        yield
    except (asyncio.CancelledError, Exception) as cleanup:
        if cancelled is None:
            raise
        if cleanup is not cancelled:
            cancelled.add_note(f"{resource} cleanup: {type(cleanup).__name__}")


@asynccontextmanager
async def resource_stack() -> AsyncIterator[AsyncExitStack]:
    stack = AsyncExitStack()
    cancelled = None
    try:
        yield stack
    except asyncio.CancelledError as exc:
        cancelled = exc
        raise
    finally:
        # The SDK also cancels through AnyIO scopes, which can interrupt
        # every await after the first cancellation.
        with (
            CancelScope(shield=True),
            _preserve_cancellation(cancelled, "resource stack"),
        ):
            if cancelled is None:
                await stack.aclose()
            else:
                await stack.__aexit__(type(cancelled), cancelled, cancelled.__traceback__)


def atlas_runtime(config: StrataConfig) -> RuntimeConfig:
    """Bind the pinned Personal Part I contract without opening any providers."""
    from urllib.parse import urlsplit

    from atlasrag.config.models import RuntimeConfig
    from atlasrag.providers.embedding.qwen import (
        QWEN_DIMENSION,
        QWEN_MODEL_ID,
        QWEN_REVISION,
    )
    from atlasrag.providers.index.schema import MILVUS_SCHEMA_VERSION_V2_ACL
    from atlasrag.providers.reranker.bge import (
        BGE_RERANKER_MODEL_ID,
        BGE_RERANKER_REVISION,
    )
    from atlasrag.services.ingestion.chunking import DEFAULT_CHUNKER_BEHAVIOR_VERSION
    from psycopg.conninfo import conninfo_to_dict

    from strata.ingestion.doc_parser import CHUNKER_VERSION, PARSER_VERSION

    pg = conninfo_to_dict(config.postgres_dsn)
    milvus = urlsplit(config.milvus_uri)
    root = str(config.data_dir.resolve())
    return RuntimeConfig.model_validate(
        {
            "infrastructure": {
                "knowledge_directory": root,
                "postgres_host": pg.get("host", "localhost"),
                "postgres_port": int(pg.get("port") or 5432),
                "postgres_database": pg.get("dbname", "strata"),
                "postgres_user": pg.get("user", "strata"),
                "postgres_password": pg.get("password") or "unused",
                "redis_host": "localhost",
                "redis_port": 6379,
                "milvus_host": milvus.hostname,
                "milvus_port": milvus.port
                or (443 if milvus.scheme == "https" else 19530),
                "searxng_url": "http://localhost",
            },
            "models": {
                "embedding_model_id": QWEN_MODEL_ID,
                "embedding_model_revision": QWEN_REVISION,
                "embedding_tokenizer_id": QWEN_MODEL_ID,
                "embedding_tokenizer_revision": QWEN_REVISION,
                "reranker_model_id": BGE_RERANKER_MODEL_ID,
                "reranker_model_revision": BGE_RERANKER_REVISION,
                "query_model_id": "unused",
                "query_model_revision": "unused",
                "generation_model_id": "unused",
                "generation_model_revision": "unused",
                "deepseek_api_key": "unused",
                "model_device": config.embedding_device,
            },
            "part_i": {
                "loader_behavior_version": "loader-v1",
                "parser_behavior_version": "parser-v1",
                "chunker_behavior_version": DEFAULT_CHUNKER_BEHAVIOR_VERSION,
                "representation_version": "representation-v1",
                "embedding_dimension": QWEN_DIMENSION,
                "bm25_analyzer": "standard",
                "milvus_schema_version": MILVUS_SCHEMA_VERSION_V2_ACL,
                "milvus_index_version": "index-v1",
                "strata_parser_version": PARSER_VERSION,
                "strata_chunker_version": CHUNKER_VERSION,
                "strata_projection_format_version": "strata-personal-projection-v1",
            },
            "retrieval": {
                "query_construction_version": "query-construction-v1",
                "retrieval_semantics_version": "retrieval-v1",
                "sufficiency_strategy": "evidence-coverage",
                "sufficiency_version": "sufficiency-v1",
                "reranker_strategy": "cross-encoder",
            },
            "answer": {
                "generation_prompt_version": "generation-v1",
                "web_evidence_strategy": "sanitized-content",
                "compression_strategy": "lossless-v1",
                "citation_policy_version": "citation-v1",
                "output_policy_version": "output-v1",
            },
            "cache": {
                "query_cache_enabled": False,
                "parent_cache_enabled": False,
                "query_ttl_seconds": 600,
                "parent_ttl_seconds": 3600,
            },
            "maintenance": {
                "max_document_concurrency": 1,
                "drain_timeout_seconds": 30.0,
                "shutdown_timeout_seconds": 10.0,
            },
            "observability": {
                "trace_sample_rate": 0.0,
                "log_level": "INFO",
                "log_directory": root,
                "log_queries": False,
            },
        }
    )


@asynccontextmanager
async def open_postgres(config: StrataConfig) -> AsyncIterator[PostgresPool]:
    from atlasrag.repositories.postgres.pool import PostgresPool

    pool = PostgresPool(config.postgres_dsn, max_size=16, timeout=5.0)
    try:
        await pool.open()
        yield pool
    finally:
        with CancelScope(shield=True):
            await pool.close()


@dataclass(frozen=True)
class MilvusConnection:
    client: Any
    index: MilvusIndexProvider
    name: str

    async def exists(self) -> bool:
        result = await asyncio.to_thread(
            self.client.has_collection, collection_name=self.name, timeout=10
        )
        if type(result) is not bool:
            raise ValueError(
                "Milvus collection existence check returned an invalid result"
            )
        return result


@asynccontextmanager
async def open_milvus(config: StrataConfig) -> AsyncIterator[MilvusConnection]:
    from atlasrag.providers.embedding.qwen import QWEN_DIMENSION
    from atlasrag.providers.index.milvus import MilvusIndexProvider
    from atlasrag.services.indexing.build import finish_task, settled_operation
    from pymilvus import MilvusClient  # type: ignore[import-untyped]

    acquisition = asyncio.create_task(
        asyncio.to_thread(MilvusClient, uri=config.milvus_uri, timeout=10)
    )
    try:
        client = await asyncio.shield(acquisition)
    except asyncio.CancelledError as cancelled:
        try:
            with CancelScope(shield=True):
                client = await finish_task(acquisition)
                await settled_operation(asyncio.to_thread(client.close))
        except (asyncio.CancelledError, Exception) as cleanup:  # noqa: BLE001 - preserve the initiating cancellation.
            cancelled.add_note(f"Milvus acquisition cleanup: {type(cleanup).__name__}")
        raise
    try:
        index = MilvusIndexProvider(
            client,
            embedding_dimension=QWEN_DIMENSION,
            collection_name=config.milvus_collection,
        )
        yield MilvusConnection(client, index, config.milvus_collection)
    finally:
        with CancelScope(shield=True):
            await settled_operation(asyncio.to_thread(client.close))


def _collect_model_memory() -> None:
    gc.collect()
    torch = sys.modules.get("torch")
    if torch is not None and torch.cuda.is_available():
        torch.cuda.empty_cache()
    if sys.platform == "linux":
        import ctypes

        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except (OSError, AttributeError):
            pass


@asynccontextmanager
async def open_embedding(config: StrataConfig) -> AsyncIterator[QwenEmbeddingProvider]:
    from atlasrag.providers.embedding.qwen import QwenEmbeddingProvider

    model = QwenEmbeddingProvider(device=config.embedding_device)
    cancelled = None
    try:
        await model.initialize(allow_download=False)
        yield model
    except asyncio.CancelledError as exc:
        cancelled = exc
        raise
    finally:
        # The pinned provider has no unload method. Discard the loaded state
        # even if an ingestion or retrieval caller still references the provider.
        with _preserve_cancellation(cancelled, "embedding"):
            model._loaded = None
            del model
            _collect_model_memory()


@asynccontextmanager
async def open_reranker(config: StrataConfig) -> AsyncIterator[BgeRerankerProvider]:
    from atlasrag.providers.reranker.bge import BgeRerankerProvider

    model = BgeRerankerProvider(device=config.reranker_device)
    cancelled = None
    try:
        await model.initialize(allow_download=False)
        yield model
    except asyncio.CancelledError as exc:
        cancelled = exc
        raise
    finally:
        with _preserve_cancellation(cancelled, "reranker"):
            model._loaded = None
            del model
            _collect_model_memory()


class PersonalRuntime:
    """Transfer only fully initialized resources to the MCP lifespan."""

    def __init__(self, config: StrataConfig, resources: AsyncExitStack) -> None:
        self.config = config
        self._resources = resources
        self._pg_lock = asyncio.Lock()
        self._query_lock = asyncio.Lock()
        self._catalog: PersonalCatalog | None = None
        self._query: PersonalSearch | None = None

    async def postgres(self) -> PersonalCatalog:
        if self._catalog is None:
            async with self._pg_lock:
                if self._catalog is None:
                    from strata.ingestion.schema import (
                        PersonalCatalog,
                        WorkspaceBinding,
                    )

                    async with resource_stack() as pending:
                        pool = await pending.enter_async_context(
                            open_postgres(self.config)
                        )
                        catalog = PersonalCatalog(
                            pool, WorkspaceBinding.from_config(self.config)
                        )
                        self._resources.push_async_callback(pending.pop_all().aclose)
                        self._resources.callback(setattr, self, "_catalog", None)
                        self._catalog = catalog
        return self._catalog

    async def query(self) -> PersonalSearch:
        catalog = await self.postgres()
        if self._query is None:
            async with self._query_lock:
                if self._query is None:
                    from strata.pipeline.budget import load_tokenizers
                    from strata.pipeline.retrieval import PersonalSearch

                    async with resource_stack() as pending:
                        await catalog.require_binding()
                        milvus = await pending.enter_async_context(
                            open_milvus(self.config)
                        )
                        await milvus.index.health()
                        embedding = await pending.enter_async_context(
                            open_embedding(self.config)
                        )
                        reranker = await pending.enter_async_context(
                            open_reranker(self.config)
                        )
                        tokenizers = await asyncio.to_thread(load_tokenizers)
                        search = PersonalSearch(
                            catalog, milvus.index, embedding, reranker, tokenizers
                        )
                        self._resources.push_async_callback(pending.pop_all().aclose)
                        self._resources.callback(setattr, self, "_query", None)
                        self._query = search
        return self._query
