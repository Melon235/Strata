"""Optional request rewriting with a deterministic fallback."""

import asyncio
from collections.abc import Mapping
from typing import Annotated, Literal, Protocol

from pydantic import Field, StrictBool

from strata.config import StrataConfig
from strata.models import FrozenModel, Nonblank, QueryDesignContextRequest


class _RoutePayload(FrozenModel):
    intent: Literal["active", "history"]
    rewritten_queries: Annotated[
        tuple[Annotated[Nonblank, Field(max_length=4096)], ...],
        Field(min_length=1, max_length=3),
    ]
    expand_1hop: StrictBool


class RouteDecision(_RoutePayload):
    router_used: bool = False
    router_tokens: Annotated[int, Field(ge=0)] = 0


class LlmRouterClient(Protocol):
    async def route(
        self,
        *,
        decision_question: str,
        symbols: tuple[str, ...],
        file_paths: tuple[str, ...],
        timeout_sec: float,
    ) -> tuple[Mapping[str, object], int]: ...


async def route_query(
    request: QueryDesignContextRequest,
    config: StrataConfig,
    *,
    llm_client: LlmRouterClient | None = None,
) -> RouteDecision:
    fallback = RouteDecision(
        intent="history" if request.mode == "history" else "active",
        rewritten_queries=(request.decision_question,),
        expand_1hop=True,
    )
    if not config.enable_llm_router or request.mode != "auto" or llm_client is None:
        return fallback
    try:
        payload, tokens = await asyncio.wait_for(
            llm_client.route(
                decision_question=request.decision_question,
                symbols=request.symbols,
                file_paths=request.file_paths,
                timeout_sec=config.llm_timeout_sec,
            ),
            timeout=config.llm_timeout_sec,
        )
        route = _RoutePayload.model_validate(payload)
        if type(tokens) is not int or tokens < 0:
            return fallback
        return RouteDecision(
            intent=route.intent,
            rewritten_queries=tuple(dict.fromkeys(route.rewritten_queries)),
            expand_1hop=route.expand_1hop,
            router_used=True,
            router_tokens=tokens,
        )
    except Exception:  # noqa: BLE001 - injected routers may fail with arbitrary client errors.
        return fallback
