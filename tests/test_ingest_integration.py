"""G3 against migrated PostgreSQL, Milvus v2 ACL and pinned local Qwen."""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import socket
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import time
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from uuid import uuid4

import jwt
import psycopg
import pytest
import pytest_asyncio
import yaml
from atlasrag.application.document_build import DocumentBuildRunner
from atlasrag.config.fingerprint import pipeline_fingerprint
from atlasrag.domain.enums import ClassificationLevel, RetrievalBranchStatus
from atlasrag.domain.errors import CanonicalDataError
from atlasrag.domain.ingestion.source import SourceFile
from atlasrag.domain.mcp import (
    McpScopeDeniedError,
    SearchDomainDocsRequest,
    resolve_effective_scope,
)
from atlasrag.domain.requests import LocalRetrievalRequest, StrataScopeFilter
from atlasrag.graphs.indexing.contracts import BuildRequest, BuildResult
from atlasrag.mcp.auth import JwtPrincipalResolver
from atlasrag.mcp.config import McpAuthMode, McpConfig
from atlasrag.providers.embedding.qwen import QwenEmbeddingProvider
from atlasrag.providers.index.milvus import MilvusIndexProvider
from atlasrag.providers.parsing.markdown import MarkdownParser
from atlasrag.providers.parsing.routing import ParserRouter
from atlasrag.providers.parsing.text import TextParser
from atlasrag.repositories.postgres.locks import PostgresAdvisoryLockManager
from atlasrag.repositories.postgres.pool import PostgresPool
from atlasrag.repositories.postgres.records import IngestionStatus
from atlasrag.repositories.postgres.runtime_metadata import RuntimeMetadataRepository
from atlasrag.repositories.postgres.uow import PostgresUnitOfWork
from atlasrag.services.indexing.build import BuildResources, DocumentBuildServices
from atlasrag.services.local_evidence.profile import LocalEvidenceProfile
from atlasrag.services.local_evidence.retrieval import (
    BM25Retriever,
    DenseRetriever,
    HybridRetrievalService,
)
from atlasrag.services.local_evidence.scope import (
    PublishedRevision,
    PublishedRevisionSet,
    RetrievalFilterCompiler,
    RetrievalScopeBuilder,
)
from atlasrag.services.sync.current_repair import CurrentRepairOutcome
from atlasrag.services.sync.models import ServingSafety
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pymilvus import MilvusClient
from redis.asyncio import Redis

