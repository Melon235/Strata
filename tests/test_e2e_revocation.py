"""P1.3 acceptance over real Streamable HTTP, isolated PostgreSQL/Milvus/Redis and CUDA."""

import asyncio
import json
import os
import socket
from contextlib import asynccontextmanager
from time import time
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
import uvicorn
from atlasrag.providers.cache.keys import QUERY_WRITE_FENCE_KEY
from atlasrag.runtime.cache_freshness import CacheFreshnessBarrier, CacheFreshnessState
from redis.asyncio import Redis
from test_cache_and_mcp import ACCEPT, call_payload
from test_ingest_integration import variation
from test_probe_and_acl import header, settings
from test_retrieval_integration import (
    _EVALUATION,
    _INTERACTION,
    _JOBSPEC,
    _MATRIX,
    _PROBE,
    bearer,
    constrain_first_pass,
    endpoints,
    frozen,
    isolated_stack,
    models,
    query,
    record_gate_pid,
    source_section,
    source_slice,
    wait_for_blocked_session,
)

from strata.cache import (
    RedisStrataEvidenceCache,
    StrataCacheFreshnessOwner,
    freshness_redis_provider,
)
from strata.mcp_server import create_mcp_app
from strata.models import KEP_DOMAIN
from strata.pipeline.budget import QwenLocalTokenCounter
from strata.pipeline.service import StrataService

__all__ = ["endpoints", "frozen", "models"]
pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]
_T2 = query(
    "Does JobSpec podFailurePolicy onExitCodes NotIn include containers completed with success (exit code 0) in the requirement check?",
    "PodFailurePolicyOnExitCodesRequirement",
    "NotIn",
    "onExitCodes",
)
_T4 = query(
    "In the Preemption Retry Matrix for preemptionRetryBudget, which termination reasons count toward backoff and what are their replacement triggers?",
    "preemptionRetryBudget",
    "PreemptedByScheduler",
    "OOMKilled",
)
_T5 = query("Does the NotIn rule exclude exit code 0?", "NotIn")
_UNRELATED = query(
    "In a spreadsheet app, how do I animate the calendar widget using CSS grid easing functions?"
)


@pytest.fixture(scope="module")
def redis_url():
    url = os.getenv("STRATA_TEST_REDIS_URL", "redis://127.0.0.1:16379/15")
    address = urlsplit(url)
    db = int(parse_qs(address.query).get("db", [address.path.lstrip("/") or "0"])[0])
    if not db:
        pytest.fail("STRATA_TEST_REDIS_URL must select a dedicated nonzero Redis DB")
    try:
        with socket.create_connection(
            (address.hostname, address.port or 6379), timeout=3
        ):
            pass
    except OSError as exc:
        pytest.skip(
            f"local Redis integration socket unavailable ({type(exc).__name__})"
        )
    return url


@pytest_asyncio.fixture(loop_scope="module")
async def redis_cache(redis_url):
    async with Redis.from_url(
        redis_url, socket_connect_timeout=3, socket_timeout=3
    ) as redis:
        assert await redis.ping()
        assert await redis.dbsize() == 0, (
            "Select an empty, dedicated STRATA_TEST_REDIS_URL"
        )
        try:
            yield redis
        finally:
            keys = [key async for key in redis.scan_iter(match="strata:mcp:evidence:*")]
            await redis.delete(QUERY_WRITE_FENCE_KEY, *keys)


@asynccontextmanager
async def admitted_stack(endpoints, models, frozen, root):
    async with isolated_stack(endpoints, models, root) as env:
        await env.admit(frozen)
        await env.adapter.set_kep_acl("KEP-3329", ["alice", "bob"])
        await env.adapter.set_kep_acl("KEP-3939", ["alice"])
        await env.adapter.set_kep_acl("KEP-9901", ["alice"])
        yield env


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def stable_corpus(endpoints, models, frozen, redis_url, tmp_path_factory):
    async with admitted_stack(
        endpoints, models, frozen, tmp_path_factory.mktemp("p13-static")
    ) as env:
        yield env


@pytest_asyncio.fixture(loop_scope="module")
async def mutable_corpus(endpoints, models, frozen, redis_cache, tmp_path):
    async with admitted_stack(endpoints, models, frozen, tmp_path) as env:
        yield env


