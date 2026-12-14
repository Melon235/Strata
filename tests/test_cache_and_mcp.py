"""Offline cache contracts and real MCP 2.x request handling."""

import asyncio
import json
from contextlib import AsyncExitStack, asynccontextmanager
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml
from atlasrag.domain.errors import (
    DependencyTimeoutError,
    DependencyUnavailableError,
    InvariantViolationError,
)
from atlasrag.mcp.revalidation import McpEpochRevokedError
from atlasrag.providers.cache.keys import QUERY_WRITE_FENCE_KEY
from atlasrag.runtime.cache_freshness import CacheFreshnessBarrier, CacheFreshnessState
from atlasrag.services.local_evidence.profile import LocalEvidenceProfile
from pydantic import ValidationError
from redis.exceptions import (
    AuthenticationError,
    AuthorizationError,
    ResponseError,
)
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from test_probe_and_acl import (
    NOW,
    ROOT,
    dependency,
    header,
    observation,
    settings,
)
from test_router_and_verifier import Router, direct_adapter

from strata.auth import StrataAuthenticator
from strata.cache import (
    CachedQueryEntry,
    InMemoryStrataEvidenceCache,
    RedisStrataEvidenceCache,
    StrataCacheFreshnessOwner,
    StrataSingleFlight,
    freshness_redis_provider,
    probe_cache_key,
    query_cache_key,
    validate_cache_key,
)
from strata.ingestion.ingest_snapshot import ingestion_runtime
from strata.mcp_server import create_mcp_app
from strata.models import (
    ProbeDesignConstraintsRequest,
    QueryDesignContextRequest,
    StrataStatus,
)
from strata.pipeline.router import route_query
from strata.pipeline.service import StrataService

PATH = "pkg/controller/job/job_controller.go"
PROBE = ProbeDesignConstraintsRequest(file_paths=(PATH,))
QUERY = QueryDesignContextRequest(
    decision_question="What permits retries?", file_paths=(PATH,)
)
ACCEPT = {"accept": "application/json, text/event-stream"}


class FakeRedis:
    def __init__(self):
        self.data = {}
        self.ensure = AsyncMock(side_effect=self._ensure)
        self.cas = AsyncMock(side_effect=self._cas)

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value):
        self.data[key] = value.encode() if isinstance(value, str) else value
        return True

    async def delete(self, key):
        return int(self.data.pop(key, None) is not None)

    async def scan(self, **_):
        return 0, []

    async def eval(self, script, numkeys, *args):
        assert "redis.call" in script
        if numkeys == 1:
            return await self.ensure(*args)
        assert numkeys == 2
        return await self.cas(*args)

    async def _ensure(self, key, candidate):
        return self.data.setdefault(key, candidate.encode())

    async def _cas(self, fence_key, key, fence, value, ttl):
        assert fence_key == QUERY_WRITE_FENCE_KEY and 1 <= ttl <= 86400
        if self.data.get(fence_key) != fence.encode():
            return 0
        self.data[key] = value
        return 1


class FreshnessUnit:
    def __init__(self):
        self.marker = False
        self.runtime_metadata = SimpleNamespace(
            get=AsyncMock(side_effect=self._get),
            set_query_cache_invalidation_required=AsyncMock(side_effect=self._set),
        )
        self.commit = AsyncMock()

    async def _get(self):
        return SimpleNamespace(query_cache_invalidation_required=self.marker)

    async def _set(self, value):
        self.marker = value
        return await self._get()

    @asynccontextmanager
    async def uow(self):
        yield self


async def cached_pipeline(*, config=None, now=None, obs=None, redis=None, **options):
    config = config or settings()
    obs = obs or observation(3329)
    adapter, calls = direct_adapter(obs)
    adapter.runtime = ingestion_runtime(
        Path("/tmp/strata-cache-test"),
        config.postgres_dsn,
        config.milvus_uri,
        device="cpu",
    )
    clock = now or (lambda: NOW)
    auth = StrataAuthenticator(config, clock=clock)
    redis = redis or FakeRedis()
    unit = FreshnessUnit()
    cache = RedisStrataEvidenceCache(redis, timeout_sec=0.5, hmac_key=b"k" * 32)
    barrier = CacheFreshnessBarrier(
        redis=freshness_redis_provider(redis, timeout_sec=0.5),
        uow_factory=unit.uow,
        retry_interval_seconds=0.01,
    )
    when = [0.0]
    owner = StrataCacheFreshnessOwner(
        cache,
        barrier,
        recovery_interval_sec=1,
        redis_timeout_sec=0.5,
        clock=lambda: when[0],
    )
    assert await owner.initialize() is CacheFreshnessState.TRUSTED
    service = StrataService(
        config,
        adapter,
        authenticator=auth,
        token_counter=SimpleNamespace(count_tokens=len),
        cache_store=cache,
        freshness_owner=owner,
        **options,
    )
    return SimpleNamespace(
        service=service,
        adapter=adapter,
        calls=calls,
        obs=obs,
        redis=redis,
        cache=cache,
        barrier=barrier,
        owner=owner,
        unit=unit,
        when=when,
        auth=auth,
        config=config,
    )