from strata.adapters.atlasrag_adapter import AtlasRagAdapter, ObservationConflict
from strata.ingestion.ingest_snapshot import (
    ingest_snapshot,
    ingestion_runtime,
    load_snapshot,
)
from strata.models import (
    KEP_DOMAIN,
    OPEN_ENDED_TS,
    FrozenSnapshotManifest,
    git_blob_sha,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor/AtlasRAG"
MANIFEST = ROOT / "data/snapshots/manifest.json"


@pytest.fixture(scope="module")
def endpoints():
    pg = os.getenv(
        "STRATA_TEST_POSTGRES_DSN",
        "postgresql://strata:strata_local_dev@127.0.0.1:15432/strata",
    )
    milvus = os.getenv("STRATA_TEST_MILVUS_URI", "http://127.0.0.1:29530")
    redis = os.getenv("STRATA_TEST_REDIS_URL", "redis://127.0.0.1:16379/0")
    pg_config = conninfo_to_dict(pg)
    coordinates = (
        (pg_config.get("host", "127.0.0.1"), int(pg_config.get("port", 5432))),
        (urlsplit(milvus).hostname, urlsplit(milvus).port or 19530),
        (urlsplit(redis).hostname, urlsplit(redis).port or 6379),
    )
    blocked = []
    for host, port in coordinates:
        try:
            with socket.create_connection((host, port), timeout=3):
                pass
        except PermissionError as exc:
            blocked.append(f"{host}:{port} ({exc})")
    if blocked:
        pytest.skip("local integration sockets denied: " + ", ".join(blocked))
    return pg, milvus, redis


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def qwen(endpoints):
    _, _, redis_url = endpoints
    async with Redis.from_url(redis_url, socket_connect_timeout=3) as redis:
        assert await redis.ping()
    device = os.getenv("STRATA_TEST_EMBEDDING_DEVICE", "cpu")
    model = QwenEmbeddingProvider(device=device)
    await model.initialize(allow_download=False)
    return model, device


class CountedEmbedding:
    def __init__(self, model):
        self.model = model
        self.embed_calls = 0

    @property
    def identity(self):
        return self.model.identity

    async def embed(self, texts):
        self.embed_calls += 1
        return await self.model.embed(texts)

    async def embed_query(self, text):
        return await self.model.embed_query(text)


class CountedIndex(MilvusIndexProvider):
    index_write_calls = 0

    async def delete_revision(self, *args):
        self.index_write_calls += 1
        return await super().delete_revision(*args)

    async def insert_revision_batch(self, *args, **kwargs):
        self.index_write_calls += 1
        return await super().insert_revision_batch(*args, **kwargs)

    async def upsert_structured_metadata_in_place(self, expected):
        self.index_write_calls += 1
        return await super().upsert_structured_metadata_in_place(expected)


class Environment:
    def __init__(self, root, dsn, adapter, client, collection):
        self.root = root
        self.dsn = dsn
        self.adapter = adapter
        self.client = client
        self.collection = collection

    async def sql(self, query, args=()):
        async with await psycopg.AsyncConnection.connect(
            self.dsn, row_factory=dict_row
        ) as conn:
            return await (await conn.execute(query, args)).fetchall()

    async def generation(self):
        return (
            await self.sql("SELECT generation FROM strata_corpus_state WHERE id=1")
        )[0]["generation"]

    async def rows(self, document_id):
        assert re.fullmatch(r"doc_[0-9a-f]{64}", document_id)
        rows = await asyncio.to_thread(
            self.client.query,
            collection_name=self.collection,
            filter=f'document_id == "{document_id}"',
            limit=8192,
            consistency_level="Strong",
            output_fields=[
                "chunk_id",
                "document_id",
                "revision_id",
                "file_name",
                "parent_id",
                "chunk_type",
                "source_type",
                "content",
                "sparse_text",
                "dense_vector",
                "structured_metadata",
                "domain_id",
                "classification_rank",
            ],
        )
        keyed = {row["chunk_id"]: row for row in rows}
        assert len(keyed) == len(rows)
        return keyed

    async def admit(self, snapshot_data):
        return await ingest_snapshot(self.adapter, *snapshot_data)

    async def build_native(self, name, text, *, strata_domain=False):
        root = self.root / "native"
        root.mkdir(exist_ok=True)
        (root / name).write_text(text)
        source = SourceFile.from_knowledge_directory(root, name)
        base = self.adapter.runtime.model_dump()
        part_i = base["part_i"]
        for key in (
            "strata_parser_version",
            "strata_chunker_version",
            "strata_projection_format_version",
        ):
            part_i.pop(key)
        runtime = type(self.adapter.runtime).model_validate(base)
        text_parser = TextParser()
        runner = DocumentBuildRunner(
            resources=BuildResources(
                config=runtime,
                uow_factory=lambda: PostgresUnitOfWork(self.adapter.pool),
                parsers=ParserRouter(
                    text_parser, text_parser, MarkdownParser(), text_parser
                ),
                embedding=self.adapter.embedding,
                index=self.adapter.index,
                clock=lambda: datetime.now(UTC),
            ),
            pool=self.adapter.pool,
            lock_manager_factory=PostgresAdvisoryLockManager,
            metadata_repository_factory=RuntimeMetadataRepository,
            max_concurrent_builds=1,
            pool_capacity=runtime.runtime.postgres_pool_max_size,
            initial_security=(KEP_DOMAIN, 0) if strata_domain else None,
        )
        result = await runner.build(
            BuildRequest(
                source=source,
                expected_pipeline_fingerprint=pipeline_fingerprint(runtime),
            )
        )
        assert result.outcome == "READY"
        return result.document_id


def _dsn_for_schema(dsn: str, schema: str) -> str:
    url = urlsplit(dsn)
    assert url.scheme in {"postgresql", "postgresql+psycopg"}
    # libpq treats a literal plus in the query as data.
    query = dict(parse_qsl(url.query.replace("+", "%2B"), keep_blank_values=True))
    query["options"] = f"{query.get('options', '')} -c search_path={schema}".strip()
    return url._replace(
        scheme="postgresql", query=urlencode(query, quote_via=quote)
    ).geturl()


@pytest_asyncio.fixture(loop_scope="module")
async def env(endpoints, qwen, tmp_path):
    pg, milvus, _ = endpoints
    model, device = qwen
    name = "strata_p11_" + uuid4().hex
    async with await psycopg.AsyncConnection.connect(pg, autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        try:
            dsn = _dsn_for_schema(pg, name)
            await asyncio.to_thread(
                subprocess.run,
                [
                    sys.executable,
                    "-m",
                    "alembic",
                    "-c",
                    "alembic.ini",
                    "upgrade",
                    "head",
                ],
                cwd=VENDOR,
                env={**os.environ, "ATLASRAG_POSTGRES_DSN": dsn},
                check=True,
                timeout=60,
            )
            pool = PostgresPool(dsn, max_size=16, timeout=8)
            try:
                await pool.open()
                client = await asyncio.to_thread(MilvusClient, uri=milvus, timeout=8)
                try:
                    materialized = tmp_path / "materialized"
                    runtime = ingestion_runtime(
                        materialized, dsn, milvus, device=device
                    )
                    index = CountedIndex(
                        client,
                        embedding_dimension=runtime.part_i.embedding_dimension,
                        collection_name=name,
                    )
                    adapter = AtlasRagAdapter(
                        postgres_dsn=dsn,
                        pool=pool,
                        index=index,
                        embedding=CountedEmbedding(model),
                        runtime=runtime,
                        materialized_root=materialized,
                    )
                    yield Environment(tmp_path, dsn, adapter, client, name)
                finally:
                    try:
                        if await asyncio.to_thread(client.has_collection, name):
                            await asyncio.to_thread(client.drop_collection, name)
                    finally:
                        await asyncio.to_thread(client.close)
            finally:
                await pool.close()
        finally:
            await admin.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name))
            )


@pytest.fixture(scope="module")
def frozen():
    return load_snapshot(MANIFEST, workspace=ROOT)


def variation(
    env,
    frozen,
    name,
    *,
    kep="9901",
    start,
    stop=OPEN_ENDED_TS,
    commit_ts=None,
    status=None,
    see_also=None,
):
    manifest, documents = frozen
    doc = next(item for item in documents if item.entry.kep_id == kep)
    original = doc.entry
    raw_root = env.root / "raw" / name
    readme = raw_root / original.file_path
    readme.parent.mkdir(parents=True)
    readme.write_bytes(doc.readme_bytes)
    yaml_bytes = (ROOT / manifest.raw_root / original.kep_yaml_path).read_bytes()
    if status is not None or see_also is not None:
        metadata = yaml.safe_load(yaml_bytes)
        if status is not None:
            metadata["status"] = status
        if see_also is not None:
            metadata["see-also"] = see_also
        yaml_bytes = yaml.safe_dump(metadata, sort_keys=False).encode()
    (raw_root / original.kep_yaml_path).write_bytes(yaml_bytes)
    commit_sha = git_blob_sha(name.encode())
    entry = original.model_dump() | {
        "doc_commit_sha": commit_sha,
        "kep_yaml_blob_sha": git_blob_sha(yaml_bytes),
        "valid_from_ts": start,
        "valid_to_ts": stop,
        "synthetic": True,
    }
    values = manifest.model_dump() | {
        "snapshot_id": name,
        "doc_commit_sha": commit_sha,
        "doc_commit_ts": start + 100 if commit_ts is None else commit_ts,
        "raw_root": raw_root.relative_to(env.root).as_posix(),
        "documents": [entry],
    }
    path = env.root / f"{name}.json"
    path.write_text(FrozenSnapshotManifest.model_validate(values).model_dump_json())
    return load_snapshot(path, workspace=env.root)


