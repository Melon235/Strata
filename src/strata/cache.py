"""Strata's authenticated evidence cache and write-fence ownership."""

import asyncio
import hmac
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from hashlib import sha256
from secrets import token_bytes
from time import monotonic
from typing import Literal, Protocol, Self, TypeVar, cast

from atlasrag._canonical import canonical_sha256
from atlasrag.config.fingerprint import pipeline_fingerprint
from atlasrag.domain.errors import (
    DependencyTimeoutError,
    DependencyUnavailableError,
    InvariantViolationError,
)
from atlasrag.providers.cache.keys import (
    QUERY_WRITE_FENCE_KEY,
    is_cache_key_component_safe,
    validate_write_fence_input,
)
from atlasrag.providers.cache.redis import RedisCacheProvider
from atlasrag.runtime.cache_freshness import CacheFreshnessState
from pydantic import ValidationError, model_validator
from redis.asyncio import Redis
from redis.exceptions import (
    AuthenticationError,
    AuthorizationError,
    RedisError,
)
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from strata.adapters.atlasrag_adapter import AtlasRagAdapter
from strata.auth import ReadContext
from strata.config import StrataConfig
from strata.models import (
    FrozenModel,
    ProbeDesignConstraintsRequest,
    ProbeExecution,
    QueryDesignContextRequest,
    QueryExecution,
    StrataStatus,
)
from strata.pipeline.probe import ProbeMap
from strata.pipeline.router import RouteDecision