def assert_error(receipt):
    assert receipt.response.status == StrataStatus.AUTH_OR_SERVICE_ERROR
    assert receipt.cache_status == "BYPASSED"
    assert receipt.stamp is None and receipt.dependencies == ()
    assert not getattr(receipt.response, "constraints", ())
    assert not getattr(receipt.response, "evidences", ())
    assert getattr(receipt.response, "conflict_summary", None) is None
    assert getattr(receipt.response, "missing_decision", None) is None
    if hasattr(receipt.response, "metrics"):
        assert not any(receipt.response.metrics.model_dump().values())


def query_entries(redis):
    return {
        key: value
        for key, value in redis.data.items()
        if key.startswith("strata:mcp:evidence:query:")
    }


def test_compose_binds_only_required_shared_model_blobs():
    compose = yaml.safe_load(
        (ROOT / "deploy/docker-compose.yml").read_text(encoding="utf-8")
    )
    cache_root = "${STRATA_HF_HUB_CACHE:-${HOME}/.cache/huggingface/hub}"
    qwen = (
        "f2/f26bc1cc8f0165387549ed9f0c32730b050c188d06acd72375c2bb7c2ab1381d",
        "7f/7f7828f2f177a8fecc364286be9c2c09ea5c1890f3c6f6b4c0ef6aa5f57d44c5",
    )
    bge = (
        "a6/a6f245d5141ef77b3b89d7b7b9abc5ffcc095aad2908a46268b077c87d7319b6",
        "8b/8b03b9e079abc849bdd27d0942fa6a77f9e7836db188512be97e4b3d52f415a8",
        "9e/9ed473ea2f42f1bab57bc585c3a90e9eb52ad04c8c15607e59006635dd305847",
    )
    for service, required in (("strata-ingest", qwen), ("strata-mcp", qwen + bge)):
        shared = []
        for bind in compose["services"][service]["volumes"]:
            source, destination = bind.rsplit(":/", 1)
            target, _, mode = destination.partition(":")
            assert source.rstrip("/") not in {cache_root, cache_root + "/blobs"}
            assert not source.rstrip("/").endswith(("/huggingface", "/huggingface/hub"))
            assert target.rstrip("/") not in {
                "models",
                "models/hub",
                "models/hub/blobs",
            }
            if service == "strata-mcp":
                assert "raw" not in PurePosixPath(source).parts
                assert "raw" not in PurePosixPath(target).parts
            if target.startswith("models/hub/blobs/"):
                shared.append((source, target, mode))
        assert sorted(shared) == sorted(
            (f"{cache_root}/blobs/{blob}", f"models/hub/blobs/{blob}", "ro")
            for blob in required
        )


def _matches_docker_pattern(pattern, path):
    if not pattern:
        return not path
    head, tail = pattern[0], pattern[1:]
    if head == "**":
        return any(
            _matches_docker_pattern(tail, path[i:]) for i in range(len(path) + 1)
        )
    return (
        bool(path)
        and fnmatchcase(path[0], head)
        and _matches_docker_pattern(tail, path[1:])
    )