async def caller(principal_id="alice", *, iat=None):
    issued = int(time()) if iat is None else iat
    secret = secrets.token_urlsafe(48)
    config = McpConfig(
        enabled=True,
        auth_mode=McpAuthMode.HS256_SHARED_SECRET,
        issuer="strata-tests",
        audience="strata-tests",
        hs256_secret=secret,
    )
    token = jwt.encode(
        {
            "iss": "strata-tests",
            "aud": "strata-tests",
            "sub": principal_id,
            "atlasrag_domains": [KEP_DOMAIN],
            "security_clearance": "PUBLIC_INTERNAL",
            "iat": issued,
            "exp": issued + 120,
        },
        secret,
        algorithm="HS256",
    )
    principal = await JwtPrincipalResolver(config).resolve(
        f"Bearer {token}", now_epoch=issued
    )
    return resolve_effective_scope(
        principal, SearchDomainDocsRequest(query="design")
    ), issued


async def visible(env, ts, identity=None):
    scope, issued = await caller() if identity is None else identity
    return await env.adapter.authorized_at(scope, issued_at=issued, target_commit_ts=ts)


class NeverLoadGlobal:
    async def load(self):
        raise AssertionError("Strata fell back to the global PG snapshot")


async def retrieve(
    env,
    ts,
    query,
    *,
    identity=None,
    roles=None,
    doc_ids=None,
    statuses=None,
    published=None,
):
    scope_builder = RetrievalScopeBuilder()
    scope = scope_builder.build_strata_scope(
        StrataScopeFilter(
            target_commit_ts=ts,
            section_roles=roles,
            logical_doc_ids=doc_ids,
            kep_statuses=statuses,
        ),
        authorized_domains=(KEP_DOMAIN,),
        classification_ceiling=ClassificationLevel.PUBLIC_INTERNAL,
    )
    profile = LocalEvidenceProfile()
    service = HybridRetrievalService(
        scope_builder=scope_builder,
        snapshot=NeverLoadGlobal(),
        compiler=RetrievalFilterCompiler(),
        dense=DenseRetriever(
            embedding=env.adapter.embedding, search=env.adapter.index, profile=profile
        ),
        bm25=BM25Retriever(search=env.adapter.index, profile=profile),
    )
    if published is None:
        published = (await visible(env, ts, identity)).published
    return await service.retrieve(
        LocalRetrievalRequest(original_query=query, retrieval_query=query),
        scope=scope,
        published=published,
    )


def _both(result):
    return (result.dense.candidates, result.bm25.candidates)


def _parents_visible(rows):
    return {ob.doc_id for ob in rows.observations.values()}


async def test_g3_1_empty_database_native_coexistence_verification_and_repair(
    env, frozen
):
    assert (
        await env.sql(
            "SELECT domain_id FROM domain_security_state WHERE domain_id=%s",
            (KEP_DOMAIN,),
        )
        == []
    )
    await env.adapter.initialize()
    assert await env.generation() == 1
    assert await env.sql(
        "SELECT domain_epoch FROM domain_security_state WHERE domain_id=%s",
        (KEP_DOMAIN,),
    ) == [{"domain_epoch": 1}]
    plain = await env.build_native(
        "normal.txt", "A native text payload with no Strata metadata."
    )
    table = await env.build_native(
        "native.md",
        "| Key | Value |\n| --- | --- |\n| field | example |\n",
    )
    before_plain, before_table = await env.rows(plain), await env.rows(table)
    assert [row["chunk_type"] for row in before_plain.values()] == ["TEXT_CHILD"]
    assert [row["chunk_type"] for row in before_table.values()] == ["TABLE"]
    assert all(
        "strata" not in row["structured_metadata"]
        for row in (*before_plain.values(), *before_table.values())
    )
    assert (
        before_plain[next(iter(before_plain))]["structured_metadata"]["source_anchor"]
        is None
    )
    result = await env.admit(frozen)
    assert (result.created, result.reused) == (3, 0)
    for doc in result.documents:
        rows = await env.rows(doc.physical_document_id)
        assert rows and all(row["chunk_type"] == "TEXT_CHILD" for row in rows.values())
        assert all(
            row["structured_metadata"]["strata"]["doc_id"] == doc.doc_id
            for row in rows.values()
        )
    assert await env.rows(plain) == before_plain
    assert await env.rows(table) == before_table
    clean = await env.adapter.verify()
    assert clean.serving_safety is ServingSafety.SAFE_TO_SERVE
    d = result.documents[-1].physical_document_id
    original = await env.rows(d)
    row = next(iter(original.values()))
    tampered = {
        **row,
        "structured_metadata": {
            key: value
            for key, value in row["structured_metadata"].items()
            if key != "strata"
        },
    }
    await asyncio.to_thread(env.client.upsert, env.collection, [tampered])
    assert (await env.adapter.verify()).mismatched_records == 1
    assert await env.adapter.repair_current(d) is CurrentRepairOutcome.REPAIRED
    assert (await env.adapter.verify()).serving_safety is ServingSafety.SAFE_TO_SERVE
    assert {
        key: v["structured_metadata"] for key, v in (await env.rows(d)).items()
    } == {key: v["structured_metadata"] for key, v in original.items()}


