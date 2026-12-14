"""Read-only Personal MCP tools shared by stdio and loopback HTTP."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.context import (
    CallNext,
    HandlerResult,
    ServerMiddleware,
    ServerRequestContext,
)
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp.types import INTERNAL_ERROR, INVALID_PARAMS, ToolAnnotations
from pydantic import ValidationError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from strata.config import StrataConfig
from strata.models import (
    FrozenModel,
    Mode,
    ProbeDesignConstraintsRequest,
    ProbeDesignConstraintsResponse,
    QueryDesignContextRequest,
    QueryDesignContextResponse,
    StrataStatus,
)
from strata.runtime import PersonalRuntime, resource_stack

_LOG = logging.getLogger(__name__)
_REQUESTS: dict[str, type[FrozenModel]] = {
    "probe_design_constraints": ProbeDesignConstraintsRequest,
    "query_design_context": QueryDesignContextRequest,
}
_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_RESPONSE_HEADERS = [
    (b"cache-control", b"no-store"),
    (b"x-content-type-options", b"nosniff"),
]


class _StrictToolArgsMiddleware(ServerMiddleware[PersonalRuntime]):
    async def __call__(
        self, ctx: ServerRequestContext[PersonalRuntime, Any], call_next: CallNext
    ) -> HandlerResult:
        if ctx.method == "tools/call":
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


def create_server(
    config: StrataConfig, *, eager: bool = False
) -> MCPServer[PersonalRuntime]:
    @asynccontextmanager
    async def lifespan(_: MCPServer[PersonalRuntime]) -> AsyncIterator[PersonalRuntime]:
        try:
            async with resource_stack() as resources:
                runtime = PersonalRuntime(config, resources)
                if eager:
                    await runtime.query()
                yield runtime
        finally:
            # Drain buffered provider prints before the SDK restores stdio fd 1.
            sys.stdout.flush()

    server = MCPServer[PersonalRuntime](
        "strata-personal",
        lifespan=lifespan,
        middleware=[_StrictToolArgsMiddleware()],
    )

    @server.tool(annotations=_READ_ONLY, structured_output=True)
    async def probe_design_constraints(
        file_paths: tuple[str, ...],
        ctx: Context[PersonalRuntime, Any],
    ) -> ProbeDesignConstraintsResponse:
        """Find current design constraints for the supplied repository paths."""
        try:
            from strata.pipeline.probe import probe

            request = ProbeDesignConstraintsRequest(file_paths=file_paths)
            return await probe(
                await ctx.request_context.lifespan_context.postgres(),
                request,
                config.probe_map_path,
            )
        except Exception as exc:  # noqa: BLE001 - stable public failure response.
            _LOG.warning("Personal probe failed (%s)", type(exc).__name__)
            return ProbeDesignConstraintsResponse(status=StrataStatus.SERVICE_ERROR)

    @server.tool(annotations=_READ_ONLY, structured_output=True)
    async def query_design_context(
        decision_question: str,
        ctx: Context[PersonalRuntime, Any],
        file_paths: tuple[str, ...] = (),
        symbols: tuple[str, ...] = (),
        mode: Mode = "auto",
        include_alternatives: bool | None = None,
        token_budget: int | None = None,
    ) -> QueryDesignContextResponse:
        """Retrieve intact, cited parent sections for one concrete design decision."""
        try:
            from strata.pipeline.service import query

            request = QueryDesignContextRequest(
                decision_question=decision_question,
                file_paths=file_paths,
                symbols=symbols,
                mode=mode,
                include_alternatives=include_alternatives,
                token_budget=token_budget,
            )
            return await query(
                await ctx.request_context.lifespan_context.query(),
                request,
                threshold=config.rerank_min_score,
                include_alternatives=config.include_alternatives
                if include_alternatives is None
                else include_alternatives,
                token_budget=config.token_budget
                if token_budget is None
                else token_budget,
            )
        except Exception as exc:  # noqa: BLE001 - stable public failure response.
            _LOG.warning(
                "Personal query initialization failed (%s)", type(exc).__name__
            )
            return QueryDesignContextResponse(status=StrataStatus.SERVICE_ERROR)

    return server


def _encoded(payload: Mapping[str, object]) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode()


async def _send_json(send: Send, status: int, content: bytes) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                *_RESPONSE_HEADERS,
                (b"content-type", b"application/json"),
                (b"content-length", str(len(content)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": content})


def _overflow_response(request_body: bytearray, limit: int) -> bytes:
    request_id: int | str | None = None
    try:
        request = json.loads(request_body)
        if isinstance(request, dict) and type(request.get("id")) in (int, str):
            request_id = request["id"]
    except (ValueError, RecursionError):
        pass
    payload: dict[str, object] = {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": INTERNAL_ERROR, "message": "MCP response unavailable"},
    }
    encoded = _encoded(payload)
    if len(encoded) > limit:
        payload["id"] = None
        return _encoded(payload)
    return encoded


class PersonalHttpApp:
    def __init__(self, inner: ASGIApp, config: StrataConfig) -> None:
        self.inner = inner
        self.config = config

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.inner(scope, receive, send)
            return
        if scope["path"] == "/healthz" and scope["method"] == "GET":
            await _send_json(send, 200, b'{"status":"ok","service":"strata-personal"}')
            return
        if scope["path"] != self.config.mcp_mount_path:
            await _send_json(send, 404, b'{"error":"Not found"}')
            return

        start: Message | None = None
        request_body, response_body = bytearray(), bytearray()
        request_overflow = response_overflow = complete = False

        async def read() -> Message:
            nonlocal request_overflow
            message = await receive()
            if message["type"] == "http.request" and not request_overflow:
                data = message.get("body", b"")
                if len(request_body) + len(data) > self.config.mcp_max_request_bytes:
                    request_overflow = True
                    request_body.clear()
                else:
                    request_body.extend(data)
            return message

        async def buffer(message: Message) -> None:
            nonlocal start, response_overflow, complete
            if message["type"] == "http.response.start":
                start = message
            if message["type"] == "http.response.body" and not response_overflow:
                data = message.get("body", b"")
                if len(response_body) + len(data) > self.config.mcp_max_response_bytes:
                    response_overflow = True
                    response_body.clear()
                else:
                    response_body.extend(data)
                    complete = not message.get("more_body", False)

        await self.inner(scope, read, buffer)
        if response_overflow or start is None or not complete:
            await _send_json(
                send,
                500,
                _overflow_response(request_body, self.config.mcp_max_response_bytes),
            )
            return
        headers = [
            (k, v)
            for k, v in start.get("headers", ())
            if k.lower() not in dict(_RESPONSE_HEADERS)
        ]
        await send({**start, "headers": [*headers, *_RESPONSE_HEADERS]})
        await send({"type": "http.response.body", "body": bytes(response_body)})


def create_http_app(config: StrataConfig, *, eager: bool = True) -> PersonalHttpApp:
    server = create_server(config, eager=eager)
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
    return PersonalHttpApp(inner, config)