def test_dockerignore_keeps_build_inputs_and_excludes_corpus_and_evaluations():
    rules = (
        (ROOT / "deploy/Dockerfile.dockerignore")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    included = (
        "README.md",
        "pyproject.toml",
        "src/strata/mcp_server.py",
        "data/probe_map.yaml",
        "data/snapshots/manifest.json",
        "vendor/AtlasRAG/README.md",
        "vendor/AtlasRAG/pyproject.toml",
        "vendor/AtlasRAG/alembic.ini",
        "vendor/AtlasRAG/migrations/versions/20261207_0003_stage13_document_epoch.py",
        "vendor/AtlasRAG/src/atlasrag/runtime/cache_freshness.py",
    )
    excluded = (
        "vendor/AtlasRAG/docs/stages/stage-09-diagnostic-50/evaluation_panel_20_gold.json",
        "vendor/AtlasRAG/docs/stages/stage-09-deepeval-run/production_captures.jsonl",
        "vendor/AtlasRAG/benchmarks/evaluation/capture.py",
        "data/snapshots/raw/frozen/keps/test/README.md",
        "data/snapshots/private.json",
        "data/private.json",
        "vendor/other/private.json",
    )
    for paths, expect_excluded in ((included, False), (excluded, True)):
        for path in paths:
            parts = PurePosixPath(path).parts
            parents = tuple(parts[:i] for i in range(1, len(parts) + 1))
            is_excluded = False
            # Docker matches the path or a parent, and the last matching rule wins.
            for line in rules:
                rule = line.strip()
                if not rule or rule.startswith("#"):
                    continue
                pattern = PurePosixPath(rule.removeprefix("!").strip("/")).parts
                if any(_matches_docker_pattern(pattern, parent) for parent in parents):
                    is_excluded = not rule.startswith("!")
            assert is_excluded == expect_excluded, path


def test_config_limits_and_comma_separated_allowlists():
    config = settings(
        STRATA_MCP_ALLOWED_HOSTS=" localhost:*, strata-mcp:* ",
        STRATA_MCP_ALLOWED_ORIGINS="http://strata-mcp:*",
    )
    assert config.mcp_allowed_hosts == ("localhost:*", "strata-mcp:*")
    assert config.mcp_allowed_origins == ("http://strata-mcp:*",)
    for key, value in (
        ("STRATA_MCP_MOUNT_PATH", "/healthz"),
        ("STRATA_MCP_MOUNT_PATH", "/"),
        ("STRATA_MCP_MOUNT_PATH", "mcp"),
        ("STRATA_EVIDENCE_CACHE_TTL_SEC", "86401"),
        ("STRATA_CACHE_REDIS_TIMEOUT_SEC", "nan"),
        ("STRATA_MCP_PORT", "65536"),
        ("STRATA_MCP_MAX_REQUEST_BYTES", "1023"),
    ):
        with pytest.raises(ValidationError):
            settings(**{key: value})


@pytest.mark.asyncio
async def test_cache_key_binds_typed_tool_scope_state_cut_and_runtime():
    env = await cached_pipeline()
    ctx = await env.service._open_read_context(header())
    route = await route_query(QUERY, env.config)
    args = (ctx, env.adapter, env.config, QUERY, route)
    original = query_cache_key(*args)
    parts = original.removeprefix("strata:mcp:evidence:").split(":")
    assert parts[0] == "query" and len(parts) == 6
    assert all(
        len(part) == 64 and int(part, 16) >= 0 and part == part.lower()
        for part in parts[1:]
    )
    bob = await env.service._open_read_context(header("bob"))
    for changed in (
        bob,
        ctx.model_copy(
            update={
                "scope": ctx.scope.model_copy(
                    update={"acl_principals": ("alice", "group:builders")}
                )
            }
        ),
        ctx.model_copy(update={"epochs": ((ctx.epochs[0][0], 9),)}),
        ctx.model_copy(update={"corpus_generation": ctx.corpus_generation + 1}),
        ctx.model_copy(
            update={"target": ctx.target.model_copy(update={"commit_ts": 9})}
        ),
        ctx.model_copy(
            update={"target": ctx.target.model_copy(update={"commit_sha": "b" * 40})}
        ),
        ctx.model_copy(
            update={"target": ctx.target.model_copy(update={"version": "1.77"})}
        ),
    ):
        assert query_cache_key(changed, *args[1:]) != original
    for changed in (
        QUERY.model_copy(update={"mode": "history"}),
        QUERY.model_copy(update={"mode": "active"}),
        QUERY.model_copy(update={"symbols": ("JobSpec",)}),
        QUERY.model_copy(update={"file_paths": ("pkg/apis/batch/v1/types.go",)}),
    ):
        assert query_cache_key(*args[:3], changed, route) != original
    for changed in (
        route.model_copy(update={"rewritten_queries": ("other",)}),
        route.model_copy(update={"expand_1hop": False}),
    ):
        assert query_cache_key(*args[:4], changed) != original
    for field, value in (
        ("token_budget", 1801),
        ("rerank_min_score", 0.5),
        ("include_alternatives", False),
        ("enable_llm_router", True),
        ("enable_llm_verifier", True),
        ("llm_model", "another"),
    ):
        assert (
            query_cache_key(
                ctx,
                env.adapter,
                env.config.model_copy(update={field: value}),
                QUERY,
                route,
            )
            != original
        )
    runtime = env.adapter.runtime
    for field, value in (
        ("reranker_model_id", "another"),
        ("reranker_model_revision", "a" * 40),
    ):
        env.adapter.runtime = runtime.model_copy(
            update={"models": runtime.models.model_copy(update={field: value})}
        )
        assert query_cache_key(*args) != original
    env.adapter.runtime = runtime
    env.adapter._evidence_profile = LocalEvidenceProfile(dense_top_k=4)
    assert query_cache_key(*args) != original
    probe = probe_cache_key(ctx, env.adapter, env.service._probe_map, PROBE)
    env.adapter.runtime = runtime.model_copy(
        update={
            "part_i": runtime.part_i.model_copy(
                update={"loader_behavior_version": "test-v2"}
            )
        }
    )
    assert probe_cache_key(ctx, env.adapter, env.service._probe_map, PROBE) != probe
    with pytest.raises(InvariantViolationError):
        await env.cache.get_probe(original, "fence")
    for invalid in (
        original.upper(),
        original + ":extra",
        original[:-1],
        ":" + original,
    ):
        with pytest.raises(InvariantViolationError):
            validate_cache_key(invalid, "query")


@pytest.mark.asyncio
async def test_typed_envelope_authenticates_before_parsing_and_detects_cross_key(
    monkeypatch,
):
    env = await cached_pipeline()
    receipt = await env.service.query_design_context_with_receipt(header(), QUERY)
    assert receipt.cache_status == "MISS"
    ((key, wire),) = query_entries(env.redis).items()
    fence = await env.cache.get_write_fence()
    assert (await env.cache.get_query(key, fence)).dependencies == receipt.dependencies

    parse = CachedQueryEntry.model_validate_json
    calls = []

    def validate(payload):
        calls.append(payload)
        return parse(payload)

    monkeypatch.setattr(CachedQueryEntry, "model_validate_json", validate)
    generation, mac, payload = wire.split(b".", 2)
    swapped = key[:-64] + ("0" * 64)
    env.redis.data[swapped] = wire
    assert await env.cache.get_query(swapped, fence) is None
    for corrupted in (b"corrupt", b"0" * 64 + b"." + mac + b"." + payload, wire + b" "):
        env.redis.data[key] = corrupted
        assert await env.cache.get_query(key, fence) is None
    assert calls == []

    malformed = b'{"execution": [1,2,3]}'
    env.redis.data[key] = b".".join(
        (generation, env.cache._mac(key, malformed), malformed)
    )
    assert await env.cache.get_query(key, fence) is None and calls == [malformed]
    recomputed = await env.service.query_design_context_with_receipt(header(), QUERY)
    assert recomputed.cache_status == "MISS"
    assert env.adapter.search_children.await_count == 2
    with pytest.raises(ValidationError):
        await env.cache.put_query(key, fence, env.service.query_error(), 10)
    with pytest.raises(InvariantViolationError):
        await env.cache.put_query(key, fence, receipt, 0)


@pytest.mark.asyncio
async def test_in_memory_cache_ttl_and_cas_use_same_envelope():
    env = await cached_pipeline()
    receipt = await env.service.query_design_context_with_receipt(header(), QUERY)
    (key,) = query_entries(env.redis)
    now = [100.0]
    cache = InMemoryStrataEvidenceCache(write_fence="current", clock=lambda: now[0])
    assert not await cache.put_query(key, "old", receipt, 1)
    assert await cache.put_query(key, "current", receipt, 1)
    assert (await cache.get_query(key, "current")).dependencies == receipt.dependencies
    assert await cache.get_query(key, "old") is None
    now[0] += 1
    assert await cache.get_query(key, "current") is None


@pytest.mark.asyncio
async def test_query_cache_uses_real_route_and_per_call_metrics():
    router = Router()
    router.route.side_effect = [
        ({"intent": "active", "rewritten_queries": ["first"], "expand_1hop": True}, 11),
        ({"intent": "active", "rewritten_queries": ["first"], "expand_1hop": True}, 12),
        (
            {"intent": "active", "rewritten_queries": ["second"], "expand_1hop": True},
            13,
        ),
        (
            {
                "intent": "history",
                "rewritten_queries": ["second"],
                "expand_1hop": False,
            },
            14,
        ),
    ]
    env = await cached_pipeline(
        config=settings(STRATA_ENABLE_LLM_ROUTER="true"), llm_router=router
    )
    for expected, tokens in (("MISS", 11), ("HIT", 12), ("MISS", 13), ("MISS", 14)):
        result = await env.service.query_design_context_with_receipt(header(), QUERY)
        assert result.response.status is StrataStatus.OK
        assert result.cache_status == expected
        assert (
            result.response.metrics.router_used
            and result.response.metrics.router_tokens == tokens
        )
        assert result.response.metrics.verifier_tokens == 0
    assert len(query_entries(env.redis)) == env.adapter.search_children.await_count == 3
    assert router.route.await_count == 4


@pytest.mark.asyncio
async def test_negative_cache_entry_keeps_dependency_and_denies_if_pg_rejects():
    env = await cached_pipeline(obs=observation(3329, kep_status="provisional"))
    result = await env.service.query_design_context_with_receipt(header(), QUERY)
    assert result.response.status is StrataStatus.EXPIRED_OR_DRAFT_ONLY
    assert result.cache_status == "MISS" and result.dependencies == (
        dependency(env.obs),
    )
    (key,) = query_entries(env.redis)
    saved = await env.cache.get_query(key, await env.cache.get_write_fence())
    assert saved.dependencies == result.dependencies
    env.adapter.revalidate_before_publication.side_effect = McpEpochRevokedError
    assert_error(await env.service.query_design_context_with_receipt(header(), QUERY))
    assert env.adapter.search_children.await_count == 1
    assert (
        env.adapter.revalidate_before_publication.await_args.kwargs["dependencies"]
        == saved.dependencies
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["stamp", "target", "coverage", "applicability"])
async def test_signed_stale_or_inadmissible_receipt_is_a_miss(changed):
    env = await cached_pipeline()
    receipt = await env.service.query_design_context_with_receipt(header(), QUERY)
    (key,) = query_entries(env.redis)
    if changed == "stamp":
        forged = receipt.model_copy(
            update={"stamp": receipt.stamp.model_copy(update={"corpus_generation": 0})}
        )
    elif changed == "coverage":
        forged = receipt.model_copy(update={"dependencies": ()})
    else:
        update = (
            {"target_commit": "b" * 40}
            if changed == "target"
            else {
                "evidences": (
                    receipt.response.evidences[0].model_copy(
                        update={"is_current_at_target": False}
                    ),
                )
            }
        )
        forged = receipt.model_copy(
            update={"response": receipt.response.model_copy(update=update)}
        )
    assert await env.cache.put_query(key, await env.cache.get_write_fence(), forged, 30)
    repaired = await env.service.query_design_context_with_receipt(header(), QUERY)
    assert (
        repaired.cache_status == "MISS" and repaired.response.status is StrataStatus.OK
    )
    assert repaired.dependencies == receipt.dependencies


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["marker", "old_before_recover", "old_during_ensure", "marked"]
)
async def test_owner_explicitly_rebuilds_instead_of_adopting_redis(case):
    env = await cached_pipeline()
    f0 = await env.cache.get_write_fence()
    await env.owner.initialize()
    f1 = await env.cache.get_write_fence()
    assert f0 != f1
    env.barrier._last_attempt = 0
    if case == "marker":
        env.unit.marker = True
    elif case == "old_before_recover":
        await env.redis.set(QUERY_WRITE_FENCE_KEY, f0)
    elif case == "old_during_ensure":

        async def rollback(key, _):
            await env.redis.set(key, f0)
            return f0.encode()

        env.redis.ensure.side_effect = rollback
    else:
        await env.owner.mark_bypassed()
    assert await env.owner.current_fence() is None
    if case == "old_during_ensure":
        env.redis.ensure.assert_awaited_once()
        assert env.barrier.active_write_fence == f0
        env.redis.ensure.side_effect = env.redis._ensure
    else:
        env.redis.ensure.assert_not_awaited()
    assert env.owner._trusted_fence == f1
    if case == "marker":
        assert not env.unit.marker
        assert await env.cache.get_write_fence() not in (f0, f1)
    env.when[0] = 1
    rebuilt = await env.owner.current_fence()
    assert rebuilt is not None and rebuilt not in (f0, f1)
    assert await env.cache.get_write_fence() == rebuilt


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [0, True, 2])
async def test_cas_rejection_and_impossible_result_fail_closed(result):
    env = await cached_pipeline()
    env.redis.cas.side_effect = None
    env.redis.cas.return_value = result
    assert_error(await env.service.query_design_context_with_receipt(header(), QUERY))
    assert not query_entries(env.redis)
    assert env.service._single_flight._pending == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [AuthenticationError, AuthorizationError, ResponseError]
)
async def test_redis_credentials_and_script_errors_do_not_bypass(failure):
    env = await cached_pipeline()
    env.redis.cas.side_effect = failure("Redis command refused")
    assert_error(await env.service.query_design_context_with_receipt(header(), QUERY))
    env.redis.get = AsyncMock(side_effect=failure("Redis command refused"))
    with pytest.raises(failure):
        await env.owner.current_fence()
    env.redis.set = AsyncMock(side_effect=failure("Redis command refused"))
    with pytest.raises(RuntimeError, match="Redis freshness"):
        await env.owner.initialize()