async def test_verify_rejects_deleted_document_with_published_observation(env, frozen):
    snapshot = variation(env, frozen, "missing-document", start=10, stop=20)
    (published,) = (await env.admit(snapshot)).documents
    d = published.physical_document_id
    assert await env.rows(d)
    assert (await env.adapter.verify()).serving_safety is ServingSafety.SAFE_TO_SERVE
    query = "SELECT * FROM strata_observations WHERE physical_document_id=%s AND published"
    before = await env.sql(query, (d,))
    assert len(before) == 1

    await env.adapter.index.delete_document(d)
    async with PostgresUnitOfWork(env.adapter.pool) as unit:
        await unit.chunks.delete_document(d)
        await unit.elements.delete_document(d)
        assert await unit.documents.delete(d) == 1
        await unit.commit()

    assert not await env.rows(d)
    assert await env.sql(query, (d,)) == before
    result = await env.adapter.verify()
    assert result.serving_safety is ServingSafety.UNSAFE_TO_SERVE
    assert "STRATA_PUBLISHED_CURRENT_MISMATCH" in result.unsafe_reasons


async def test_g3_2_exact_replay_has_no_embedding_index_writes_or_new_generation(
    env, frozen
):
    initial = await env.admit(frozen)
    before = (
        env.adapter.embedding.embed_calls,
        env.adapter.index.index_write_calls,
        await env.generation(),
        await env.sql("SELECT count(*) FROM strata_observations"),
        [len(await env.rows(doc.physical_document_id)) for doc in initial.documents],
    )
    again = await env.admit(frozen)
    assert (again.created, again.reused) == (0, 3)
    assert [doc.observation_id for doc in again.documents] == [
        doc.observation_id for doc in initial.documents
    ]
    assert before == (
        env.adapter.embedding.embed_calls,
        env.adapter.index.index_write_calls,
        await env.generation(),
        await env.sql("SELECT count(*) FROM strata_observations"),
        [len(await env.rows(doc.physical_document_id)) for doc in initial.documents],
    )


async def test_g3_3_successor_closure_overlap_and_relational_constraints(env, frozen):
    older = variation(env, frozen, "older", start=10, commit_ts=100)
    newer = variation(
        env, frozen, "newer", start=20, commit_ts=110, status="implemented"
    )
    first = (await env.admit(older)).documents[0]
    assert await env.generation() == 2
    next_ = (await env.admit(newer)).documents[0]
    assert await env.generation() == 3
    assert first.physical_document_id != next_.physical_document_id
    rows = await env.sql(
        """
        SELECT o.observation_id, o.valid_to_ts, o.declared_valid_to_ts, o.closed_at_ts,
               o.blob_sha, o.kep_status, d.current_revision_id
        FROM strata_observations o JOIN documents d ON o.physical_document_id=d.document_id
        ORDER BY valid_from_ts
        """
    )
    old, new = rows
    assert (old["valid_to_ts"], old["closed_at_ts"], old["declared_valid_to_ts"]) == (
        20,
        20,
        OPEN_ENDED_TS,
    )
    assert old["blob_sha"] == new["blob_sha"]
    assert (old["kep_status"], new["kep_status"]) == ("provisional", "implemented")
    assert old["current_revision_id"] == first.physical_revision_id
    assert new["current_revision_id"] == next_.physical_revision_id
    assert {
        v["structured_metadata"]["strata"]["valid_to_ts"]
        for v in (await env.rows(first.physical_document_id)).values()
    } == {20}

    await env.adapter.set_kep_acl("KEP-9901", ["alice"])
    assert [
        o.observation_id for o in (await visible(env, 19)).observations.values()
    ] == [first.observation_id]
    assert [
        o.observation_id for o in (await visible(env, 20)).observations.values()
    ] == [next_.observation_id]
    counts = (
        await env.generation(),
        env.adapter.embedding.embed_calls,
        env.adapter.index.index_write_calls,
    )
    assert (await env.admit(older)).reused == 1
    assert counts == (
        await env.generation(),
        env.adapter.embedding.embed_calls,
        env.adapter.index.index_write_calls,
    )
    changed = older[0].model_copy(update={"doc_commit_ts": 101})
    with pytest.raises(ObservationConflict, match="conflicting frozen metadata"):
        await env.admit((changed, older[1]))
    assert counts == (
        await env.generation(),
        env.adapter.embedding.embed_calls,
        env.adapter.index.index_write_calls,
    )

    conflict = variation(env, frozen, "overlap-fixed", kep="3329", start=10, stop=30)
    await env.admit(conflict)
    generation = await env.generation()
    with pytest.raises(ObservationConflict, match="overlapping"):
        await env.admit(
            variation(env, frozen, "overlap-bad", kep="3329", start=20, stop=25)
        )
    assert await env.generation() == generation
    assert (
        await env.sql(
            "SELECT 1 FROM strata_observations WHERE snapshot_id='overlap-bad' AND published"
        )
        == []
    )
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        await env.sql(
            "UPDATE strata_observations SET physical_document_id=%s, physical_revision_id=%s WHERE snapshot_id=%s RETURNING observation_id",
            (first.physical_document_id, first.physical_revision_id, "overlap-fixed"),
        )
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        await env.sql(
            "UPDATE strata_chunk_provenance SET blob_sha=%s WHERE physical_document_id=%s RETURNING chunk_id",
            ("0" * 40, first.physical_document_id),
        )
    # Copy the frozen observation and change its start so just the (snapshot_id, doc_id) key collides.
    fields = await env.sql(
        "SELECT * FROM strata_observations WHERE snapshot_id='overlap-fixed'"
    )
    fields[0].update({"observation_id": "another", "valid_from_ts": 11})
    keys = list(fields[0])
    insert = sql.SQL(
        "INSERT INTO strata_observations ({}) VALUES ({}) RETURNING observation_id"
    ).format(
        sql.SQL(", ").join(map(sql.Identifier, keys)),
        sql.SQL(", ").join(sql.Placeholder() for _ in keys),
    )
    with pytest.raises(psycopg.errors.UniqueViolation):
        await env.sql(insert, tuple(fields[0].values()))