async def watermark(env):
    (row,) = await env.sql(
        "SELECT domain_epoch, min_token_iat FROM domain_security_state WHERE domain_id=%s",
        (KEP_DOMAIN,),
    )
    return row


async def await_new_iat(env):
    after = (await watermark(env))["min_token_iat"]
    async with asyncio.timeout(8):
        while int(time()) <= after:
            await asyncio.sleep(0.025)
    return int(time())


async def cached_service(env, redis, monkeypatch, **options):
    config = settings(
        STRATA_POSTGRES_DSN=env.dsn,
        STRATA_CACHE_RECOVERY_INTERVAL_SEC=".05",
        STRATA_MCP_SEND_TIMEOUT_SEC="30",
        **options,
    )
    timeout = config.cache_redis_timeout_sec
    store = RedisStrataEvidenceCache(redis, timeout_sec=timeout)
    barrier = CacheFreshnessBarrier(
        redis=freshness_redis_provider(redis, timeout_sec=timeout),
        uow_factory=env.adapter._uow,
        retry_interval_seconds=config.cache_recovery_interval_sec,
    )
    owner = StrataCacheFreshnessOwner(
        store,
        barrier,
        recovery_interval_sec=config.cache_recovery_interval_sec,
        redis_timeout_sec=timeout,
    )
    assert await owner.initialize() is CacheFreshnessState.TRUSTED
    service = StrataService(
        config, env.adapter, cache_store=store, freshness_owner=owner
    )
    results = []
    for method in (
        "query_design_context_for_delivery",
        "probe_design_constraints_for_delivery",
    ):
        original = getattr(service, method)

        async def track(*args, call=original, **kwargs):
            receipt, grant = await call(*args, **kwargs)
            results.append((receipt, grant))
            return receipt, grant

        monkeypatch.setattr(service, method, track)
    return service, results, barrier


@asynccontextmanager
async def real_http(service, *, wrap=None):
    @asynccontextmanager
    async def runtime(_):
        yield service

    app = create_mcp_app(service.config, runtime_factory=runtime)
    if wrap is not None:
        app = wrap(app)
    with socket.socket() as listener:
        try:
            listener.bind(("127.0.0.1", 0))
        except PermissionError:
            pytest.skip("loopback HTTP listener prohibited in this sandbox")
        host, port = listener.getsockname()
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=host,
                port=port,
                lifespan="on",
                http="h11",
                ws="none",
                log_config=None,
                access_log=False,
                proxy_headers=False,
                timeout_graceful_shutdown=2,
            )
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(12):
                while not server.started:
                    if task.done():
                        await task
                        pytest.fail("uvicorn stopped before starting")
                    await asyncio.sleep(0.01)
            async with httpx.AsyncClient(
                base_url=f"http://{host}:{port}", timeout=45, trust_env=False
            ) as client:
                yield client
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=8)


async def call(client, tool, request, authorization):
    response = await client.post(
        "/mcp",
        headers={**ACCEPT, "authorization": authorization},
        json=call_payload(tool, request.model_dump(mode="json")),
    )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    result = response.json()["result"]
    assert not result.get("isError", False), result
    value = result["structuredContent"]
    assert json.loads(result["content"][0]["text"]) == value
    assert all(
        field not in value
        for field in ("cache_status", "dependencies", "stamp", "write_fence")
    )
    return value, response.text


async def probe(client, authorization):
    return await call(client, "probe_design_constraints", _PROBE, authorization)


async def ask(client, request, authorization):
    return await call(client, "query_design_context", request, authorization)


def ids(response, field="evidences"):
    key = "kep_id" if field == "constraints" else "doc_id"
    return {item[key] for item in response[field]}


def assert_no_3939(response, wire):
    assert "3939" not in json.dumps(response)
    assert "3939" not in wire


def assert_auth_error(response, wire):
    assert response["status"] == "AUTH_OR_SERVICE_ERROR"
    if "constraints" in response:
        assert response["constraints"] == []
    else:
        assert response["evidences"] == []
        assert response["conflict_summary"] is response["missing_decision"] is None
        assert not any(response["metrics"].values())
    assert_no_3939(response, wire)