@pytest.mark.asyncio
async def test_redis_io_errors_are_distinct_from_cancellation():
    env = await cached_pipeline()
    for error, expected in (
        (RedisConnectionError, DependencyUnavailableError),
        (RedisTimeoutError, DependencyTimeoutError),
        (OSError, DependencyUnavailableError),
        (asyncio.CancelledError, asyncio.CancelledError),
    ):
        env.redis.get = AsyncMock(side_effect=error())
        with pytest.raises(expected):
            await env.cache.get_write_fence()


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [False, True], ids=["written-miss", "hit"])
@pytest.mark.parametrize("failure", ["expired", "rotated", "timeout"])
async def test_final_fence_and_expiry_rechecked_after_pg(cached, failure):
    now = [NOW]
    env = await cached_pipeline(
        now=lambda: now[0], config=settings(STRATA_CACHE_REDIS_TIMEOUT_SEC=".02")
    )
    if cached:
        receipt = await env.service.query_design_context_with_receipt(header(), QUERY)
        assert receipt.cache_status == "MISS"
    receipt, grant = await env.service.query_design_context_for_delivery(
        header(exp=NOW + 1), QUERY
    )
    assert receipt.cache_status == ("HIT" if cached else "MISS")
    assert grant.expected_fence is not None

    checks = []

    async def pg_gate(ctx, *, dependencies, publication):
        assert now[0] < ctx.principal.expires_at_epoch_seconds
        assert dependencies == receipt.dependencies
        assert publication is not None
        checks.append("pg")

    env.adapter.revalidate_before_publication.side_effect = pg_gate
    get_fence = env.cache.get_write_fence

    async def late_fence():
        assert checks == ["pg"]
        if failure == "expired":
            now[0] += 1
        elif failure == "rotated":
            await env.barrier.enforce()
        else:
            await asyncio.Event().wait()
        return await get_fence()

    env.cache.get_write_fence = late_fence
    env.service.query_design_context_for_delivery = AsyncMock(
        return_value=(receipt, grant)
    )
    assert_error(await env.service.query_design_context_with_receipt(header(), QUERY))


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RedisConnectionError, RedisTimeoutError])
async def test_one_connection_gate_releases_before_owner_and_follower_revalidates(
    failure,
):
    env = await cached_pipeline()
    pool = asyncio.Semaphore(1)
    computing = asyncio.Event()
    follower_waiting = asyncio.Event()
    cas_entered = asyncio.Event()
    recover_waiting = asyncio.Event()
    original_run = env.service._single_flight.run
    original_evaluate = env.service._evaluate
    now = [NOW]
    env.auth._clock = lambda: now[0]

    async def run(key, fence, compute):
        if env.service._single_flight._pending:
            follower_waiting.set()
        return await original_run(key, fence, compute)

    async def evaluate(*args):
        computing.set()
        await follower_waiting.wait()
        outcome = await original_evaluate(*args)
        return outcome.model_copy(update={"verifier_tokens": 27})

    @asynccontextmanager
    async def gate():
        async with pool:
            yield

    async def publish(ctx, *, dependencies, publication):
        assert dependencies == (dependency(env.obs),)
        await publication.enter_async_context(gate())
        env.auth.require_not_expired(ctx.principal)

    async def fail_cas(*_):
        assert pool.locked()
        cas_entered.set()
        await recover_waiting.wait()
        raise failure("simulated network I/O")

    async def recover():
        if cas_entered.is_set():
            recover_waiting.set()
            async with pool:
                pass

    env.service._single_flight.run = run
    env.service._evaluate = evaluate
    env.adapter.revalidate_before_publication.side_effect = publish
    env.redis.cas.side_effect = fail_cas
    env.barrier.recover_if_due = recover
    async with asyncio.timeout(2):
        leader = asyncio.create_task(
            env.service.query_design_context_with_receipt(header(), QUERY)
        )
        await computing.wait()
        follower = asyncio.create_task(
            env.service.query_design_context_with_receipt(header(exp=NOW + 1), QUERY)
        )
        await cas_entered.wait()
        stranger = asyncio.create_task(env.owner.current_fence())
        await recover_waiting.wait()
        now[0] += 1
        await stranger
        result, denied = await asyncio.gather(leader, follower)
    assert (
        result.cache_status == "BYPASSED"
        and result.response.metrics.verifier_tokens == 27
    )
    assert_error(denied)
    assert env.redis.cas.await_count == env.adapter.search_children.await_count == 1
    assert not pool.locked() and env.service._single_flight._pending == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("wrote", [False, True])
