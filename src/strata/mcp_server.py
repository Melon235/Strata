"""Two read-only Strata tools over MCP 2.x Streamable HTTP."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Any

import uvicorn
from atlasrag.domain.mcp import McpScopeDeniedError
from atlasrag.mcp.auth import McpAuthenticationError
from atlasrag.providers.embedding.qwen import QwenEmbeddingProvider
from atlasrag.providers.index.milvus import MilvusIndexProvider
from atlasrag.providers.reranker.bge import BgeRerankerProvider
from atlasrag.repositories.postgres.pool import PostgresPool
from atlasrag.runtime.cache_freshness import CacheFreshnessBarrier
from mcp.server.context import (
    CallNext,
    HandlerResult,
    ServerMiddleware,
    ServerRequestContext,
)
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp.types import INTERNAL_ERROR, INVALID_PARAMS, ToolAnnotations
from pydantic import ValidationError
from pymilvus import MilvusClient  # type: ignore[import-untyped]
from redis.asyncio import Redis
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from strata.adapters.atlasrag_adapter import AtlasRagAdapter
from strata.cache import (
    RedisStrataEvidenceCache,
    StrataCacheFreshnessOwner,
    freshness_redis_provider,
)
from strata.config import StrataConfig, load_strata_config
from strata.ingestion.ingest_snapshot import ingestion_runtime
from strata.models import (
    FrozenModel,
    ProbeDesignConstraintsRequest,
    ProbeDesignConstraintsResponse,
    ProbeExecution,
    QueryDesignContextRequest,
    QueryDesignContextResponse,
    QueryExecution,
    QueryMode,
    StrataStatus,
)
from strata.pipeline.service import DeliveryGrant, StrataService, update_query_latency

_PROBE = "probe_design_constraints"
_QUERY = "query_design_context"
_REQUESTS: dict[str, type[FrozenModel]] = {
    _PROBE: ProbeDesignConstraintsRequest,
    _QUERY: QueryDesignContextRequest,
}
_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_SECURITY_HEADERS = (
    (b"cache-control", b"no-store"),
    (b"x-content-type-options", b"nosniff"),
)
_SECURITY_NAMES = frozenset(name for name, _ in _SECURITY_HEADERS)
_LOG = logging.getLogger(__name__)


@dataclass
class _DeliverySlot:
    authorization: str = field(repr=False)
    started: float
    request_id: str | int | None = None
    execution: ProbeExecution | QueryExecution | None = None
    grant: DeliveryGrant | None = None


_delivery_slot: ContextVar[_DeliverySlot] = ContextVar("strata_delivery_slot")


class _StrictToolArgsMiddleware(ServerMiddleware["StrataService"]):
    async def __call__(
        self, ctx: ServerRequestContext[StrataService, Any], call_next: CallNext
    ) -> HandlerResult:
        if ctx.method == "tools/call":
            slot = _delivery_slot.get()
            slot.request_id = ctx.request_id
            params = ctx.params or {}
            name = params.get("name")
            model = _REQUESTS.get(name) if isinstance(name, str) else None
            if model is not None:
                try:
                    model.model_validate(params.get("arguments", {}))
                except ValidationError:
                    raise MCPError(
                        code=INVALID_PARAMS, message="Invalid tool arguments"
                    ) from None
        return await call_next(ctx)


class _BufferedResponse:
    def __init__(self, limit: int) -> None:
        self._limit = limit
        self.start: Message | None = None
        self.body = bytearray()
        self.complete = False
        self.overflow = False

    async def capture(self, message: Message) -> None:
        if message["type"] == "http.response.start" and self.start is None:
            self.start = message
        elif message["type"] == "http.response.body" and not self.overflow:
            block = message.get("body", b"")
            if len(self.body) + len(block) > self._limit:
                self.overflow = True
                self.body.clear()
            else:
                self.body.extend(block)
                self.complete = not message.get("more_body", False)


class StrataMcpAsgiApp:
    def __init__(
        self,
        inner_app: ASGIApp,
        config: StrataConfig,
        get_service: Callable[[], StrataService],
    ) -> None:
        self._inner_app = inner_app
        self._config = config
        self._get_service = get_service

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._inner_app(scope, receive, send)
            return
        if scope["type"] != "http":
            await self._inner_app(scope, receive, send)
            return
        if scope["path"] == "/healthz" and scope["method"] == "GET":
            await self._send_json(send, 200, {"status": "ok", "service": "strata-mcp"})
            return
        if scope["path"] != self._config.mcp_mount_path:
            await self._send_json(send, 404, {"error": "Not found"})
            return

        service = self._get_service()
        auth_headers = [
            value.decode("latin1")
            for name, value in scope.get("headers", ())
            if name.lower() == b"authorization"
        ]
        try:
            if len(auth_headers) != 1:
                raise McpAuthenticationError
            principal = await service.authenticator.authenticate(auth_headers[0])
            service.authenticator.resolve_scope(principal)
        except (McpAuthenticationError, McpScopeDeniedError):
            await self._send_json(
                send,
                401,
                {"error": "Authentication required"},
                ((b"www-authenticate", b"Bearer"),),
            )
            return

        slot = _DeliverySlot(authorization=auth_headers[0], started=monotonic())
        buffered = _BufferedResponse(self._config.mcp_max_response_bytes)
        token = _delivery_slot.set(slot)
        try:
            await self._inner_app(scope, receive, buffered.capture)
        finally:
            _delivery_slot.reset(token)

        start = buffered.start
        if buffered.overflow or start is None or not buffered.complete:
            await self._send_json(
                send,
                500,
                {
                    "jsonrpc": "2.0",
                    "id": slot.request_id,
                    "error": {
                        "code": INTERNAL_ERROR,
                        "message": "MCP response unavailable",
                    },
                },
            )
            return
        execution = slot.execution
        body = bytes(buffered.body)
        if (
            start["status"] != 200
            or execution is None
            or (
                execution.response.status == StrataStatus.AUTH_OR_SERVICE_ERROR
                and slot.grant is None
            )
        ):
            await self._send(send, start, body)
            return

        grant = slot.grant
        if grant is not None:
            async with AsyncExitStack() as publication:
                try:
                    await service.finish_delivery(grant, publication)
                except Exception:  # noqa: BLE001 - discard unreleased evidence on gate failure.
                    _LOG.debug("MCP delivery revalidation failed")
                else:
                    await self._send(send, start, body)
                    return

        safe = (
            service.probe_error()
            if isinstance(execution, ProbeExecution)
            else service.query_error()
        )
        await self._send_json(
            send,
            200,
            {
                "jsonrpc": "2.0",
                "id": slot.request_id,
                "result": {
                    "content": [
                        {"type": "text", "text": safe.response.model_dump_json()}
                    ],
                    "structuredContent": safe.response.model_dump(mode="json"),
                    "isError": False,
                },
            },
        )

    async def _send_json(
        self,
        send: Send,
        status: int,
        payload: dict[str, Any],
        headers: tuple[tuple[bytes, bytes], ...] = (),
    ) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode()
        await self._send(
            send,
            {
                "type": "http.response.start",
                "status": status,
                "headers": (
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    *headers,
                ),
            },
            body,
        )

    async def _send(self, send: Send, start: Message, body: bytes) -> None:
        headers = [
            (name, value)
            for name, value in start.get("headers", ())
            if name.lower() not in _SECURITY_NAMES
        ]
        headers.extend(_SECURITY_HEADERS)
        try:
            async with asyncio.timeout(self._config.mcp_send_timeout_sec):
                await send({**start, "headers": headers})
                await send({"type": "http.response.body", "body": body})
        except (TimeoutError, OSError):
            # The transport may have already accepted the headers.
            return


@asynccontextmanager
async def open_runtime_adapter(
    config: StrataConfig, *, retrieval: bool = True
) -> AsyncIterator[AtlasRagAdapter]:
    root = Path("data/snapshots/materialized").resolve()
    runtime = ingestion_runtime(
        root, config.postgres_dsn, config.milvus_uri, device=config.embedding_device
    )
    async with AsyncExitStack() as resources:
        pool = PostgresPool(
            config.postgres_dsn, max_size=runtime.runtime.postgres_pool_max_size
        )
        resources.push_async_callback(pool.close)
        await pool.open()
        client = await asyncio.to_thread(
            MilvusClient, uri=config.milvus_uri, timeout=10
        )
        index = MilvusIndexProvider(
            client, embedding_dimension=runtime.part_i.embedding_dimension
        )
        resources.push_async_callback(index.close)
        embedding = QwenEmbeddingProvider(device=config.embedding_device)
        await embedding.initialize(allow_download=False)
        reranker = None
        if retrieval:
            reranker = BgeRerankerProvider(device=config.reranker_device)
            await reranker.initialize(allow_download=False)
        adapter = AtlasRagAdapter(
            postgres_dsn=config.postgres_dsn,
            pool=pool,
            index=index,
            embedding=embedding,
            reranker=reranker,
            runtime=runtime,
            materialized_root=root,
        )
        await adapter.initialize()
        await index.initialize()
        yield adapter


@asynccontextmanager
async def _open_service(config: StrataConfig) -> AsyncIterator[StrataService]:
    async with AsyncExitStack() as resources:
        adapter = await resources.enter_async_context(open_runtime_adapter(config))
        cache = None
        owner = None
        if config.evidence_cache_enabled:
            redis = Redis.from_url(config.redis_url, decode_responses=False)
            resources.push_async_callback(redis.aclose)
            timeout = config.cache_redis_timeout_sec
            cache = RedisStrataEvidenceCache(redis, timeout_sec=timeout)
            barrier = CacheFreshnessBarrier(
                redis=freshness_redis_provider(redis, timeout_sec=timeout),
                uow_factory=adapter._uow,
                retry_interval_seconds=config.cache_recovery_interval_sec,
            )
            owner = StrataCacheFreshnessOwner(
                cache,
                barrier,
                recovery_interval_sec=config.cache_recovery_interval_sec,
                redis_timeout_sec=timeout,
            )
            await owner.initialize()
        yield StrataService(config, adapter, cache_store=cache, freshness_owner=owner)


def create_mcp_app(
    config: StrataConfig,
    *,
    runtime_factory: Callable[
        [StrataConfig], AbstractAsyncContextManager[StrataService]
    ] = _open_service,
) -> StrataMcpAsgiApp:
    active: StrataService | None = None

    @asynccontextmanager
    async def runtime_lifespan(
        _: MCPServer[StrataService],
    ) -> AsyncIterator[StrataService]:
        nonlocal active
        async with runtime_factory(config) as service:
            active = service
            try:
                yield service
            finally:
                active = None

    def get_service() -> StrataService:
        if active is None:
            raise RuntimeError("Strata lifespan is not running")
        return active

    server = MCPServer[StrataService](
        name="strata-mcp",
        lifespan=runtime_lifespan,
        middleware=[_StrictToolArgsMiddleware()],
    )

    @server.tool(name=_PROBE, annotations=_READ_ONLY, structured_output=True)
    async def probe(file_paths: tuple[str, ...]) -> ProbeDesignConstraintsResponse:
        """Find current design constraints for the provided repository paths."""
        slot = _delivery_slot.get()
        (
            slot.execution,
            slot.grant,
        ) = await get_service().probe_design_constraints_for_delivery(
            slot.authorization, ProbeDesignConstraintsRequest(file_paths=file_paths)
        )
        return slot.execution.response

    @server.tool(name=_QUERY, annotations=_READ_ONLY, structured_output=True)
    async def query(
        decision_question: str,
        symbols: tuple[str, ...] = (),
        file_paths: tuple[str, ...] = (),
        mode: QueryMode = "auto",
    ) -> QueryDesignContextResponse:
        """Retrieve bounded, cited evidence for one design decision."""
        slot = _delivery_slot.get()
        execution, grant = await get_service().query_design_context_for_delivery(
            slot.authorization,
            QueryDesignContextRequest(
                decision_question=decision_question,
                symbols=symbols,
                file_paths=file_paths,
                mode=mode,
            ),
        )
        execution = update_query_latency(execution, slot.started)
        slot.execution, slot.grant = execution, grant
        return execution.response

    inner = server.streamable_http_app(
        streamable_http_path=config.mcp_mount_path,
        json_response=True,
        stateless_http=True,
        max_request_body_size=config.mcp_max_request_bytes,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(config.mcp_allowed_hosts),
            allowed_origins=list(config.mcp_allowed_origins),
        ),
    )
    return StrataMcpAsgiApp(inner, config, get_service)


def main() -> None:
    config = load_strata_config()
    uvicorn.run(
        create_mcp_app(config),
        host=config.mcp_host,
        port=config.mcp_port,
        lifespan="on",
        proxy_headers=False,
        ws="none",
    )


if __name__ == "__main__":
    main()