async def test_conflicting_physical_versions_serialize_by_logical_kep(
    env, frozen, monkeypatch
):
    first = variation(env, frozen, "race-first", start=10, stop=25)
    second = variation(
        env, frozen, "race-second", start=20, stop=30, status="implemented"
    )
    winner = env.adapter.observation(first[0], first[1][0])
    loser = env.adapter.observation(second[0], second[1][0])
    assert winner.doc_id == loser.doc_id
    assert winner.physical_document_id != loser.physical_document_id
    await env.adapter.set_kep_acl(winner.doc_id, ["alice"])
    generation = await env.generation()

    staged, release = asyncio.Event(), asyncio.Event()
    write_lock = env.adapter._kep_write_lock
    stage = env.adapter._stage
    owner_pid = None

    @asynccontextmanager
    async def observe_lock(doc_id):
        nonlocal owner_pid
        async with write_lock(doc_id) as lease:
            if owner_pid is None:
                owner_pid = lease.info.backend_pid
            yield lease

    async def pause_after_stage(pending, provenance):
        result = await stage(pending, provenance)
        assert pending.physical_document_id == winner.physical_document_id
        staged.set()
        await release.wait()
        return result

    async def reject_overlap():
        with pytest.raises(ObservationConflict, match="overlapping"):
            await env.admit(second)

    with monkeypatch.context() as patch:
        patch.setattr(env.adapter, "_kep_write_lock", observe_lock)
        patch.setattr(env.adapter, "_stage", pause_after_stage)
        async with asyncio.TaskGroup() as tasks:
            first_task = tasks.create_task(env.admit(first))
            await asyncio.wait_for(staged.wait(), timeout=15)
            assert owner_pid is not None
            tasks.create_task(reject_overlap())
            try:
                async with asyncio.timeout(15):
                    while True:
                        [state] = await env.sql(
                            """
                            SELECT EXISTS (
                              SELECT 1 FROM pg_locks
                              WHERE locktype='advisory' AND NOT granted
                                AND %s = ANY(pg_blocking_pids(pid))
                            ) AS waiting
                            """,
                            (owner_pid,),
                        )
                        if state["waiting"]:
                            break
                        await asyncio.sleep(0.05)
            finally:
                release.set()

    assert first_task.result().created == 1
    assert await env.generation() == generation + 1
    winning_pair = (winner.physical_document_id, winner.physical_revision_id)
    assert (await visible(env, 22)).published.pairs == (winning_pair,)
    assert not (await visible(env, 27)).published.revisions
    matches = await retrieve(env, 22, "PreemptedByScheduler")
    for branch in (matches.dense, matches.bm25):
        assert branch.status is RetrievalBranchStatus.OK
        assert {(hit.document_id, hit.revision_id) for hit in branch.candidates} == {
            winning_pair
        }
    assert not await env.rows(loser.physical_document_id)
    assert not await env.sql(
        "SELECT current_revision_id FROM documents WHERE document_id=%s",
        (loser.physical_document_id,),
    )
    assert not await env.sql(
        "SELECT 1 FROM strata_observations WHERE physical_document_id=%s",
        (loser.physical_document_id,),
    )
    assert (await env.adapter.verify()).serving_safety is ServingSafety.SAFE_TO_SERVE


def _without_envelope(rows):
    return {
        key: {
            **row,
            "structured_metadata": {
                **row["structured_metadata"],
                "strata": {
                    field: val
                    for field, val in row["structured_metadata"]["strata"].items()
                    if field not in {"valid_from_ts", "valid_to_ts"}
                },
            },
        }
        for key, row in rows.items()
    }


async def test_g3_4_disjoint_observations_vector_fidelity_and_concurrent_envelope(
    env, frozen, monkeypatch
):
    base = variation(env, frozen, "base", start=10, stop=20)
    right = variation(env, frozen, "right", start=30, stop=40, see_also=["3939"])
    original = (await env.admit(base)).documents[0]
    await env.adapter.set_kep_acl("KEP-9901", ["alice"])
    before = await env.rows(original.physical_document_id)
    embeds = env.adapter.embedding.embed_calls

    # Pause the right writer while it holds the KEP lock and updates the projection.
    inside, release, second_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    op = env.adapter.index.upsert_structured_metadata_in_place
    lock = env.adapter._kep_write_lock

    async def blocked_write(projections):
        if not inside.is_set():
            inside.set()
            await asyncio.wait_for(release.wait(), timeout=15)
        await op(projections)

    @asynccontextmanager
    async def watched_lock(doc_id):
        if inside.is_set():
            second_entered.set()
        async with lock(doc_id) as lease:
            yield lease

    left = variation(env, frozen, "left", start=5, stop=8)
    with monkeypatch.context() as patch:
        patch.setattr(env.adapter, "_kep_write_lock", watched_lock)
        patch.setattr(
            env.adapter.index, "upsert_structured_metadata_in_place", blocked_write
        )
        async with asyncio.TaskGroup() as tasks:
            task_right = tasks.create_task(env.admit(right))
            await asyncio.wait_for(inside.wait(), timeout=15)
            task_left = tasks.create_task(env.admit(left))
            try:
                await asyncio.wait_for(second_entered.wait(), timeout=15)
                assert not task_left.done()
            finally:
                release.set()
    second = task_right.result().documents[0]
    third = task_left.result().documents[0]
    assert (
        original.physical_document_id
        == second.physical_document_id
        == third.physical_document_id
    )
    after = await env.rows(original.physical_document_id)
    assert _without_envelope(before) == _without_envelope(after)
    assert env.adapter.embedding.embed_calls == embeds
    assert {
        (
            row["structured_metadata"]["strata"]["valid_from_ts"],
            row["structured_metadata"]["strata"]["valid_to_ts"],
        )
        for row in after.values()
    } == {(5, 40)}
    for ts, expected in [
        (5, third),
        (8, None),
        (10, original),
        (19, original),
        (20, None),
        (29, None),
        (30, second),
        (39, second),
        (40, None),
    ]:
        observed = await visible(env, ts)
        assert [o.observation_id for o in observed.observations.values()] == (
            [] if expected is None else [expected.observation_id]
        )
        assert all(
            bool(candidates) == (expected is not None)
            for candidates in _both(await retrieve(env, ts, "Preemption Retry Matrix"))
        )
        if expected is second:
            found = next(iter(observed.observations.values()))
            assert found.doc_commit_sha == right[
                0
            ].doc_commit_sha and found.see_also == ("KEP-3939",)
        if expected is original:
            found = next(iter(observed.observations.values()))
            assert found.doc_commit_sha == base[
                0
            ].doc_commit_sha and found.see_also == ("KEP-3329",)
    assert (await env.adapter.verify()).serving_safety is ServingSafety.SAFE_TO_SERVE