async def test_singleflight_followers_get_own_metrics_and_grant(wrote):
    env = await cached_pipeline()
    entered = asyncio.Event()
    coalesced = asyncio.Event()
    original_run = env.service._single_flight.run
    original_evaluate = env.service._evaluate

    async def evaluate(*args):
        entered.set()
        await coalesced.wait()
        return (await original_evaluate(*args)).model_copy(
            update={"verifier_tokens": 7}
        )

    async def run(key, fence, compute):
        if env.service._single_flight._pending:
            coalesced.set()
        return await original_run(key, fence, compute)

    env.service._single_flight.run = run
    env.service._evaluate = evaluate
    if not wrote:
        env.redis.cas.side_effect = RedisConnectionError()
    async with asyncio.timeout(2):
        leader = asyncio.create_task(
            env.service.query_design_context_for_delivery(header(), QUERY)
        )
        await entered.wait()
        follower = asyncio.create_task(
            env.service.query_design_context_for_delivery(header(exp=NOW + 1), QUERY)
        )
        (first, first_grant), (second, second_grant) = await asyncio.gather(
            leader, follower
        )
    assert (
        first.cache_status == second.cache_status == ("MISS" if wrote else "BYPASSED")
    )
    assert first.response.metrics.verifier_tokens == 7
    assert second.response.metrics.verifier_tokens == 0
    assert second_grant.ctx.principal.expires_at_epoch_seconds == NOW + 1
    assert first_grant.ctx.principal.expires_at_epoch_seconds == NOW + 90
    assert bool(second_grant.expected_fence) == wrote
    assert not env.service._single_flight._pending


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_leader", [False, True])
async def test_singleflight_cancellation_cleans_slot(cancel_leader):
    flight = StrataSingleFlight()
    started, release, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    receipt = (await cached_pipeline()).service.query_error()

    async def compute():
        started.set()
        await release.wait()
        return receipt, False

    async def follow():
        waiting.set()
        return await flight.run("key", "fence", compute)

    async with asyncio.timeout(2):
        leader = asyncio.create_task(flight.run("key", "fence", compute))
        await started.wait()
        follower = asyncio.create_task(follow())
        await waiting.wait()
        if cancel_leader:
            leader.cancel()
            for task in (leader, follower):
                with pytest.raises(asyncio.CancelledError):
                    await task
        else:
            follower.cancel()
            with pytest.raises(asyncio.CancelledError):
                await follower
            assert not leader.done()
            release.set()
            assert await leader == (receipt, False, True)
    assert not flight._pending


