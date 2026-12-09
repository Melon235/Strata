"""P1.2 G3 on isolated PostgreSQL/Milvus and locally cached CUDA models."""

import asyncio
import os
import socket
import subprocess
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from time import time
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
import yaml
from atlasrag.providers.embedding.qwen import QwenEmbeddingProvider
from atlasrag.providers.index.milvus import MilvusIndexProvider
from atlasrag.providers.reranker.bge import BgeRerankerProvider
from atlasrag.repositories.postgres.pool import PostgresPool
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from pymilvus import MilvusClient
from test_ingest_integration import MANIFEST, ROOT, VENDOR, Environment, _dsn_for_schema
from test_probe_and_acl import child, header, settings
from test_router_and_verifier import judgement

from strata.adapters.atlasrag_adapter import AtlasRagAdapter
from strata.auth import StrataAuthenticator
from strata.ingestion.ingest_snapshot import ingestion_runtime, load_snapshot
from strata.models import (
    KEP_DOMAIN,
    OPEN_ENDED_TS,
    FrozenSnapshotManifest,
    ProbeDesignConstraintsRequest,
    QueryDesignContextRequest,
    SearchChildrenResult,
    StrataStatus,
    git_blob_sha,
)
from strata.pipeline.budget import QwenLocalTokenCounter
from strata.pipeline.probe import ProbeMap, ProbeMapping
from strata.pipeline.service import StrataService

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

_JOB_PATH = "pkg/controller/job/pod_failure_policy.go"
_PROBE = ProbeDesignConstraintsRequest(file_paths=(_JOB_PATH,))
_JOBSPEC = "Design Details > JobSpec API"
_EVALUATION = "Design Details > Evaluation"
_MATRIX = "Design Details > Preemption Retry Matrix"


@pytest.fixture(scope="module")
def endpoints():
    pg = os.getenv(
        "STRATA_TEST_POSTGRES_DSN",
        "postgresql://strata:strata_local_dev@127.0.0.1:15432/strata",
    )
    milvus = os.getenv("STRATA_TEST_MILVUS_URI", "http://127.0.0.1:29530")
    parameters = conninfo_to_dict(pg)
    addresses = (
        (parameters.get("host", "127.0.0.1"), int(parameters.get("port", "5432"))),
        (urlsplit(milvus).hostname, urlsplit(milvus).port or 19530),
    )
    unavailable = []
    for host, port in addresses:
        try:
            with socket.create_connection((host, port), timeout=3):
                pass
        except OSError as exc:
            unavailable.append(f"{host}:{port} ({type(exc).__name__})")
    if unavailable:
        pytest.skip("local integration sockets unavailable: " + ", ".join(unavailable))
    return pg, milvus


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def models(endpoints):
    import torch

    if not torch.cuda.is_available():
        pytest.skip("CUDA is unavailable for the G3 Qwen and BGE providers")
    embedding_device = os.getenv("STRATA_TEST_EMBEDDING_DEVICE", "cuda")
    reranker_device = os.getenv("STRATA_TEST_RERANKER_DEVICE", "cuda")
    embedding = QwenEmbeddingProvider(device=embedding_device)
    reranker = BgeRerankerProvider(device=reranker_device)
    await embedding.initialize(allow_download=False)
    await reranker.initialize(allow_download=False)
    return embedding, reranker, embedding_device