class Interrupted(RuntimeError):
    pass


async def test_interrupted_publish_blocks_overlapping_snapshot_until_recovered(
    env, frozen, monkeypatch
):
    first = variation(env, frozen, "interrupted-a", start=10, stop=25)
    second = variation(
        env, frozen, "overlapping-b", start=20, stop=30, status="implemented"
    )
    a = env.adapter.observation(first[0], first[1][0])
    b = env.adapter.observation(second[0], second[1][0])
    assert a.doc_id == b.doc_id
    assert a.physical_document_id != b.physical_document_id
    await env.adapter.set_kep_acl(a.doc_id, ["alice"])
    generation = await env.generation()

    async def stop_before_strata_publish(_pending):
        raise Interrupted("committed vendor current")

    with monkeypatch.context() as patch:
        patch.setattr(env.adapter, "_publish", stop_before_strata_publish)
        with pytest.raises(Interrupted, match="vendor current"):
            await env.admit(first)

    assert await env.sql(
        """
        SELECT o.published, d.current_revision_id FROM strata_observations AS o
        JOIN documents AS d ON d.document_id=o.physical_document_id
        WHERE o.observation_id=%s
        """,
        (a.observation_id,),
    ) == [{"published": False, "current_revision_id": a.physical_revision_id}]
    assert await env.rows(a.physical_document_id)
    assert await env.generation() == generation

    async def unexpected_build(*_args):
        pytest.fail("The overlapping snapshot or interrupted current reached vendor build")

    monkeypatch.setattr(env.adapter, "_build", unexpected_build)
    with pytest.raises(ObservationConflict, match=re.escape(a.snapshot_id)):
        await env.admit(second)
    assert not await env.sql(
        "SELECT 1 FROM strata_observations WHERE physical_document_id=%s",
        (b.physical_document_id,),
    )
    assert not await env.sql(
        "SELECT 1 FROM documents WHERE document_id=%s", (b.physical_document_id,)
    )
    assert not await env.rows(b.physical_document_id)
    assert await env.generation() == generation

    recovered = await env.admit(first)
    assert recovered.created == 1
    assert recovered.documents[0].observation_id == a.observation_id
    assert await env.generation() == generation + 1
    pair = (a.physical_document_id, a.physical_revision_id)
    assert (await visible(env, 22)).published.pairs == (pair,)
    matches = await retrieve(env, 22, "PreemptedByScheduler")
    for branch in (matches.dense, matches.bm25):
        assert branch.status is RetrievalBranchStatus.OK
        assert {(hit.document_id, hit.revision_id) for hit in branch.candidates} == {pair}

    with pytest.raises(ObservationConflict, match="overlapping observations"):
        await env.admit(second)
    assert await env.generation() == generation + 1
    assert (await env.adapter.verify()).serving_safety is ServingSafety.SAFE_TO_SERVE


async def test_recovery_rejects_granted_unpublished_document_without_current(
    env, frozen, monkeypatch
):
    snapshot = variation(env, frozen, "unpublished-grants", start=10, stop=20)
    pending = env.adapter.observation(snapshot[0], snapshot[1][0])
    d = pending.physical_document_id
    persist = DocumentBuildServices.persist_parsed

    async def stop_after_parse(self, document):
        await persist(self, document)
        raise Interrupted("durable PARSED")

    with monkeypatch.context() as patch:
        patch.setattr(DocumentBuildServices, "persist_parsed", stop_after_parse)
        with pytest.raises(Interrupted, match="PARSED"):
            await env.admit(snapshot)

    row = await env.sql(
        """
        UPDATE documents SET acl_principals=%s WHERE document_id=%s
        RETURNING current_revision_id, acl_principals
        """,
        (Jsonb(["alice"]), d),
    )
    assert row == [{"current_revision_id": None, "acl_principals": ["alice"]}]
    generation = await env.generation()

    async def unexpected_build(*_args):
        pytest.fail("An unpublished document with grants reached build or recovery")

    monkeypatch.setattr(env.adapter, "_build", unexpected_build)
    with pytest.raises(CanonicalDataError):
        await env.admit(snapshot)
    assert await env.generation() == generation
    assert await env.sql(
        "SELECT published FROM strata_observations WHERE physical_document_id=%s", (d,)
    ) == [{"published": False}]
    assert await env.sql(
        "SELECT current_revision_id, acl_principals FROM documents WHERE document_id=%s",
        (d,),
    ) == row