def call_payload(tool, arguments, *, id_=7):
    return {
        "jsonrpc": "2.0",
        "id": id_,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments, "_meta": {"progressToken": 1}},
    }


@asynccontextmanager
async def serving(env):
    lifecycle = []

    @asynccontextmanager
    async def runtime(_):
        lifecycle.append("startup")
        try:
            yield env.service
        finally:
            lifecycle.append("shutdown")

    app = create_mcp_app(env.config, runtime_factory=runtime)
    inbound, outbound = asyncio.Queue(), asyncio.Queue()
    await inbound.put({"type": "lifespan.startup"})
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(
            app({"type": "lifespan", "state": {}}, inbound.get, outbound.put)
        )
        assert (await outbound.get())["type"] == "lifespan.startup.complete"
        try:
            yield app, lifecycle
        finally:
            await inbound.put({"type": "lifespan.shutdown"})
            assert (await outbound.get())["type"] == "lifespan.shutdown.complete"


@pytest.mark.asyncio
async def test_real_mcp_sdk_annotations_strict_args_auth_and_limits():
    env = await cached_pipeline()
    for name in (
        "probe_design_constraints_for_delivery",
        "query_design_context_for_delivery",
    ):
        setattr(env.service, name, AsyncMock(wraps=getattr(env.service, name)))
    async with (
        serving(env) as (app, lifecycle),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8080"
        ) as client,
    ):
        auth = {**ACCEPT, "authorization": header()}
        health = await client.get("/healthz")
        assert health.status_code == 200 and health.json() == {
            "status": "ok",
            "service": "strata-mcp",
        }
        for authorization in (
            [],
            [("authorization", "Bearer invalid")],
            [("authorization", header()), ("authorization", header())],
            [("authorization", header(atlasrag_domains=["wrong-domain"]))],
        ):
            response = await client.post(
                "/mcp", headers=[*ACCEPT.items(), *authorization], json={}
            )
            assert response.status_code == 401
            assert response.headers["www-authenticate"] == "Bearer"
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["x-content-type-options"] == "nosniff"
        listing = await client.post(
            "/mcp",
            headers=auth,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
            },
        )
        tools = {item["name"]: item for item in listing.json()["result"]["tools"]}
        assert set(tools) == {"probe_design_constraints", "query_design_context"}
        for tool in tools.values():
            annotations = tool["annotations"]
            assert annotations == {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            }
        for tool, args in (
            ("probe_design_constraints", PROBE.model_dump(mode="json")),
            ("query_design_context", QUERY.model_dump(mode="json")),
        ):
            method = getattr(env.service, tool + "_for_delivery")
            invalid = await client.post(
                "/mcp",
                headers=auth,
                json=call_payload(tool, args | {"admin": "hidden"}),
            )
            assert invalid.json()["error"] == {
                "code": -32602,
                "message": "Invalid tool arguments",
            }
            method.assert_not_awaited()
            valid = await client.post(
                "/mcp", headers=auth, json=call_payload(tool, args)
            )
            assert valid.status_code == 200, valid.text
            result = valid.json()["result"]
            assert (
                json.loads(result["content"][0]["text"]) == result["structuredContent"]
            )
            assert result["structuredContent"]["status"] == "OK"
            assert "cache_status" not in valid.text
            method.assert_awaited_once()
        oversized = await client.post(
            "/mcp",
            headers={**auth, "content-type": "application/json"},
            content=b" " * 65537,
        )
        assert oversized.status_code == 413
        assert env.service.query_design_context_for_delivery.await_count == 1
    assert lifecycle == ["startup", "shutdown"]