_NAMESPACE = "strata:mcp:evidence:"
_DIGEST = re.compile(r"[a-f0-9]{64}")
_CAS = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
return 1
"""
CACHE_IO_ERRORS = (DependencyUnavailableError, DependencyTimeoutError)
Tool = Literal["probe", "query"]
Execution = ProbeExecution | QueryExecution


def validate_cache_key(key: str, tool: Tool) -> None:
    parts = key.removeprefix(_NAMESPACE).split(":")
    if (
        not key.startswith(_NAMESPACE)
        or tool not in ("probe", "query")
        or len(parts) != 6
        or parts[0] != tool
        or not all(is_cache_key_component_safe(part) for part in parts)
        or not all(_DIGEST.fullmatch(part) for part in parts[1:])
    ):
        raise InvariantViolationError


def _cache_key(tool: Tool, ctx: ReadContext, semantics: object, request: object) -> str:
    scope = ctx.scope
    digests = (
        canonical_sha256([scope.effective_domains, scope.classification_ceiling.value]),
        canonical_sha256([scope.principal_id, scope.acl_principals]),
        canonical_sha256(
            {
                "epochs": sorted(ctx.epochs),
                "corpus_generation": ctx.corpus_generation,
                "target": ctx.target.model_dump(mode="json"),
            }
        ),
        canonical_sha256(semantics),
        canonical_sha256(request),
    )
    key = _NAMESPACE + ":".join((tool, *digests))
    validate_cache_key(key, tool)
    return key


def probe_cache_key(
    ctx: ReadContext,
    adapter: AtlasRagAdapter,
    probe_map: ProbeMap,
    request: ProbeDesignConstraintsRequest,
) -> str:
    return _cache_key(
        "probe",
        ctx,
        {
            "probe_map": probe_map.model_dump(mode="json"),
            "pipeline_fp": pipeline_fingerprint(adapter.runtime),
        },
        {"file_paths": list(request.file_paths)},
    )


def query_cache_key(
    ctx: ReadContext,
    adapter: AtlasRagAdapter,
    config: StrataConfig,
    request: QueryDesignContextRequest,
    route: RouteDecision,
) -> str:
    return _cache_key(
        "query",
        ctx,
        {
            "pipeline_fp": pipeline_fingerprint(adapter.runtime),
            "reranker_model_id": adapter.runtime.models.reranker_model_id,
            "reranker_model_revision": adapter.runtime.models.reranker_model_revision,
            "profile": adapter.evidence_profile.model_dump(mode="json"),
            "token_budget": config.token_budget,
            "rerank_min_score": config.rerank_min_score,
            "include_alternatives": config.include_alternatives,
            "enable_llm_router": config.enable_llm_router,
            "enable_llm_verifier": config.enable_llm_verifier,
            "llm_model": config.llm_model,
        },
        {
            "decision_question": request.decision_question,
            "symbols": list(request.symbols),
            "file_paths": list(request.file_paths),
            "mode": request.mode,
            "display_policy": "history" if request.mode == "history" else "active",
            "rewritten_queries": list(route.rewritten_queries),
            "expand_1hop": route.expand_1hop,
        },
    )


class _CachedEntry(FrozenModel):
    write_fence: str
    execution: Execution

    @model_validator(mode="after")
    def check_entry(self) -> Self:
        validate_write_fence_input(self.write_fence)
        if (
            self.execution.stamp is None
            or self.execution.response.status == StrataStatus.AUTH_OR_SERVICE_ERROR
        ):
            raise ValueError("only business receipts can be cached")
        return self


class CachedProbeEntry(_CachedEntry):
    execution: ProbeExecution


class CachedQueryEntry(_CachedEntry):
    execution: QueryExecution


class StrataEvidenceCacheStore(Protocol):
    async def get_write_fence(self) -> str | None: ...

    async def get_probe(self, key: str, write_fence: str) -> ProbeExecution | None: ...

    async def get_query(self, key: str, write_fence: str) -> QueryExecution | None: ...

    async def put_probe(
        self, key: str, write_fence: str, execution: ProbeExecution, ttl: int
    ) -> bool: ...

    async def put_query(
        self, key: str, write_fence: str, execution: QueryExecution, ttl: int
    ) -> bool: ...


_EntryT = TypeVar("_EntryT", bound=_CachedEntry)


class _EvidenceCache:
    def __init__(self, hmac_key: bytes | None) -> None:
        self._hmac_key = token_bytes(32) if hmac_key is None else hmac_key
        if len(self._hmac_key) != 32:
            raise ValueError("evidence MAC key must be 32 bytes")

    async def _get(self, key: str) -> bytes | None:
        raise NotImplementedError

    async def _cas(self, key: str, fence: str, payload: bytes, ttl: int) -> bool:
        raise NotImplementedError

    def _mac(self, key: str, payload: bytes) -> bytes:
        return (
            hmac.digest(self._hmac_key, key.encode() + b"\x00" + payload, "sha256")
            .hex()
            .encode()
        )

    async def _get_entry(
        self, key: str, fence: str, tool: Tool, model: type[_EntryT]
    ) -> _EntryT | None:
        validate_cache_key(key, tool)
        validate_write_fence_input(fence)
        wire = await self._get(key)
        if wire is None:
            return None
        parts = wire.split(b".", 2)
        if len(parts) != 3:
            return None
        generation, mac, payload = parts
        if not hmac.compare_digest(
            generation, sha256(fence.encode()).hexdigest().encode()
        ):
            return None
        if not hmac.compare_digest(mac, self._mac(key, payload)):
            return None
        try:
            entry = model.model_validate_json(payload)
        except (ValidationError, InvariantViolationError):
            return None
        return entry if entry.write_fence == fence else None

    async def _put_entry(
        self, key: str, tool: Tool, entry: _CachedEntry, ttl: int
    ) -> bool:
        validate_cache_key(key, tool)
        if type(ttl) is not int or not 1 <= ttl <= 86400:
            raise InvariantViolationError
        fence = entry.write_fence
        payload = entry.model_dump_json().encode()
        wire = b".".join(
            (
                sha256(fence.encode()).hexdigest().encode(),
                self._mac(key, payload),
                payload,
            )
        )
        return await self._cas(key, fence, wire, ttl)

    async def get_probe(self, key: str, write_fence: str) -> ProbeExecution | None:
        entry = await self._get_entry(key, write_fence, "probe", CachedProbeEntry)
        return entry.execution if entry else None

    async def get_query(self, key: str, write_fence: str) -> QueryExecution | None:
        entry = await self._get_entry(key, write_fence, "query", CachedQueryEntry)
        return entry.execution if entry else None

    async def put_probe(
        self, key: str, write_fence: str, execution: ProbeExecution, ttl: int
    ) -> bool:
        return await self._put_entry(
            key,
            "probe",
            CachedProbeEntry(write_fence=write_fence, execution=execution),
            ttl,
        )

    async def put_query(
        self, key: str, write_fence: str, execution: QueryExecution, ttl: int
    ) -> bool:
        return await self._put_entry(
            key,
            "query",
            CachedQueryEntry(write_fence=write_fence, execution=execution),
            ttl,
        )


@contextmanager
def _normalize_redis_io() -> Iterator[None]:
    try:
        yield
    except (AuthenticationError, AuthorizationError):
        raise
    except (RedisTimeoutError, TimeoutError) as exc:
        raise DependencyTimeoutError from exc
    except (RedisConnectionError, OSError) as exc:
        raise DependencyUnavailableError from exc


class RedisStrataEvidenceCache(_EvidenceCache):
    def __init__(
        self, client: Redis, *, timeout_sec: float, hmac_key: bytes | None = None
    ) -> None:
        super().__init__(hmac_key)
        self._client = client
        self._timeout = timeout_sec

    async def _get(self, key: str) -> bytes | None:
        with _normalize_redis_io():
            async with asyncio.timeout(self._timeout):
                value = await self._client.get(key)
        if value is not None and not isinstance(value, bytes):
            raise InvariantViolationError
        return cast(bytes | None, value)

    async def get_write_fence(self) -> str | None:
        raw = await self._get(QUERY_WRITE_FENCE_KEY)
        if raw is None:
            return None
        try:
            return validate_write_fence_input(raw.decode())
        except UnicodeDecodeError:
            raise InvariantViolationError from None

    async def _cas(self, key: str, fence: str, payload: bytes, ttl: int) -> bool:
        with _normalize_redis_io():
            async with asyncio.timeout(self._timeout):
                result = await cast(
                    Awaitable[object],
                    self._client.eval(
                        _CAS, 2, QUERY_WRITE_FENCE_KEY, key, fence, payload, ttl
                    ),
                )
        if type(result) is not int or result not in (0, 1):
            raise InvariantViolationError
        return result == 1


class InMemoryStrataEvidenceCache(_EvidenceCache):
    def __init__(
        self,
        *,
        write_fence: str | None = None,
        hmac_key: bytes | None = None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        super().__init__(hmac_key)
        self.write_fence = write_fence
        self._clock = clock
        self._entries: dict[str, tuple[float, bytes]] = {}

    async def _get(self, key: str) -> bytes | None:
        entry = self._entries.get(key)
        if entry is not None:
            expires, payload = entry
            if self._clock() < expires:
                return payload
            del self._entries[key]
        return None

    async def get_write_fence(self) -> str | None:
        fence = self.write_fence
        return validate_write_fence_input(fence) if fence is not None else None

    async def _cas(self, key: str, fence: str, payload: bytes, ttl: int) -> bool:
        if self.write_fence != fence:
            return False
        self._entries[key] = (self._clock() + ttl, payload)
        return True


class _FreshnessRedisClient:
    """Keep Redis contract failures distinct at the vendor barrier boundary."""

    def __init__(self, client: Redis, timeout_sec: float) -> None:
        self._client = client
        self._timeout = timeout_sec

    def __getattr__(self, method: str) -> Callable[..., Awaitable[object]]:
        command = getattr(self._client, method)

        async def execute(*args: object, **kwargs: object) -> object:
            try:
                async with asyncio.timeout(self._timeout):
                    return await command(*args, **kwargs)
            except (AuthenticationError, AuthorizationError) as exc:
                raise RuntimeError(
                    "Redis freshness authentication or authorization failed"
                ) from exc
            except TimeoutError as exc:
                raise RedisTimeoutError from exc
            except OSError as exc:
                raise RedisConnectionError from exc
            except (RedisConnectionError, RedisTimeoutError):
                raise
            except RedisError as exc:
                raise RuntimeError("Redis freshness command failed") from exc

        return execute


def freshness_redis_provider(
    client: Redis, *, timeout_sec: float
) -> RedisCacheProvider:
    return RedisCacheProvider(cast(Redis, _FreshnessRedisClient(client, timeout_sec)))


async def read_write_fence(
    store: StrataEvidenceCacheStore, timeout_sec: float
) -> str | None:
    with _normalize_redis_io():
        async with asyncio.timeout(timeout_sec):
            fence = await store.get_write_fence()
    return fence


class _FreshnessBarrier(Protocol):
    @property
    def active_write_fence(self) -> str | None: ...

    @property
    def state(self) -> CacheFreshnessState: ...

    async def enforce(self) -> CacheFreshnessState: ...

    async def recover_if_due(self) -> CacheFreshnessState | None: ...


class StrataCacheFreshnessOwner:
    def __init__(
        self,
        store: StrataEvidenceCacheStore,
        barrier: _FreshnessBarrier,
        *,
        recovery_interval_sec: float,
        redis_timeout_sec: float,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._store = store
        self._barrier = barrier
        self._interval = recovery_interval_sec
        self._timeout = redis_timeout_sec
        self._clock = clock
        self._owner_lock = asyncio.Lock()
        self._trusted_fence: str | None = None
        self._locally_bypassed = True
        self._last_enforce_attempt = float("-inf")

    async def _enforce(self) -> CacheFreshnessState:
        self._last_enforce_attempt = self._clock()
        self._locally_bypassed = True
        try:
            state = await self._barrier.enforce()
        except CACHE_IO_ERRORS:
            return CacheFreshnessState.BYPASSED
        fence = self._barrier.active_write_fence
        if (
            state is CacheFreshnessState.TRUSTED
            and fence
            and fence != self._trusted_fence
        ):
            self._trusted_fence = validate_write_fence_input(fence)
            self._locally_bypassed = False
            return CacheFreshnessState.TRUSTED
        return CacheFreshnessState.BYPASSED

    async def initialize(self) -> CacheFreshnessState:
        async with self._owner_lock:
            return await self._enforce()

    async def mark_bypassed(self) -> None:
        async with self._owner_lock:
            self._locally_bypassed = True

    async def _enforce_if_due(self) -> None:
        if self._clock() - self._last_enforce_attempt >= self._interval:
            await self._enforce()

    async def current_fence(self) -> str | None:
        async with self._owner_lock:
            trusted = self._trusted_fence
            if self._locally_bypassed or trusted is None:
                await self._enforce_if_due()
                return None if self._locally_bypassed else self._trusted_fence
            try:
                live = await read_write_fence(self._store, self._timeout)
                if live == trusted:
                    await self._barrier.recover_if_due()
                    live_reread = await read_write_fence(self._store, self._timeout)
                    if (
                        self._barrier.state is CacheFreshnessState.TRUSTED
                        and self._barrier.active_write_fence == live_reread == trusted
                    ):
                        return trusted
            except CACHE_IO_ERRORS:
                self._locally_bypassed = True
                return None
            self._locally_bypassed = True
            await self._enforce_if_due()
            return None


_ExecutionT = TypeVar("_ExecutionT", ProbeExecution, QueryExecution)


class StrataSingleFlight:
    def __init__(self) -> None:
        self._pending: dict[
            tuple[str, str], asyncio.Future[tuple[Execution, bool]]
        ] = {}

    async def run(
        self,
        key: str,
        fence: str,
        compute: Callable[[], Awaitable[tuple[_ExecutionT, bool]]],
    ) -> tuple[_ExecutionT, bool, bool]:
        slot = (key, fence)
        existing = self._pending.get(slot)
        if existing is not None:
            receipt, wrote_here = await asyncio.shield(existing)
            return cast(_ExecutionT, receipt), wrote_here, False
        future: asyncio.Future[tuple[Execution, bool]] = (
            asyncio.get_running_loop().create_future()
        )
        self._pending[slot] = future
        try:
            receipt, wrote_here = await compute()
            future.set_result((receipt, wrote_here))
            return receipt, wrote_here, True
        except asyncio.CancelledError:
            future.cancel()
            raise
        except BaseException as exc:
            future.set_exception(exc)
            future.exception()
            raise
        finally:
            del self._pending[slot]