async def test_g3_5_recovery_after_parsed_vendor_publish_partial_upsert_and_nonready(
    env, frozen, monkeypatch
):
    first = variation(env, frozen, "parse-stop", start=10, stop=20)
    await env.adapter.set_kep_acl("KEP-9901", ["alice"])
    original_persist = DocumentBuildServices.persist_parsed

    async def stop_after_parse(self, document):
        await original_persist(self, document)
        raise Interrupted("durable PARSED")

    with monkeypatch.context() as patch:
        patch.setattr(DocumentBuildServices, "persist_parsed", stop_after_parse)
        with pytest.raises(Interrupted, match="PARSED"):
            await env.admit(first)
    stored = await env.sql("SELECT ingestion_status, acl_principals FROM documents")
    assert stored == [
        {"ingestion_status": IngestionStatus.PARSED.value, "acl_principals": []}
    ]
    assert not (await visible(env, 10)).observations
    anchors = await env.sql("SELECT * FROM strata_chunk_provenance ORDER BY chunk_id")
    recovered = (await env.admit(first)).documents[0]
    assert (
        await env.sql("SELECT * FROM strata_chunk_provenance ORDER BY chunk_id")
        == anchors
    )
    assert (await visible(env, 10)).observations

    late = variation(
        env, frozen, "publish-stop", start=30, stop=40, status="implemented"
    )

    async def stop_before_strata_publish(*_args):
        raise Interrupted("committed vendor current")

    with monkeypatch.context() as patch:
        patch.setattr(env.adapter, "_publish", stop_before_strata_publish)
        with pytest.raises(Interrupted, match="vendor current"):
            await env.admit(late)
    assert (await visible(env, 10)).observations and not (
        await visible(env, 30)
    ).observations
    embeds = env.adapter.embedding.embed_calls
    late_doc = (await env.admit(late)).documents[0]
    assert (
        env.adapter.embedding.embed_calls == embeds
        and (await visible(env, 30)).observations
    )

    farther = variation(
        env, frozen, "expansion-stop", start=50, stop=60, status="implemented"
    )
    update = env.adapter.index.upsert_structured_metadata_in_place

    async def partial(rows):
        await update(rows[:1])
        raise Interrupted("partially updated index")

    before = await env.rows(late_doc.physical_document_id)
    with monkeypatch.context() as patch:
        patch.setattr(env.adapter.index, "upsert_structured_metadata_in_place", partial)
        with pytest.raises(Interrupted, match="partially updated"):
            await env.admit(farther)
    assert all(_both(await retrieve(env, 30, "Preemption Retry Matrix")))
    assert not (await visible(env, 50)).observations
    assert (await env.admit(farther)).created == 1
    assert _without_envelope(
        await env.rows(late_doc.physical_document_id)
    ) == _without_envelope(before)
    assert env.adapter.embedding.embed_calls == embeds

    nonready = variation(env, frozen, "nonready", start=70, stop=80, status="withdrawn")

    async def source_mutated(_self, request):
        context = env.adapter.observation(nonready[0], nonready[1][0])
        return BuildResult(
            document_id=context.physical_document_id,
            revision_id=request.expected_revision_id,
            outcome="SOURCE_MUTATED",
        )

    with monkeypatch.context() as patch:
        patch.setattr(DocumentBuildRunner, "build", source_mutated)
        with pytest.raises(ValueError, match="SOURCE_MUTATED"):
            await env.admit(nonready)
    assert not (await visible(env, 70)).observations
    assert (await visible(env, 10)).observations
    assert len(await env.rows(recovered.physical_document_id)) == sum(
        row["chunk_type"] == "child" for row in anchors
    )


async def test_g3_6_acl_fixed_domain_and_real_revocation_watermark(
    env, frozen, monkeypatch
):
    older = variation(
        env, frozen, "p1", kep="3939", start=1, stop=10, status="provisional"
    )
    newer = variation(env, frozen, "p2", kep="3939", start=20, stop=30)
    ref = variation(env, frozen, "ref", kep="3329", start=1, stop=30)
    first = (await env.admit(older)).documents[0]
    await env.admit(ref)
    assert not (await visible(env, 5)).observations
    before_grant = (
        await env.sql(
            "SELECT domain_epoch,min_token_iat FROM domain_security_state WHERE domain_id=%s",
            (KEP_DOMAIN,),
        )
    )[0]
    await env.adapter.set_kep_acl("KEP-6677", ["alice"])
    after_grant = (
        await env.sql(
            "SELECT domain_epoch,min_token_iat FROM domain_security_state WHERE domain_id=%s",
            (KEP_DOMAIN,),
        )
    )[0]
    assert after_grant["domain_epoch"] > before_grant["domain_epoch"]
    assert after_grant["min_token_iat"] == before_grant["min_token_iat"]
    await env.adapter.set_kep_acl("KEP-3329", ["alice", "bob"])
    await env.adapter.set_kep_acl("KEP-3939", ["alice"])
    assert _parents_visible(await visible(env, 5)) == {"KEP-3329", "KEP-3939"}
    bob = await caller("bob")
    assert _parents_visible(await visible(env, 5, bob)) == {"KEP-3329"}

    snapshot = await env.rows(first.physical_document_id)
    acl = await env.sql("SELECT * FROM strata_kep_acl WHERE doc_id='KEP-3939'")
    for params in ({"domain_id": "wrong-domain"}, {"classification_rank": 3}):
        with pytest.raises(ValueError, match="fixed domain"):
            await env.adapter.set_kep_acl("KEP-3939", ["bob"], **params)
    assert await env.rows(first.physical_document_id) == snapshot
    assert await env.sql("SELECT * FROM strata_kep_acl WHERE doc_id='KEP-3939'") == acl

    # Build D2, revoke while it is physically current but still Strata-staged, then publish D2.
    before = (
        await env.sql(
            "SELECT domain_epoch,min_token_iat FROM domain_security_state WHERE domain_id=%s",
            (KEP_DOMAIN,),
        )
    )[0]
    stale = await caller(iat=int(time()) - 1)
    publish = env.adapter._publish

    async def revoke_then_publish(pending):
        unpublished = await env.sql(
            "SELECT acl_principals FROM documents WHERE document_id=%s",
            (pending.physical_document_id,),
        )
        assert unpublished == [{"acl_principals": []}]
        await env.adapter.set_kep_acl("KEP-3939", [])
        return await publish(pending)

    with monkeypatch.context() as patch:
        patch.setattr(env.adapter, "_publish", revoke_then_publish)
        await env.admit(newer)
    state = (
        await env.sql(
            "SELECT domain_epoch,min_token_iat FROM domain_security_state WHERE domain_id=%s",
            (KEP_DOMAIN,),
        )
    )[0]
    assert (
        state["domain_epoch"] > before["domain_epoch"]
        and state["min_token_iat"] > before["min_token_iat"]
    )
    with pytest.raises(McpScopeDeniedError, match="Token grants require renewal"):
        await visible(env, 5, stale)
    renewed = await caller(iat=state["min_token_iat"] + 1)
    for ts in (5, 25):
        assert _parents_visible(await visible(env, ts, renewed)) == {"KEP-3329"}

    # Reverse the order: both physical versions are already published when revocation runs.
    await env.adapter.set_kep_acl("KEP-3939", ["alice"])
    for ts in (5, 25):
        assert _parents_visible(await visible(env, ts, renewed)) == {
            "KEP-3329",
            "KEP-3939",
        }
    await env.adapter.set_kep_acl("KEP-3939", [])
    physical = await env.sql(
        """
        SELECT d.acl_principals FROM documents d JOIN strata_content_versions v
        ON d.document_id=v.physical_document_id WHERE v.doc_id='KEP-3939' ORDER BY d.document_id
        """
    )
    assert physical == [{"acl_principals": []}, {"acl_principals": []}]
    watermark = (
        await env.sql(
            "SELECT min_token_iat FROM domain_security_state WHERE domain_id=%s",
            (KEP_DOMAIN,),
        )
    )[0]["min_token_iat"]
    for identity in (
        await caller(iat=watermark + 1),
        await caller("bob", iat=watermark + 1),
    ):
        assert all(
            [
                _parents_visible(await visible(env, ts, identity)) == {"KEP-3329"}
                for ts in (5, 25)
            ]
        )