async def raw_call(app, send):
    payload = call_payload("query_design_context", QUERY.model_dump(mode="json"))
    queued = asyncio.Queue()
    await queued.put({"type": "http.request", "body": json.dumps(payload).encode()})
    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "root_path": "",
            "method": "POST",
            "scheme": "http",
            "path": "/mcp",
            "query_string": b"",
            "headers": [
                (b"host", b"127.0.0.1:8080"),
                (b"authorization", header().encode()),
                (b"content-type", b"application/json"),
                (b"accept", ACCEPT["accept"].encode()),
            ],
        },
        queued.get,
        send,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("hit", [True, False], ids=["hit-publication", "miss-write"])
async def test_fence_read_completion_propagates_external_cancellation(hit):
    env = await cached_pipeline()
    if hit:
        warm = await env.service.query_design_context_with_receipt(header(), QUERY)
        assert warm.cache_status == "MISS"
    env.redis.cas.reset_mock()
    env.cache.put_query = AsyncMock(wraps=env.cache.put_query)
    at_fence = asyncio.Event()
    held_by = []
    messages = []

    @asynccontextmanager
    async def gate():
        held_by.append(asyncio.current_task())
        try:
            yield
        finally:
            assert held_by.pop() is asyncio.current_task()

    async def revalidate(ctx, *, dependencies, publication):
        await publication.enter_async_context(gate())

    get_fence = env.cache.get_write_fence

    async def wake_canceller_before_return():
        fence = await get_fence()
        if held_by:
            at_fence.set()
            if asyncio.current_task() is held_by[-1]:
                # Give the canceller a turn during an inline read. A child
                # read completes immediately while its caller still waits.
                await asyncio.sleep(0)
        return fence

    async def send(message):
        messages.append(message)

    env.adapter.revalidate_before_publication.side_effect = revalidate
    env.cache.get_write_fence = wake_canceller_before_return
    async with AsyncExitStack() as stack:
        if hit:
            app, _ = await stack.enter_async_context(serving(env))
            call = raw_call(app, send)
        else:
            call = env.service.query_design_context_for_delivery(header(), QUERY)
        async with asyncio.timeout(2), asyncio.TaskGroup() as requests:
            request = requests.create_task(call)
            await at_fence.wait()
            assert held_by == [request]
            assert bool(env.service._single_flight._pending) == (not hit)
            assert request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
    assert request.cancelled()
    assert not held_by and not env.service._single_flight._pending
    assert not messages
    env.cache.put_query.assert_not_awaited()
    env.redis.cas.assert_not_awaited()
    assert env.adapter.search_children.await_count == 1