@asynccontextmanager
async def isolated_stack(endpoints, models, root):
    pg, milvus = endpoints
    embedding, reranker, device = models
    name = "strata_p12_" + uuid4().hex
    # libpq requires percent-encoding the space in -c search_path=... as %20.
    dsn = _dsn_for_schema(pg, name)
    async with await psycopg.AsyncConnection.connect(pg, autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        try:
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
                    object_root = root / "materialized"
                    runtime = ingestion_runtime(object_root, dsn, milvus, device=device)
                    index = MilvusIndexProvider(
                        client,
                        embedding_dimension=runtime.part_i.embedding_dimension,
                        collection_name=name,
                    )
                    adapter = AtlasRagAdapter(
                        postgres_dsn=dsn,
                        pool=pool,
                        index=index,
                        embedding=embedding,
                        reranker=reranker,
                        runtime=runtime,
                        materialized_root=object_root,
                    )
                    yield Environment(root, dsn, adapter, client, name)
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


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def corpus(endpoints, models, frozen, tmp_path_factory):
    async with isolated_stack(
        endpoints, models, tmp_path_factory.mktemp("retrieval-corpus")
    ) as env:
        await env.admit(frozen)
        await env.adapter.set_kep_acl("KEP-3329", ["alice", "bob"])
        await env.adapter.set_kep_acl("KEP-3939", ["alice"])
        await env.adapter.set_kep_acl("KEP-9901", ["alice"])
        yield env


@pytest_asyncio.fixture(loop_scope="module")
async def sandbox(endpoints, models, tmp_path):
    async with isolated_stack(endpoints, models, tmp_path) as env:
        yield env


def pipeline(env, *, config=None, **options):
    cfg = config or settings(STRATA_POSTGRES_DSN=env.dsn)
    return StrataService(cfg, env.adapter, **options)


def bearer(principal="alice", **claims):
    return header(principal, now=int(time()), **claims)


def query(question, *symbols, mode="auto"):
    return QueryDesignContextRequest(
        decision_question=question, symbols=symbols, file_paths=(_JOB_PATH,), mode=mode
    )


def assert_empty_error(receipt):
    assert receipt.response.status == StrataStatus.AUTH_OR_SERVICE_ERROR
    assert receipt.stamp is None and receipt.dependencies == ()
    assert not getattr(receipt.response, "constraints", ())
    assert not getattr(receipt.response, "evidences", ())
    assert getattr(receipt.response, "conflict_summary", None) is None
    assert getattr(receipt.response, "missing_decision", None) is None


def source_section(frozen, kep_id, section_path):
    _, documents = frozen
    doc = next(item for item in documents if item.entry.kep_id == kep_id)
    return doc, next(
        section for section in doc.sections if section.section_path == section_path
    )


def source_slice(doc, first, last):
    return b"\n".join(doc.readme_bytes.split(b"\n")[first - 1 : last]).decode()


def constrain_first_pass(env, monkeypatch, *, doc_id, section_path):
    """Pin the initial child for controlled comparisons; expansions still use real ranking."""
    search = env.adapter.search_children

    async def constrained(ctx, **kwargs):
        if kwargs.get("logical_doc_ids") is not None:
            return await search(ctx, **kwargs)
        visible = await env.adapter.authorized_at(
            ctx.scope,
            issued_at=ctx.principal.issued_at_epoch_seconds,
            target_commit_ts=ctx.target.commit_ts,
        )
        obs = visible.by_doc_id.get(doc_id)
        if obs is None:
            return SearchChildrenResult(children=())
        rows = await env.sql(
            """
            SELECT chunk_id, parent_id, section_role FROM strata_chunk_provenance
            WHERE physical_document_id=%s AND physical_revision_id=%s AND section_path=%s
              AND chunk_type='child' AND section_role=ANY(%s)
            ORDER BY line_start, chunk_id LIMIT 1
            """,
            (
                obs.physical_document_id,
                obs.physical_revision_id,
                section_path,
                list(kwargs["roles"]),
            ),
        )
        if not rows:
            return SearchChildrenResult(children=())
        (row,) = rows
        chosen = child(
            obs, chunk_id=row["chunk_id"], parent_id=row["parent_id"], score=0.99
        )
        return SearchChildrenResult(
            children=(chosen.model_copy(update={"section_role": row["section_role"]}),)
        )

    monkeypatch.setattr(env.adapter, "search_children", constrained)


async def test_t1_probes_authorized_current_metadata_without_model_or_milvus(
    corpus, monkeypatch
):
    async def unexpected(*_args, **_kwargs):
        pytest.fail("The metadata-only probe called a retrieval provider")

    for owner, name in (
        (corpus.adapter.embedding, "embed_query"),
        (corpus.adapter.index, "search_dense"),
        (corpus.adapter.index, "search_bm25"),
        (corpus.adapter._reranker, "score"),
    ):
        monkeypatch.setattr(owner, name, unexpected)
    with_draft = ProbeMap(
        mappings=(
            ProbeMapping(
                path_prefixes=("pkg/controller/job/",),
                kep_ids=("KEP-3329", "KEP-3939", "KEP-9901"),
                rationale="T1 fixture",
            ),
        )
    )
    svc = pipeline(corpus, probe_map=with_draft)
    alice = await svc.probe_design_constraints_with_receipt(bearer(), _PROBE)
    bob = await svc.probe_design_constraints_with_receipt(bearer("bob"), _PROBE)
    assert alice.response.status == bob.response.status == "OK"
    assert [item.kep_id for item in alice.response.constraints] == [
        "KEP-3329",
        "KEP-3939",
    ]
    assert {dep.doc_id for dep in alice.dependencies} == {
        "KEP-3329",
        "KEP-3939",
        "KEP-9901",
    }
    assert [item.kep_id for item in bob.response.constraints] == ["KEP-3329"]
    assert "3939" not in bob.model_dump_json()


async def test_t2_exit_code_zero_complete_jobspec_provenance(corpus, frozen):
    req = query(
        "Does JobSpec podFailurePolicy onExitCodes NotIn include containers completed with success (exit code 0) in the requirement check?",
        "PodFailurePolicyOnExitCodesRequirement",
        "NotIn",
        "onExitCodes",
    )
    result = await pipeline(corpus).query_design_context(bearer("bob"), req)
    assert result.status is StrataStatus.OK, result.status
    (parent,) = [
        item
        for item in result.evidences
        if item.doc_id == "KEP-3329" and item.section_path == _JOBSPEC
    ]
    doc, section = source_section(frozen, "3329", _JOBSPEC)
    assert (parent.line_start, parent.line_end) == (1354, 1535)
    assert (
        parent.blob_sha == doc.entry.blob_sha
        and parent.doc_commit_sha == doc.entry.doc_commit_sha
    )
    assert parent.is_current_at_target
    assert parent.content == section.content == source_slice(doc, 1354, 1535)
    assert source_slice(doc, 1388, 1393) in parent.content


_INTERACTION = query(
    "How does podFailurePolicy affect defaulting and validation of podReplacementPolicy: Failed versus TerminatingOrFailed while pods are terminating?",
    "podFailurePolicy",
    "podReplacementPolicy",
    "TerminatingOrFailed",
)


async def test_t3_default_ranking_proves_authorized_one_hop_and_no_bob_leak(
    corpus, monkeypatch, record_property
):
    followed = []
    fetch_related = corpus.adapter.fetch_related

    async def track(ctx, **kwargs):
        related = await fetch_related(ctx, **kwargs)
        if ctx.principal.principal_id == "alice" and kwargs["relation"] == "see_also":
            followed.extend(
                (kwargs["source_obs_ref"].doc_id, p) for p in related.parents
            )
        return related

    monkeypatch.setattr(corpus.adapter, "fetch_related", track)
    svc = pipeline(corpus)
    alice = await svc.query_design_context_with_receipt(bearer(), _INTERACTION)
    assert alice.response.status is StrataStatus.OK
    reached = tuple(
        parent
        for source, parent in followed
        if source == "KEP-3329" and parent.item.doc_id == "KEP-3939"
    )
    record_property(
        "kep_3939_one_hop_bge_scores",
        str({parent.ref.parent_id: parent.score for parent in reached}),
    )
    assert any(
        item.model_dump(exclude={"recall_reason"})
        == parent.item.model_dump(exclude={"recall_reason"})
        for item in alice.response.evidences
        for parent in reached
    ), [
        (parent.ref.parent_id, parent.item.section_path, parent.score)
        for parent in reached
    ]
    bob = await svc.query_design_context_with_receipt(bearer("bob"), _INTERACTION)
    assert bob.response.status in {StrataStatus.OK, StrataStatus.INSUFFICIENT_EVIDENCE}
    assert "3939" not in bob.model_dump_json()


async def test_t3_controlled_evaluation_with_and_without_one_hop(corpus, monkeypatch):
    constrain_first_pass(
        corpus, monkeypatch, doc_id="KEP-3329", section_path=_EVALUATION
    )

    class Router:
        def __init__(self, expand):
            self.expand = expand

        async def route(self, *, decision_question, **_):
            return {
                "intent": "active",
                "rewritten_queries": [decision_question],
                "expand_1hop": self.expand,
            }, 0

    config = settings(STRATA_POSTGRES_DSN=corpus.dsn, STRATA_ENABLE_LLM_ROUTER="true")
    for expand in (False, True):
        svc = pipeline(corpus, config=config, llm_router=Router(expand))
        alice = await svc.query_design_context_with_receipt(bearer(), _INTERACTION)
        assert alice.response.status is StrataStatus.OK
        (original,) = [
            item
            for item in alice.response.evidences
            if item.section_path == _EVALUATION and item.doc_id == "KEP-3329"
        ]
        assert "../3939-allow-replacement-when-fully-terminated/" in original.content
        related = [
            item for item in alice.response.evidences if item.doc_id == "KEP-3939"
        ]
        assert bool(related) is expand and all(
            item.recall_reason == "see_also_1hop" for item in related
        )
        assert {dep.doc_id for dep in alice.dependencies} >= {"KEP-3329", "KEP-3939"}
        bob = await svc.query_design_context_with_receipt(bearer("bob"), _INTERACTION)
        assert bob.response.status is StrataStatus.INSUFFICIENT_EVIDENCE
        assert "3939" not in bob.model_dump_json() and {
            dep.doc_id for dep in bob.dependencies
        } == {"KEP-3329"}


async def test_t4_provisional_matrix_requires_explicit_history(corpus, frozen):
    svc = pipeline(corpus)
    req = query(
        "In the Preemption Retry Matrix for preemptionRetryBudget, which termination reasons count toward backoff and what are their replacement triggers?",
        "preemptionRetryBudget",
        "PreemptedByScheduler",
        "OOMKilled",
    )
    for mode in ("auto", "active"):
        result = await svc.query_design_context(
            bearer(), req.model_copy(update={"mode": mode})
        )
        assert (
            result.status is StrataStatus.EXPIRED_OR_DRAFT_ONLY and not result.evidences
        )
    historical = await svc.query_design_context(
        bearer(), req.model_copy(update={"mode": "history"})
    )
    assert historical.status is StrataStatus.OK
    (matrix,) = [item for item in historical.evidences if item.section_path == _MATRIX]
    doc, section = source_section(frozen, "9901", _MATRIX)
    assert matrix.doc_id == "KEP-9901" and (matrix.line_start, matrix.line_end) == (
        15,
        25,
    )
    assert matrix.content == section.content == source_slice(doc, 15, 25)
    assert "| --- | --- | --- |" in matrix.content and "Note:" in matrix.content
    assert (matrix.kep_status, matrix.stage, matrix.latest_milestone) == (
        "provisional",
        "alpha",
        "v1.37",
    )
    assert not matrix.is_current_at_target
    for mode in ("active", "history"):
        bob = await svc.query_design_context(
            bearer("bob"), req.model_copy(update={"mode": mode})
        )
        assert bob.status is StrataStatus.INSUFFICIENT_EVIDENCE and not bob.evidences


async def test_t5_jobspec_exact_qwen_budget_and_real_unrelated_query(
    corpus, frozen, monkeypatch
):
    _, section = source_section(frozen, "3329", _JOBSPEC)
    counter = QwenLocalTokenCounter()
    assert counter.count_tokens(section.content) == 1762

    scores = []
    score = corpus.adapter._reranker.score

    async def track_scores(question, passages):
        values = await score(question, passages)
        scores.extend(values)
        return values

    with monkeypatch.context() as patch:
        patch.setattr(corpus.adapter._reranker, "score", track_scores)
        unrelated = await pipeline(corpus).query_design_context(
            bearer(),
            query(
                "In a spreadsheet app, how do I animate the calendar widget using CSS grid easing functions?"
            ),
        )
    assert scores and max(scores) < 0.35
    assert unrelated.status is StrataStatus.INSUFFICIENT_EVIDENCE
    constrain_first_pass(corpus, monkeypatch, doc_id="KEP-3329", section_path=_JOBSPEC)
    for limit in (1762, 1761):
        config = settings(
            STRATA_POSTGRES_DSN=corpus.dsn, STRATA_TOKEN_BUDGET=str(limit)
        )
        result = await pipeline(
            corpus, config=config, token_counter=counter
        ).query_design_context(
            bearer("bob"),
            query("Does the NotIn rule exclude exit code 0?", "NotIn"),
        )
        if limit == 1762:
            assert result.status is StrataStatus.OK
            assert (
                len(result.evidences) == 1
                and result.evidences[0].content == section.content
            )
        else:
            assert (
                result.status is StrataStatus.INSUFFICIENT_EVIDENCE
                and result.evidences == ()
            )


async def test_include_alternatives_filters_pg_and_milvus_candidates(corpus):
    req = query(
        "Why is reusing backoffLimit directly rejected as the alternative?",
        "backoffLimit",
        mode="history",
    )
    for flag in ("true", "false"):
        config = settings(
            STRATA_POSTGRES_DSN=corpus.dsn, STRATA_INCLUDE_ALTERNATIVES=flag
        )
        result = await pipeline(corpus, config=config).query_design_context(
            bearer(), req
        )
        assert result.status in {StrataStatus.OK, StrataStatus.INSUFFICIENT_EVIDENCE}
        assert any(
            item.section_role == "rejected_alternatives" for item in result.evidences
        ) is (flag == "true")


async def seed_synthetic(env, edges):
    manifest = FrozenSnapshotManifest.model_validate_json(MANIFEST.read_bytes())
    raw_root = env.root / "synthetic"
    entries = []
    for number, successors in edges.items():
        parent = raw_root / "keps" / "sig-apps" / f"{number}-synthetic-policy"
        parent.mkdir(parents=True)
        text = b"## Summary\n\nThe handoffMarker design requires an ordered handoff for Job pods after termination.\n"
        metadata = yaml.safe_dump(
            {
                "kep-number": number,
                "title": f"Synthetic policy {number}",
                "status": "implemented",
                "stage": "stable",
                "latest-milestone": "v1.31",
                "superseded-by": successors,
            }
        ).encode()
        (parent / "README.md").write_bytes(text)
        (parent / "kep.yaml").write_bytes(metadata)
        entries.append(
            manifest.documents[0].model_dump()
            | {
                "doc_id": f"KEP-{number}",
                "kep_id": str(number),
                "file_path": (parent / "README.md").relative_to(raw_root).as_posix(),
                "kep_yaml_path": (parent / "kep.yaml").relative_to(raw_root).as_posix(),
                "blob_sha": git_blob_sha(text),
                "kep_yaml_blob_sha": git_blob_sha(metadata),
                "valid_from_ts": 1,
                "valid_to_ts": OPEN_ENDED_TS,
                "synthetic": True,
            }
        )
    snapshot = FrozenSnapshotManifest.model_validate(
        manifest.model_dump()
        | {
            "snapshot_id": "g3-synthetic",
            "raw_root": raw_root.relative_to(env.root).as_posix(),
            "documents": entries,
        }
    )
    path = env.root / "synthetic.json"
    path.write_text(snapshot.model_dump_json(), encoding="utf-8")
    await env.admit(load_snapshot(path, workspace=env.root))


async def test_t3_supersession_terminal_cycle_and_hidden_intermediate(
    sandbox, monkeypatch
):
    await seed_synthetic(
        sandbox, {9910: [9911], 9911: [9912], 9912: [], 9913: [9914], 9914: [9913]}
    )
    for kep, principals in {
        9910: ["alice", "bob"],
        9911: ["alice"],
        9912: ["alice", "bob"],
        9913: ["alice"],
        9914: ["alice"],
    }.items():
        await sandbox.adapter.set_kep_acl(f"KEP-{kep}", principals)
    svc = pipeline(sandbox)
    req = query(
        "What does handoffMarker require for the ordered handoff after Job pod termination?",
        "handoffMarker",
        mode="active",
    )
    with monkeypatch.context() as patch:
        constrain_first_pass(sandbox, patch, doc_id="KEP-9910", section_path="Summary")
        completed = await svc.query_design_context_with_receipt(bearer(), req)
        assert completed.response.status is StrataStatus.OK
        assert [
            (p.doc_id, p.recall_reason, p.is_current_at_target)
            for p in completed.response.evidences
        ] == [
            ("KEP-9912", "superseded_by", True),
        ]
        assert {dep.doc_id for dep in completed.dependencies} == {
            "KEP-9910",
            "KEP-9911",
            "KEP-9912",
        }
        stopped = await svc.query_design_context_with_receipt(bearer("bob"), req)
        assert stopped.response.status is StrataStatus.EXPIRED_OR_DRAFT_ONLY
        assert {dep.doc_id for dep in stopped.dependencies} == {"KEP-9910"}
        history = await svc.query_design_context_with_receipt(
            bearer("bob"), req.model_copy(update={"mode": "history"})
        )
        assert history.response.status is StrataStatus.OK
        (old,) = history.response.evidences
        assert (
            old.doc_id == "KEP-9910"
            and old.kep_status == "implemented"
            and not old.is_current_at_target
        )
        assert (
            "9911" not in history.model_dump_json()
            and "9912" not in history.model_dump_json()
        )
    constrain_first_pass(
        sandbox, monkeypatch, doc_id="KEP-9913", section_path="Summary"
    )
    cycle = await svc.query_design_context_with_receipt(bearer(), req)
    assert cycle.response.status is StrataStatus.EXPIRED_OR_DRAFT_ONLY
    assert not cycle.response.evidences and {
        ref.doc_id for ref in cycle.dependencies
    } == {"KEP-9913", "KEP-9914"}


@pytest_asyncio.fixture(loop_scope="module")
async def security_corpus(sandbox):
    await seed_synthetic(sandbox, {3329: [], 3939: []})
    await sandbox.adapter.set_kep_acl("KEP-3329", ["alice"])
    await sandbox.adapter.set_kep_acl("KEP-3939", ["alice"])
    return sandbox


async def wait_for_blocked_session(env, blocker_pid, waiting):
    async with asyncio.timeout(8):
        while not waiting.done():
            (row,) = await env.sql(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_stat_activity WHERE datname=current_database()
                      AND wait_event_type='Lock' AND %s=ANY(pg_blocking_pids(pid))
                ) AS blocked
                """,
                (blocker_pid,),
            )
            if row["blocked"]:
                return
            await asyncio.sleep(0.025)
    pytest.fail(
        "The operation completed before PostgreSQL reported the expected lock wait"
    )


def record_gate_pid(env, monkeypatch):
    pids = []
    gate = env.adapter._read_gate

    @asynccontextmanager
    async def traced(ctx, **kwargs):
        async with gate(ctx, **kwargs) as (conn, auth):
            pids.append(conn.info.backend_pid)
            yield conn, auth

    monkeypatch.setattr(env.adapter, "_read_gate", traced)
    return pids


async def test_publication_revoke_first_and_token_watermark_requires_renewal(
    security_corpus, monkeypatch
):
    env = security_corpus
    svc = pipeline(env)
    before_final, release = asyncio.Event(), asyncio.Event()
    final_gate = env.adapter.revalidate_before_publication

    async def paused(ctx, **kwargs):
        before_final.set()
        await release.wait()
        await final_gate(ctx, **kwargs)

    issued = int(time()) - 1
    old = header(now=issued)
    with monkeypatch.context() as patch:
        patch.setattr(env.adapter, "revalidate_before_publication", paused)
        async with asyncio.TaskGroup() as tasks:
            reader = tasks.create_task(
                svc.probe_design_constraints_with_receipt(old, _PROBE)
            )
            await asyncio.wait_for(before_final.wait(), timeout=8)
            await env.adapter.set_kep_acl("KEP-3939", [])
            release.set()
    assert_empty_error(reader.result())
    (row,) = await env.sql(
        "SELECT min_token_iat FROM domain_security_state WHERE domain_id=%s",
        (KEP_DOMAIN,),
    )
    watermark = row["min_token_iat"]
    assert watermark >= issued
    assert_empty_error(await svc.probe_design_constraints_with_receipt(old, _PROBE))
    async with asyncio.timeout(8):
        while int(time()) <= watermark:
            await asyncio.sleep(0.025)
    equal = await svc.probe_design_constraints_with_receipt(
        header(now=watermark), _PROBE
    )
    assert_empty_error(equal)
    renewed = await svc.probe_design_constraints_with_receipt(bearer(), _PROBE)
    assert renewed.response.status == "OK"
    assert [item.kep_id for item in renewed.response.constraints] == ["KEP-3329"]
    assert "3939" not in renewed.model_dump_json()


async def test_publication_holds_share_lock_until_transport_exits(
    security_corpus, monkeypatch
):
    env = security_corpus
    pids = record_gate_pid(env, monkeypatch)
    svc = pipeline(env)
    async with asyncio.TaskGroup() as tasks:
        async with AsyncExitStack() as publication:
            receipt = await svc.probe_design_constraints_with_receipt(
                bearer(), _PROBE, publication=publication
            )
            assert receipt.response.status == "OK"
            writer = tasks.create_task(env.adapter.set_kep_acl("KEP-3939", []))
            await wait_for_blocked_session(env, pids[-1], writer)
            assert [item.kep_id for item in receipt.response.constraints] == [
                "KEP-3329",
                "KEP-3939",
            ]
            assert not writer.done()
        await asyncio.wait_for(writer, timeout=8)
    (row,) = await env.sql(
        "SELECT acl_principals FROM strata_kep_acl WHERE doc_id='KEP-3939'"
    )
    assert row["acl_principals"] == []


async def test_publication_checks_expiry_after_waiting_for_corpus_lock(
    security_corpus, monkeypatch
):
    env = security_corpus
    issued = int(time())
    expires = issued + 5
    now = SimpleNamespace(value=issued)
    cfg = settings(STRATA_POSTGRES_DSN=env.dsn)
    svc = pipeline(
        env, config=cfg, authenticator=StrataAuthenticator(cfg, clock=lambda: now.value)
    )
    monkeypatch.setattr(env.adapter, "_clock", lambda: now.value)
    before_final, release = asyncio.Event(), asyncio.Event()
    final_gate = env.adapter.revalidate_before_publication

    async def paused(ctx, **kwargs):
        before_final.set()
        await release.wait()
        await final_gate(ctx, **kwargs)

    monkeypatch.setattr(env.adapter, "revalidate_before_publication", paused)
    async with asyncio.TaskGroup() as tasks:
        reader = tasks.create_task(
            svc.probe_design_constraints_with_receipt(
                header(now=issued, exp=expires), _PROBE
            )
        )
        await asyncio.wait_for(before_final.wait(), timeout=8)
        async with await psycopg.AsyncConnection.connect(env.dsn) as writer:
            await writer.execute(
                "SELECT generation FROM strata_corpus_state WHERE id=1 FOR UPDATE"
            )
            release.set()
            await wait_for_blocked_session(env, writer.info.backend_pid, reader)
            now.value = expires
    assert_empty_error(reader.result())


_VERIFIER_QUERY = query(
    "Which policy governs handoffMarker for Job pods?", "handoffMarker", mode="active"
)


async def test_verifier_revoke_first_dispatches_no_parent_text(
    security_corpus, monkeypatch
):
    env = security_corpus
    constrain_first_pass(env, monkeypatch, doc_id="KEP-3939", section_path="Summary")
    config = settings(STRATA_POSTGRES_DSN=env.dsn, STRATA_ENABLE_LLM_VERIFIER="true")
    received = []

    async def verify(**kwargs):
        received.append(kwargs["parents"])
        return judgement(kwargs["parents"][0].parent_id), 0

    svc = pipeline(env, config=config, llm_verifier=SimpleNamespace(verify=verify))
    before_dispatch, release = asyncio.Event(), asyncio.Event()
    hold = env.adapter.hold_verifier_gate

    @asynccontextmanager
    async def paused(ctx, **kwargs):
        before_dispatch.set()
        await release.wait()
        async with hold(ctx, **kwargs):
            yield

    monkeypatch.setattr(env.adapter, "hold_verifier_gate", paused)
    async with asyncio.TaskGroup() as tasks:
        reader = tasks.create_task(
            svc.query_design_context_with_receipt(bearer(), _VERIFIER_QUERY)
        )
        await asyncio.wait_for(before_dispatch.wait(), timeout=8)
        await env.adapter.set_kep_acl("KEP-3939", [])
        release.set()
    assert not received
    assert_empty_error(reader.result())


@pytest.mark.parametrize(
    "cancel_dispatch", [False, True], ids=["wait_for_result", "cancel_while_waiting"]
)
async def test_verifier_holds_share_lock_until_result_or_cancellation(
    security_corpus, monkeypatch, cancel_dispatch
):
    env = security_corpus
    constrain_first_pass(env, monkeypatch, doc_id="KEP-3939", section_path="Summary")
    pids = record_gate_pid(env, monkeypatch)
    config = settings(
        STRATA_POSTGRES_DSN=env.dsn,
        STRATA_ENABLE_LLM_VERIFIER="true",
        STRATA_LLM_TIMEOUT_SEC="15",
    )
    called, release, revoked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    received = []
    final_gate = env.adapter.revalidate_before_publication

    async def publish_after_revocation(ctx, **kwargs):
        await revoked.wait()
        await final_gate(ctx, **kwargs)

    async def verify(*, parents, **_):
        received.extend(parents)
        called.set()
        await release.wait()
        return judgement(parents[0].parent_id), 0

    async def revoke():
        await env.adapter.set_kep_acl("KEP-3939", [])
        revoked.set()

    monkeypatch.setattr(
        env.adapter, "revalidate_before_publication", publish_after_revocation
    )
    svc = pipeline(env, config=config, llm_verifier=SimpleNamespace(verify=verify))
    async with asyncio.TaskGroup() as tasks:
        reader = tasks.create_task(
            svc.query_design_context_with_receipt(bearer(), _VERIFIER_QUERY)
        )
        await asyncio.wait_for(called.wait(), timeout=8)
        writer = tasks.create_task(revoke())
        await wait_for_blocked_session(env, pids[-1], writer)
        assert not revoked.is_set()
        assert len(received) == 1 and received[0].doc_id == "KEP-3939"
        assert "handoffMarker" in received[0].content
        if cancel_dispatch:
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reader
        else:
            release.set()
        await asyncio.wait_for(writer, timeout=8)
    assert revoked.is_set()
    if not cancel_dispatch:
        assert_empty_error(reader.result())