async def test_t6_real_http_miss_hit_revoke_and_renew(
    mutable_corpus, redis_cache, monkeypatch
):
    env = mutable_corpus
    service, recorded, _ = await cached_service(env, redis_cache, monkeypatch)
    instrumented = []
    for provider, method in (
        (env.adapter.embedding, "embed_query"),
        (env.adapter.index, "search_dense"),
        (env.adapter.index, "search_bm25"),
        (env.adapter._reranker, "score"),
    ):
        spy = AsyncMock(wraps=getattr(provider, method))
        monkeypatch.setattr(provider, method, spy)
        instrumented.append(spy)
    issued = await await_new_iat(env)
    alice, bob = header(now=issued), header("bob", now=issued)
    async with real_http(service) as client:
        # The admitted source is pinned for this acceptance case. Its 3939
        # expansion still uses real embedding, Milvus and CUDA reranking.
        with monkeypatch.context() as patch:
            constrain_first_pass(
                env, patch, doc_id="KEP-3329", section_path=_EVALUATION
            )
            fresh, _ = await ask(client, _INTERACTION, alice)
            assert fresh["status"] == "OK" and ids(fresh) == {"KEP-3329", "KEP-3939"}
            assert recorded[-1][0].cache_status == "MISS"
            counts = [spy.await_count for spy in instrumented]
            assert all(counts)
            hit, _ = await ask(client, _INTERACTION, alice)
            assert recorded[-1][0].cache_status == "HIT"
            assert (
                hit["evidences"] == fresh["evidences"]
                and hit["metrics"]["verifier_tokens"] == 0
            )
            assert [spy.await_count for spy in instrumented] == counts

        before = await watermark(env)
        await env.adapter.set_kep_acl("KEP-3939", [])
        after = await watermark(env)
        assert after["domain_epoch"] > before["domain_epoch"]
        assert (
            after["min_token_iat"] > before["min_token_iat"]
            and after["min_token_iat"] >= issued
        )
        for old in (alice, bob):
            assert_auth_error(*(await ask(client, _INTERACTION, old)))
        equal = header(now=after["min_token_iat"])
        assert_auth_error(*(await ask(client, _INTERACTION, equal)))
        renewed = await await_new_iat(env)
        for principal in ("alice", "bob"):
            auth = header(principal, now=renewed)
            response, wire = await ask(client, _INTERACTION, auth)
            assert response["status"] in {"OK", "INSUFFICIENT_EVIDENCE"}
            assert_no_3939(response, wire)
            assert recorded[-1][0].cache_status != "HIT"
            remaining, wire = await ask(client, _T2, auth)
            assert remaining["status"] == "OK" and ids(remaining) == {"KEP-3329"}
            assert_no_3939(remaining, wire)


async def test_t6_tamper_recomputes_and_live_fence_rotation_invalidates_hit(
    stable_corpus, redis_cache, monkeypatch
):
    service, recorded, barrier = await cached_service(
        stable_corpus, redis_cache, monkeypatch
    )
    async with real_http(service) as client:
        original, _ = await ask(client, _T2, bearer("bob"))
        assert original["status"] == "OK" and recorded[-1][0].cache_status == "MISS"
        (key,) = [
            key
            async for key in redis_cache.scan_iter(match="strata:mcp:evidence:query:*")
        ]
        generation, signature, raw = (await redis_cache.get(key)).split(b".", 2)
        forged = json.loads(raw)
        forged["execution"]["response"]["evidences"][0]["content"] = "Tampered evidence"
        await redis_cache.set(
            key, b".".join((generation, signature, json.dumps(forged).encode())), ex=30
        )
        repaired, wire = await ask(client, _T2, bearer("bob"))
        assert (
            repaired["evidences"] == original["evidences"]
            and "Tampered evidence" not in wire
        )
        assert recorded[-1][0].cache_status == "MISS"
        old_fence = await service.cache_store.get_write_fence()
        assert await barrier.enforce() is CacheFreshnessState.TRUSTED
        assert await service.cache_store.get_write_fence() != old_fence
        after, _ = await ask(client, _T2, bearer("bob"))
        assert after["evidences"] == original["evidences"]
        assert (
            recorded[-1][0].cache_status == "BYPASSED"
            and recorded[-1][1].expected_fence is None
        )


