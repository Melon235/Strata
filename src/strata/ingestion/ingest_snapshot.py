"""Command-line entry point for admitting a local KEP snapshot."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from atlasrag.config.models import RuntimeConfig
from atlasrag.providers.embedding.qwen import (
    QWEN_DIMENSION,
    QWEN_MODEL_ID,
    QWEN_REVISION,
    QwenEmbeddingProvider,
)
from atlasrag.providers.index.milvus import MilvusIndexProvider
from atlasrag.providers.index.schema import MILVUS_SCHEMA_VERSION_V2_ACL
from atlasrag.providers.reranker.bge import BGE_RERANKER_MODEL_ID, BGE_RERANKER_REVISION
from atlasrag.repositories.postgres.pool import PostgresPool
from atlasrag.services.ingestion.chunking import DEFAULT_CHUNKER_BEHAVIOR_VERSION
from psycopg.conninfo import conninfo_to_dict
from pymilvus import MilvusClient  # type: ignore[import-untyped]

from strata.adapters.atlasrag_adapter import PROJECTION_FORMAT_VERSION, AtlasRagAdapter
from strata.ingestion.kep_parser import (
    CHUNKER_VERSION,
    PARSER_VERSION,
    parse_kep,
    parse_sections,
)
from strata.models import (
    FrozenSnapshotManifest,
    IngestSnapshotResult,
    ParsedKepDocument,
    git_blob_sha,
    parse_kep_metadata,
)


def load_snapshot(
    manifest_path: Path, *, workspace: Path, subset: str | None = None
) -> tuple[FrozenSnapshotManifest, tuple[ParsedKepDocument, ...]]:
    manifest = FrozenSnapshotManifest.model_validate_json(manifest_path.read_bytes())
    workspace = workspace.resolve(strict=True)
    raw_root = (workspace / manifest.raw_root).resolve(strict=True)
    if not raw_root.is_relative_to(workspace) or not raw_root.is_dir():
        raise ValueError("snapshot raw_root must be a directory inside the workspace")

    selected = {entry.doc_id for entry in manifest.documents}
    if subset is not None:
        requested = {key.strip() for key in subset.split(",")}
        requested = {
            key if key.startswith("KEP-") else f"KEP-{key}" for key in requested
        }
        if not requested <= selected:
            raise ValueError(
                "STRATA_KEP_SUBSET names an entry absent from the manifest"
            )
        selected = requested
    parsed = tuple(
        parse_kep(raw_root, entry)
        for entry in manifest.documents
        if entry.doc_id in selected
    )
    return manifest, parsed


async def ingest_snapshot(
    adapter: AtlasRagAdapter,
    manifest: FrozenSnapshotManifest,
    documents: tuple[ParsedKepDocument, ...],
) -> IngestSnapshotResult:
    declared = {entry.doc_id: entry for entry in manifest.documents}
    if len({doc.entry.doc_id for doc in documents}) != len(documents) or any(
        declared.get(doc.entry.doc_id) != doc.entry for doc in documents
    ):
        raise ValueError("parsed documents must belong to the declared snapshot")
    for doc in documents:
        if git_blob_sha(doc.readme_bytes) != doc.entry.blob_sha:
            raise ValueError(f"Git blob mismatch: {doc.entry.file_path}")
        if git_blob_sha(doc.kep_yaml_bytes) != doc.entry.kep_yaml_blob_sha:
            raise ValueError(f"Git blob mismatch: {doc.entry.kep_yaml_path}")
        if (
            doc.metadata != parse_kep_metadata(doc.entry, doc.kep_yaml_bytes)
            or (doc.sections, doc.excluded_line_ranges) != parse_sections(doc.readme_bytes)
        ):
            raise ValueError(f"parsed KEP differs from frozen bytes: {doc.entry.doc_id}")
    observed = tuple(adapter.observation(manifest, doc) for doc in documents)
    await adapter.check_frozen(observed)
    reports = []
    for observation, doc in zip(observed, documents, strict=True):
        reports.append(await adapter.ingest_document(observation, doc))
    return IngestSnapshotResult(
        snapshot_id=manifest.snapshot_id, documents=tuple(reports)
    )


def ingestion_runtime(
    materialized_root: Path,
    postgres_dsn: str,
    milvus_uri: str,
    *,
    device: str,
) -> RuntimeConfig:
    """Bind the pinned AtlasRAG Part I contract for the standalone ingest CLI."""
    pg = conninfo_to_dict(postgres_dsn)
    milvus = urlsplit(milvus_uri)
    return RuntimeConfig.model_validate(
        {
            "infrastructure": {
                "knowledge_directory": str(materialized_root),
                "postgres_host": pg.get("host", "localhost"),
                "postgres_port": int(pg.get("port") or 5432),
                "postgres_database": pg.get("dbname", "strata"),
                "postgres_user": pg.get("user", "strata"),
                "postgres_password": pg.get("password") or "unused",
                "redis_host": "localhost",
                "redis_port": 16379,
                "milvus_host": milvus.hostname,
                "milvus_port": milvus.port or 19530,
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
                "model_device": device,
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
                "strata_projection_format_version": PROJECTION_FORMAT_VERSION,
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
                "log_directory": str(materialized_root),
                "log_queries": False,
            },
        }
    )


async def _run_ingest(manifest_path: Path) -> IngestSnapshotResult:
    workspace = Path.cwd()
    manifest, documents = load_snapshot(
        manifest_path, workspace=workspace, subset=os.environ.get("STRATA_KEP_SUBSET")
    )
    postgres_dsn = os.environ["STRATA_POSTGRES_DSN"]
    milvus_uri = os.environ.get("STRATA_MILVUS_URI", "http://127.0.0.1:29530")
    device = os.environ.get("STRATA_EMBEDDING_DEVICE", "cpu")
    root = workspace / "data/snapshots/materialized"
    runtime = ingestion_runtime(root, postgres_dsn, milvus_uri, device=device)
    pool = PostgresPool(postgres_dsn, max_size=runtime.runtime.postgres_pool_max_size)
    await pool.open()
    try:
        index = MilvusIndexProvider(
            MilvusClient(uri=milvus_uri, timeout=10),
            embedding_dimension=runtime.part_i.embedding_dimension,
        )
        try:
            embedding = QwenEmbeddingProvider(device=device)
            await embedding.initialize(allow_download=False)
            adapter = AtlasRagAdapter(
                postgres_dsn=postgres_dsn,
                pool=pool,
                index=index,
                embedding=embedding,
                runtime=runtime,
                materialized_root=root,
            )
            return await ingest_snapshot(adapter, manifest, documents)
        finally:
            await index.close()
    finally:
        await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--manifest",
        required=True,
        type=Path,
        help="Path to the frozen snapshot manifest",
    )
    args = parser.parse_args()
    if not os.environ.get("STRATA_POSTGRES_DSN"):
        parser.error("STRATA_POSTGRES_DSN is required")
    result = asyncio.run(_run_ingest(args.manifest))
    print(
        json.dumps(
            {
                **result.model_dump(mode="json"),
                "created": result.created,
                "reused": result.reused,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