async def test_g3_7_real_dense_and_bm25_filter_json_and_pg_exact_pairs(
    env, frozen, monkeypatch
):
    provisional = variation(env, frozen, "window-a", start=10, stop=20)
    later = variation(env, frozen, "window-b", start=30, stop=40)
    await env.admit(provisional)
    await env.admit(later)
    withheld = (
        await env.admit(variation(env, frozen, "other", kep="3329", start=10, stop=40))
    ).documents[0]
    native = await env.build_native(
        "normal.txt", "Preemption Retry Matrix and backoffLimit", strata_domain=True
    )
    await env.adapter.set_kep_acl("KEP-9901", ["alice"])
    await env.adapter.set_kep_acl("KEP-3329", ["bob"])
    scope, issued = await caller()
    authorized = await visible(env, 19, (scope, issued))
    assert len(authorized.published.revisions) == 1
    doc = authorized.published.revisions[0]
    assert doc.document_id != withheld.physical_document_id
    provenance = {
        row["chunk_id"]: row
        for row in await env.sql(
            """
            SELECT chunk_id, section_path, section_role, line_start, line_end
            FROM strata_chunk_provenance
            WHERE physical_document_id=%s AND physical_revision_id=%s AND chunk_type='child'
            """,
            (doc.document_id, doc.revision_id),
        )
    }
    (table_child,) = (
        key
        for key, row in provenance.items()
        if row["section_path"] == "Design Details > Preemption Retry Matrix"
        and (row["line_start"], row["line_end"]) == (19, 22)
    )
    (alternative_child,) = (
        key
        for key, row in provenance.items()
        if row["section_path"] == "Alternatives > Reuse backoffLimit directly"
        and (row["line_start"], row["line_end"]) == (45, 46)
    )

    def assert_role(matches, role, expected_child):
        for branch in (matches.dense, matches.bm25):
            assert branch.status is RetrievalBranchStatus.OK
            assert expected_child in {hit.chunk_id for hit in branch.candidates}
            for hit in branch.candidates:
                assert (hit.document_id, hit.revision_id) == (
                    doc.document_id,
                    doc.revision_id,
                )
                assert provenance[hit.chunk_id]["section_role"] == role

    def assert_empty(matches):
        assert matches.dense.status is RetrievalBranchStatus.EMPTY
        assert matches.bm25.status is RetrievalBranchStatus.EMPTY
        assert _both(matches) == ((), ())

    native_rows = await env.rows(native)
    ordinary = next(iter(native_rows.values()))
    assert "strata" not in ordinary["structured_metadata"]
    native_set = PublishedRevisionSet(
        revisions=(
            PublishedRevision(
                document_id=native,
                revision_id=ordinary["revision_id"],
                file_name=ordinary["file_name"],
                source_type=ordinary["source_type"],
                domain_id=KEP_DOMAIN,
                classification_rank=0,
            ),
        )
    )
    assert_empty(
        await retrieve(env, 19, "Preemption Retry Matrix", published=native_set)
    )
    for ts in (10, 19, 30, 39):
        matches = await retrieve(
            env,
            ts,
            "PreemptedByScheduler",
            roles=("normative",),
            doc_ids=("KEP-9901",),
            statuses=("provisional",),
        )
        assert_role(matches, "normative", table_child)
    assert_role(
        await retrieve(env, 19, "backoffLimit", roles=("rejected_alternatives",)),
        "rejected_alternatives",
        alternative_child,
    )
    for ts in (9, 40):
        assert_empty(
            await retrieve(
                env, ts, "Preemption Retry Matrix", published=authorized.published
            )
        )
    for options in (
        {"doc_ids": ("KEP-3329",)},
        {"statuses": ("implemented",)},
    ):
        assert_empty(await retrieve(env, 19, "Preemption Retry Matrix", **options))

    async def unexpected_search(*_args, **_kwargs):
        pytest.fail("An empty scope reached the query embedding or search backend")

    with monkeypatch.context() as patch:
        patch.setattr(env.adapter.embedding, "embed_query", unexpected_search)
        patch.setattr(env.adapter.index, "search_dense", unexpected_search)
        patch.setattr(env.adapter.index, "search_bm25", unexpected_search)
        for ts in (9, 20, 29, 40):
            assert_empty(await retrieve(env, ts, "Preemption Retry Matrix"))
        for options in (
            {"roles": ()},
            {"doc_ids": ()},
            {"statuses": ()},
            {"published": PublishedRevisionSet()},
        ):
            assert_empty(await retrieve(env, 19, "Preemption Retry Matrix", **options))