async def test_t6_revocation_committed_before_http_publication_discards_cached_body(
    mutable_corpus, redis_cache, monkeypatch
):
    env = mutable_corpus
    service, recorded, _ = await cached_service(env, redis_cache, monkeypatch)
    issued = await await_new_iat(env)
    alice = header(now=issued)
    async with real_http(service) as client:
        response, _ = await probe(client, alice)
        assert ids(response, "constraints") == {"KEP-3329", "KEP-3939"}
        before_final, release = asyncio.Event(), asyncio.Event()
        finish = service.finish_delivery

        async def pause(grant, publication):
            before_final.set()
            await release.wait()
            await finish(grant, publication)

        with monkeypatch.context() as patch:
            patch.setattr(service, "finish_delivery", pause)
            async with asyncio.TaskGroup() as tasks:
                read = tasks.create_task(probe(client, alice))
                await asyncio.wait_for(before_final.wait(), 8)
                try:
                    assert recorded[-1][0].cache_status == "HIT"
                    await env.adapter.set_kep_acl("KEP-3939", [])
                finally:
                    release.set()
        assert_auth_error(*read.result())
        renewed, wire = await probe(client, header(now=await await_new_iat(env)))
        assert renewed["status"] == "OK" and ids(renewed, "constraints") == {"KEP-3329"}
        assert_no_3939(renewed, wire)


@pytest.mark.parametrize("disconnect", [False, True], ids=["last-send", "disconnect"])
async def test_t6_real_http_holds_pg_share_locks_through_transport(
    mutable_corpus, redis_cache, monkeypatch, disconnect
):
    env = mutable_corpus
    service, recorded, _ = await cached_service(env, redis_cache, monkeypatch)
    pids = record_gate_pid(env, monkeypatch)
    in_send, release = asyncio.Event(), asyncio.Event()
    armed = False

    def wrap(app):
        async def controlled(scope, receive, send):
            async def hold_last(message):
                if (
                    armed
                    and scope["type"] == "http"
                    and message["type"] == "http.response.body"
                ):
                    in_send.set()
                    await release.wait()
                    if disconnect:
                        raise OSError("simulated transport disconnect")
                await send(message)

            await app(scope, receive, hold_last)

        return controlled

    async def read_request(client, alice):
        if disconnect:
            with pytest.raises(httpx.RemoteProtocolError):
                await probe(client, alice)
            return None
        return await probe(client, alice)

    alice = header(now=await await_new_iat(env))
    async with real_http(service, wrap=wrap) as client:
        before, _ = await probe(client, alice)
        assert ids(before, "constraints") == {"KEP-3329", "KEP-3939"}
        armed = True
        async with asyncio.TaskGroup() as tasks:
            reader = tasks.create_task(read_request(client, alice))
            await asyncio.wait_for(in_send.wait(), timeout=8)
            assert recorded[-1][0].cache_status == "HIT"
            writer = tasks.create_task(env.adapter.set_kep_acl("KEP-3939", []))
            try:
                await wait_for_blocked_session(env, pids[-1], writer)
                assert not writer.done() and not reader.done()
            finally:
                release.set()
        armed = False
        if not disconnect:
            assert ids(reader.result()[0], "constraints") == {"KEP-3329", "KEP-3939"}
        assert_auth_error(*(await probe(client, alice)))
        recovered, wire = await probe(client, header(now=await await_new_iat(env)))
        assert recovered["status"] == "OK" and ids(recovered, "constraints") == {
            "KEP-3329"
        }
        assert_no_3939(recovered, wire)