@pytest.mark.asyncio
async def test_http_drops_a_buffered_business_response_without_grant_or_with_revocation():
    env = await cached_pipeline()
    receipt, grant = await env.service.query_design_context_for_delivery(
        header(), QUERY
    )
    method = AsyncMock(return_value=(receipt, None))
    env.service.query_design_context_for_delivery = method
    async with (
        serving(env) as (app, _),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8080"
        ) as client,
    ):
        for override in (
            (receipt, None),
            (receipt, grant),
            (env.service.query_error(), None),
        ):
            method.return_value = override
            env.adapter.revalidate_before_publication.reset_mock(side_effect=True)
            env.adapter.revalidate_before_publication.side_effect = McpEpochRevokedError
            response = await client.post(
                "/mcp",
                headers={**ACCEPT, "authorization": header()},
                json=call_payload(
                    "query_design_context", QUERY.model_dump(mode="json"), id_="q"
                ),
            )
            assert response.json()["id"] == "q"
            result = response.json()["result"]
            assert result["structuredContent"]["status"] == "AUTH_OR_SERVICE_ERROR"
            assert result["structuredContent"]["evidences"] == []
            assert (
                json.loads(result["content"][0]["text"]) == result["structuredContent"]
            )
            assert env.adapter.revalidate_before_publication.await_count == int(
                override == (receipt, grant)
            )


@pytest.mark.asyncio
async def test_chunked_oversize_replaced_before_headers():
    from strata.mcp_server import StrataMcpAsgiApp

    env = await cached_pipeline(config=settings(STRATA_MCP_MAX_RESPONSE_BYTES="1024"))
    messages = []

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        for _ in range(3):
            await send(
                {
                    "type": "http.response.body",
                    "body": b"sensitive" * 64,
                    "more_body": True,
                }
            )
        await send({"type": "http.response.body", "body": b""})

    async def send(message):
        messages.append(message)

    await raw_call(StrataMcpAsgiApp(inner, env.config, lambda: env.service), send)
    assert [message["type"] for message in messages] == [
        "http.response.start",
        "http.response.body",
    ]
    assert messages[0]["status"] == 500 and b"sensitive" not in messages[1]["body"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interrupt", ["acquire", "send-cancel", "send-disconnect", "send-timeout"]
)
async def test_asgi_cancel_and_send_failures_release_gate_in_the_same_task(interrupt):
    env = await cached_pipeline(
        config=settings(
            STRATA_EVIDENCE_CACHE_ENABLED="false",
            STRATA_MCP_SEND_TIMEOUT_SEC=".1",
        )
    )
    attempted, sending = asyncio.Event(), asyncio.Event()
    locked = []
    messages = []
    hold = asyncio.Event()

    @asynccontextmanager
    async def gate():
        attempted.set()
        if interrupt == "acquire":
            await hold.wait()
        task = asyncio.current_task()
        locked.append(task)
        try:
            yield
        finally:
            assert locked.pop() is asyncio.current_task()

    async def revalidate(ctx, *, dependencies, publication):
        await publication.enter_async_context(gate())

    async def send(message):
        assert locked == [asyncio.current_task()]
        messages.append(message["type"])
        if message["type"] == "http.response.body":
            sending.set()
            if interrupt == "send-disconnect":
                raise OSError("client left")
            await hold.wait()

    env.adapter.revalidate_before_publication.side_effect = revalidate
    async with serving(env) as (app, _), asyncio.timeout(2):
        task = asyncio.create_task(raw_call(app, send))
        await (attempted if interrupt == "acquire" else sending).wait()
        if interrupt in {"acquire", "send-cancel"}:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
        hold.set()
        await asyncio.sleep(0)
        assert not locked and not env.service._single_flight._pending
        assert messages.count("http.response.start") == int(interrupt != "acquire")