async def test_t6_same_physical_generation_then_new_physical_pg_marker(
    mutable_corpus, frozen, redis_cache, monkeypatch
):
    env = mutable_corpus
    service, recorded, _ = await cached_service(env, redis_cache, monkeypatch)

    async def marker():
        (row,) = await env.sql(
            "SELECT query_cache_invalidation_required FROM runtime_metadata"
        )
        return row["query_cache_invalidation_required"]

    manifest, docs = frozen
    original = next(doc.entry for doc in docs if doc.entry.doc_id == "KEP-9901")
    start = original.valid_from_ts
    same = variation(
        env, frozen, "prior-same-observation", start=start - 10, stop=start
    )
    changed = variation(
        env,
        frozen,
        "prior-different-physical",
        start=start - 30,
        stop=start - 20,
        status="implemented",
    )
    async with real_http(service) as client:
        alice = header(now=await await_new_iat(env))
        await probe(client, alice)
        await probe(client, alice)
        initial, grant = recorded[-1]
        assert initial.cache_status == "HIT" and not await marker()
        initial_generation = initial.stamp.corpus_generation
        initial_fence = grant.expected_fence
        (original_observation,) = await env.sql(
            """
            SELECT physical_document_id, physical_revision_id
            FROM strata_observations
            WHERE snapshot_id = %s AND doc_id = %s AND published
            """,
            (manifest.snapshot_id, original.doc_id),
        )
        original_physical_pair = (
            original_observation["physical_document_id"],
            original_observation["physical_revision_id"],
        )
        first = (await env.admit(same)).documents[0]
        assert not first.reused
        assert (
            first.physical_document_id,
            first.physical_revision_id,
        ) == original_physical_pair
        assert await env.generation() == initial_generation + 1
        assert not await marker()
        after, _ = await probe(client, alice)
        assert after["status"] == "OK"
        receipt, grant = recorded[-1]
        assert (
            receipt.cache_status == "MISS"
            and receipt.stamp.corpus_generation == initial_generation + 1
        )
        assert grant.expected_fence == initial_fence
        second = (await env.admit(changed)).documents[0]
        assert (
            not second.reused
            and second.physical_document_id != first.physical_document_id
        )
        assert await marker() and await env.generation() == initial_generation + 2
        assert await service.cache_store.get_write_fence() == initial_fence
        await asyncio.sleep(service.config.cache_recovery_interval_sec)
        current, _ = await probe(client, header(now=await await_new_iat(env)))
        receipt, grant = recorded[-1]
        assert current["status"] == "OK" and receipt.cache_status == "BYPASSED"
        assert grant.expected_fence is None and not await marker()
        assert await service.cache_store.get_write_fence() != initial_fence


async def test_t1_metadata_only_and_http_protocol_contract(
    stable_corpus, redis_cache, monkeypatch
):
    service, recorded, _ = await cached_service(stable_corpus, redis_cache, monkeypatch)

    async def unexpected(*_args, **_kwargs):
        pytest.fail("the probe used a retrieval provider")

    for provider, method in (
        (stable_corpus.adapter.embedding, "embed_query"),
        (stable_corpus.adapter.index, "search_dense"),
        (stable_corpus.adapter.index, "search_bm25"),
        (stable_corpus.adapter._reranker, "score"),
    ):
        monkeypatch.setattr(provider, method, unexpected)
    async with real_http(service) as client:
        assert (await client.get("/healthz")).status_code == 200
        invalid = await client.post(
            "/mcp", headers={**ACCEPT, "authorization": "Bearer invalid"}, json={}
        )
        assert invalid.status_code == 401
        for tool, request in (
            ("probe_design_constraints", _PROBE),
            ("query_design_context", _T2),
        ):
            bad = await client.post(
                "/mcp",
                headers={**ACCEPT, "authorization": bearer()},
                json=call_payload(
                    tool, request.model_dump(mode="json") | {"force_acl": True}
                ),
            )
            assert bad.json()["error"]["code"] == -32602
            assert not recorded
        alice, _ = await probe(client, bearer())
        bob, wire = await probe(client, bearer("bob"))
        assert alice["status"] == bob["status"] == "OK"
        assert ids(alice, "constraints") == {"KEP-3329", "KEP-3939"}
        assert ids(bob, "constraints") == {"KEP-3329"}
        assert_no_3939(bob, wire)


async def test_t2_full_frozen_jobspec_parent_through_real_http(
    stable_corpus, frozen, redis_cache, monkeypatch
):
    service, _, _ = await cached_service(stable_corpus, redis_cache, monkeypatch)
    async with real_http(service) as client:
        result, wire = await ask(client, _T2, bearer("bob"))
    assert result["status"] == "OK"
    (item,) = [item for item in result["evidences"] if item["section_path"] == _JOBSPEC]
    doc, section = source_section(frozen, "3329", _JOBSPEC)
    assert item["doc_id"] == "KEP-3329" and item["is_current_at_target"]
    assert (
        item["blob_sha"]
        == doc.entry.blob_sha
        == "03043b6dc8b2baa2d1a0464c769c73c013fbb82e"
    )
    assert item["doc_commit_sha"] == doc.entry.doc_commit_sha
    assert (item["line_start"], item["line_end"]) == (1354, 1535)
    assert item["content"] == section.content == source_slice(doc, 1354, 1535)
    assert source_slice(doc, 1388, 1393) in item["content"]
    assert_no_3939(result, wire)


async def test_t3_real_one_hop_authorized_only(stable_corpus, redis_cache, monkeypatch):
    env = stable_corpus
    service, _, _ = await cached_service(env, redis_cache, monkeypatch)
    related = []
    original = env.adapter.fetch_related

    async def traced(ctx, **options):
        result = await original(ctx, **options)
        if (
            options["relation"] == "see_also"
            and options["source_obs_ref"].doc_id == "KEP-3329"
        ):
            related.extend(
                parent.item
                for parent in result.parents
                if parent.item.doc_id == "KEP-3939"
            )
        return result

    monkeypatch.setattr(env.adapter, "fetch_related", traced)
    async with real_http(service) as client:
        alice, _ = await ask(client, _INTERACTION, bearer())
        assert alice["status"] == "OK" and related
        assert any(
            {key: value for key, value in item.items() if key != "recall_reason"}
            == parent.model_dump(mode="json", exclude={"recall_reason"})
            for item in alice["evidences"]
            for parent in related
        )
        bob, wire = await ask(client, _INTERACTION, bearer("bob"))
        assert bob["status"] in {"OK", "INSUFFICIENT_EVIDENCE"}
        assert_no_3939(bob, wire)


async def test_t4_explicit_history_is_required_and_preserves_table_and_note(
    stable_corpus, frozen, redis_cache, monkeypatch
):
    service, _, _ = await cached_service(stable_corpus, redis_cache, monkeypatch)
    async with real_http(service) as client:
        for mode in ("auto", "active"):
            result, _ = await ask(
                client, _T4.model_copy(update={"mode": mode}), bearer()
            )
            assert (
                result["status"] == "EXPIRED_OR_DRAFT_ONLY"
                and result["evidences"] == []
            )
        historical = _T4.model_copy(update={"mode": "history"})
        result, _ = await ask(client, historical, bearer())
        assert result["status"] == "OK"
        (item,) = [
            item for item in result["evidences"] if item["section_path"] == _MATRIX
        ]
        doc, section = source_section(frozen, "9901", _MATRIX)
        assert item["doc_id"] == "KEP-9901" and (
            item["line_start"],
            item["line_end"],
        ) == (15, 25)
        assert item["content"] == section.content == source_slice(doc, 15, 25)
        assert "| --- | --- | --- |" in item["content"] and "Note:" in item["content"]
        assert not item["is_current_at_target"] and item["kep_status"] == "provisional"
        bob, wire = await ask(client, historical, bearer("bob"))
        assert bob["status"] == "INSUFFICIENT_EVIDENCE" and "9901" not in wire


async def test_t5_exact_token_budget_and_real_unrelated_request(
    stable_corpus, frozen, redis_cache, monkeypatch
):
    env = stable_corpus
    doc, section = source_section(frozen, "3329", _JOBSPEC)
    assert QwenLocalTokenCounter().count_tokens(section.content) == 1762
    service, _, _ = await cached_service(
        env, redis_cache, monkeypatch, STRATA_TOKEN_BUDGET="1762"
    )
    async with real_http(service) as client:
        unrelated, _ = await ask(client, _UNRELATED, bearer())
        assert (
            unrelated["status"] == "INSUFFICIENT_EVIDENCE"
            and unrelated["evidences"] == []
        )
        constrain_first_pass(env, monkeypatch, doc_id="KEP-3329", section_path=_JOBSPEC)
        exact, _ = await ask(client, _T5, bearer("bob"))
        (item,) = exact["evidences"]
        assert exact["status"] == "OK"
        assert item["content"] == source_slice(doc, 1354, 1535)
    smaller, _, _ = await cached_service(
        env, redis_cache, monkeypatch, STRATA_TOKEN_BUDGET="1761"
    )
    async with real_http(smaller) as client:
        result, _ = await ask(client, _T5, bearer("bob"))
        assert result["status"] == "INSUFFICIENT_EVIDENCE" and result["evidences"] == []
