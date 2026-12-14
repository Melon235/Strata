"""Orchestrate the read pipeline and publish complete, revalidated receipts."""

from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from time import monotonic
from typing import Literal, TypeVar

from atlasrag.mcp.revalidation import McpEpochRevokedError

from strata.adapters.atlasrag_adapter import AtlasRagAdapter
from strata.auth import ReadContext, StrataAuthenticator
from strata.cache import (
    CACHE_IO_ERRORS,
    StrataCacheFreshnessOwner,
    StrataEvidenceCacheStore,
    StrataSingleFlight,
    probe_cache_key,
    query_cache_key,
    read_write_fence,
)
from strata.config import StrataConfig
from strata.models import (
    FrozenModel,
    ObservationDependency,
    ProbeDesignConstraintsRequest,
    ProbeDesignConstraintsResponse,
    ProbeExecution,
    QueryDesignContextRequest,
    QueryDesignContextResponse,
    QueryExecution,
    QueryMetrics,
    RankedParentEvidence,
    ReadContextStamp,
    SectionRole,
    StrataStatus,
    is_active_kep,
    unique_dependencies,
)
from strata.pipeline.budget import (
    QwenLocalTokenCounter,
    TokenCounter,
    assemble_atomic_budget,
    merge_and_rank_parents,
    select_parent_refs,
)
from strata.pipeline.probe import (
    ProbeMap,
    compute_probe_receipt,
    load_probe_map,
)
from strata.pipeline.router import LlmRouterClient, RouteDecision, route_query
from strata.pipeline.verifier import (
    LlmVerifierClient,
    VerificationResult,
    VerifierUnavailableError,
    verify_parents,
)

_MISSING_DECISION = "No sufficient design evidence for the requested decision."
_EXPIRED_DECISION = "No current design evidence for the requested decision."


_ExecutionT = TypeVar("_ExecutionT", ProbeExecution, QueryExecution)


class DeliveryGrant(FrozenModel):
    ctx: ReadContext
    dependencies: tuple[ObservationDependency, ...]
    expected_fence: str | None


async def finalize_delivery(
    adapter: AtlasRagAdapter,
    authenticator: StrataAuthenticator,
    cache_store: StrataEvidenceCacheStore | None,
    grant: DeliveryGrant,
    *,
    publication: AsyncExitStack,
    redis_timeout_sec: float,
) -> None:
    await adapter.revalidate_before_publication(
        grant.ctx, dependencies=grant.dependencies, publication=publication
    )
    if grant.expected_fence is not None:
        if cache_store is None:
            raise McpEpochRevokedError
        try:
            live = await read_write_fence(cache_store, redis_timeout_sec)
        except Exception as exc:
            raise McpEpochRevokedError from exc
        if live != grant.expected_fence:
            raise McpEpochRevokedError
    authenticator.require_not_expired(grant.ctx.principal)


def _matches_receipt(
    receipt: ProbeExecution | QueryExecution, ctx: ReadContext, stamp: ReadContextStamp
) -> bool:
    if (
        receipt.stamp != stamp
        or receipt.response.target_commit != ctx.target.commit_sha
    ):
        return False
    dependencies = {dep.doc_id for dep in receipt.dependencies}
    if isinstance(receipt, ProbeExecution):
        return all(item.kep_id in dependencies for item in receipt.response.constraints)
    return all(
        item.doc_id in dependencies
        and (stamp.display_policy == "history" or item.is_current_at_target)
        for item in receipt.response.evidences
    )


def update_query_latency(receipt: QueryExecution, started: float) -> QueryExecution:
    if receipt.response.status is StrataStatus.AUTH_OR_SERVICE_ERROR:
        return receipt
    metrics = receipt.response.metrics.model_copy(
        update={"latency_ms": int((monotonic() - started) * 1000)}
    )
    return receipt.model_copy(
        update={"response": receipt.response.model_copy(update={"metrics": metrics})}
    )


class StrataService:
    def __init__(
        self,
        config: StrataConfig,
        adapter: AtlasRagAdapter,
        *,
        authenticator: StrataAuthenticator | None = None,
        probe_map: ProbeMap | None = None,
        token_counter: TokenCounter | None = None,
        llm_router: LlmRouterClient | None = None,
        llm_verifier: LlmVerifierClient | None = None,
        cache_store: StrataEvidenceCacheStore | None = None,
        freshness_owner: StrataCacheFreshnessOwner | None = None,
    ) -> None:
        self.config = StrataConfig.model_validate(config)
        self.adapter = adapter
        self._authenticator = authenticator or StrataAuthenticator(config)
        self._probe_map = (
            probe_map
            if probe_map is not None
            else load_probe_map(config.probe_map_path)
        )
        self._token_counter = token_counter or QwenLocalTokenCounter()
        self._llm_router = llm_router
        self._llm_verifier = llm_verifier
        self.cache_store = cache_store
        self._freshness_owner = freshness_owner
        self._single_flight = StrataSingleFlight()

    @property
    def authenticator(self) -> StrataAuthenticator:
        return self._authenticator

    def probe_error(self) -> ProbeExecution:
        return ProbeExecution(
            response=ProbeDesignConstraintsResponse(
                status="AUTH_OR_SERVICE_ERROR",
                target_commit=self.config.target.commit_sha,
            ),
            dependencies=(),
        )

    def query_error(self) -> QueryExecution:
        return QueryExecution(
            response=QueryDesignContextResponse(
                status=StrataStatus.AUTH_OR_SERVICE_ERROR,
                target_commit=self.config.target.commit_sha,
                metrics=QueryMetrics(),
            ),
            dependencies=(),
        )

    async def _open_read_context(self, authorization_header: str | None) -> ReadContext:
        principal = await self._authenticator.authenticate(authorization_header)
        return await self.adapter.open_read_context(
            principal, self._authenticator.resolve_scope(principal), self.config.target
        )

    async def finish_delivery(
        self, grant: DeliveryGrant, publication: AsyncExitStack
    ) -> None:
        await finalize_delivery(
            self.adapter,
            self._authenticator,
            self.cache_store,
            grant,
            publication=publication,
            redis_timeout_sec=self.config.cache_redis_timeout_sec,
        )

    async def _deliver_direct(
        self, grant: DeliveryGrant, publication: AsyncExitStack | None
    ) -> None:
        if publication is None:
            async with AsyncExitStack() as owned:
                await self.finish_delivery(grant, owned)
        else:
            await self.finish_delivery(grant, publication)

    async def probe_design_constraints(
        self,
        authorization_header: str | None,
        request: ProbeDesignConstraintsRequest,
        *,
        publication: AsyncExitStack | None = None,
    ) -> ProbeDesignConstraintsResponse:
        return (
            await self.probe_design_constraints_with_receipt(
                authorization_header,
                request,
                publication=publication,
            )
        ).response

    async def probe_design_constraints_with_receipt(
        self,
        authorization_header: str | None,
        request: ProbeDesignConstraintsRequest,
        *,
        publication: AsyncExitStack | None = None,
    ) -> ProbeExecution:
        receipt, grant = await self.probe_design_constraints_for_delivery(
            authorization_header, request
        )
        if grant is not None:
            try:
                await self._deliver_direct(grant, publication)
                self._authenticator.require_not_expired(grant.ctx.principal)
            except Exception:  # noqa: BLE001 - tool boundary.
                return self.probe_error()
        return receipt

    async def probe_design_constraints_for_delivery(
        self, authorization_header: str | None, request: ProbeDesignConstraintsRequest
    ) -> tuple[ProbeExecution, DeliveryGrant | None]:
        try:
            request = ProbeDesignConstraintsRequest.model_validate(request)
            ctx = await self._open_read_context(authorization_header)

            async def compute() -> ProbeExecution:
                return await compute_probe_receipt(
                    self.adapter, ctx, self._probe_map, request
                )

            store = self.cache_store
            if store is None:
                receipt = await compute()
                return receipt, DeliveryGrant(
                    ctx=ctx, dependencies=receipt.dependencies, expected_fence=None
                )
            receipt, grant, _ = await self._cached_receipt(
                ctx,
                ctx.stamp(),
                lambda: probe_cache_key(ctx, self.adapter, self._probe_map, request),
                compute,
                store.get_probe,
                store.put_probe,
            )
            return receipt, grant
        except Exception:  # noqa: BLE001 - tool boundary.
            return self.probe_error(), None

    async def query_design_context(
        self,
        authorization_header: str | None,
        request: QueryDesignContextRequest,
        *,
        publication: AsyncExitStack | None = None,
    ) -> QueryDesignContextResponse:
        return (
            await self.query_design_context_with_receipt(
                authorization_header,
                request,
                publication=publication,
            )
        ).response

    async def query_design_context_with_receipt(
        self,
        authorization_header: str | None,
        request: QueryDesignContextRequest,
        *,
        publication: AsyncExitStack | None = None,
    ) -> QueryExecution:
        started = monotonic()
        receipt, grant = await self.query_design_context_for_delivery(
            authorization_header, request
        )
        if grant is not None:
            try:
                await self._deliver_direct(grant, publication)
                self._authenticator.require_not_expired(grant.ctx.principal)
            except Exception:  # noqa: BLE001 - tool boundary.
                return self.query_error()
        return update_query_latency(receipt, started)

    async def query_design_context_for_delivery(
        self, authorization_header: str | None, request: QueryDesignContextRequest
    ) -> tuple[QueryExecution, DeliveryGrant | None]:
        try:
            request = QueryDesignContextRequest.model_validate(request)
            ctx = await self._open_read_context(authorization_header)
            route = await route_query(request, self.config, llm_client=self._llm_router)
            stamp = ctx.stamp(
                request_mode=request.mode,
                display_policy="history" if request.mode == "history" else "active",
            )

            async def compute() -> QueryExecution:
                return await self._compute_query_receipt(ctx, request, route, stamp)

            store = self.cache_store
            if store is None:
                receipt = await compute()
                return receipt, DeliveryGrant(
                    ctx=ctx, dependencies=receipt.dependencies, expected_fence=None
                )
            receipt, grant, computed_here = await self._cached_receipt(
                ctx,
                stamp,
                lambda: query_cache_key(ctx, self.adapter, self.config, request, route),
                compute,
                store.get_query,
                store.put_query,
            )
            metrics = QueryMetrics(
                router_used=route.router_used,
                router_tokens=route.router_tokens,
                verifier_tokens=receipt.response.metrics.verifier_tokens
                if computed_here
                else 0,
            )
            return receipt.model_copy(
                update={
                    "response": receipt.response.model_copy(update={"metrics": metrics})
                }
            ), grant
        except Exception:  # noqa: BLE001 - tool boundary.
            return self.query_error(), None

    async def _compute_query_receipt(
        self,
        ctx: ReadContext,
        request: QueryDesignContextRequest,
        route: RouteDecision,
        stamp: ReadContextStamp,
    ) -> QueryExecution:
        deps: set[ObservationDependency] = set()
        outcome = await self._evaluate(ctx, request, route, deps)
        missing = None
        if outcome.status is StrataStatus.INSUFFICIENT_EVIDENCE:
            missing = _MISSING_DECISION
        elif outcome.status is StrataStatus.EXPIRED_OR_DRAFT_ONLY:
            missing = _EXPIRED_DECISION
        return QueryExecution(
            response=QueryDesignContextResponse(
                status=outcome.status,
                target_commit=ctx.target.commit_sha,
                evidences=outcome.evidences,
                conflict_summary=outcome.conflict_summary,
                missing_decision=missing,
                metrics=QueryMetrics(
                    router_used=route.router_used,
                    router_tokens=route.router_tokens,
                    verifier_tokens=outcome.verifier_tokens,
                ),
            ),
            dependencies=unique_dependencies(deps),
            stamp=stamp,
        )

    async def _cached_receipt(
        self,
        ctx: ReadContext,
        stamp: ReadContextStamp,
        cache_key: Callable[[], str],
        compute: Callable[[], Awaitable[_ExecutionT]],
        get: Callable[[str, str], Awaitable[_ExecutionT | None]],
        put: Callable[[str, str, _ExecutionT, int], Awaitable[bool]],
    ) -> tuple[_ExecutionT, DeliveryGrant, bool]:
        owner = self._freshness_owner
        store = self.cache_store
        fence = None
        if (
            self.config.evidence_cache_enabled
            and owner is not None
            and store is not None
        ):
            fence = await owner.current_fence()
            if fence is not None:
                key = cache_key()
                try:
                    cached = await get(key, fence)
                except CACHE_IO_ERRORS:
                    await owner.mark_bypassed()
                else:
                    if cached is not None and _matches_receipt(cached, ctx, stamp):
                        return (
                            cached.model_copy(update={"cache_status": "HIT"}),
                            DeliveryGrant(
                                ctx=ctx,
                                dependencies=cached.dependencies,
                                expected_fence=fence,
                            ),
                            False,
                        )
                    return await self._compute_and_cache(
                        ctx, key, fence, compute, put, store, owner
                    )
        receipt = await compute()
        return (
            receipt,
            DeliveryGrant(
                ctx=ctx, dependencies=receipt.dependencies, expected_fence=None
            ),
            True,
        )

    async def _compute_and_cache(
        self,
        ctx: ReadContext,
        key: str,
        fence: str,
        compute: Callable[[], Awaitable[_ExecutionT]],
        put: Callable[[str, str, _ExecutionT, int], Awaitable[bool]],
        store: StrataEvidenceCacheStore,
        owner: StrataCacheFreshnessOwner,
    ) -> tuple[_ExecutionT, DeliveryGrant, bool]:
        async def leader() -> tuple[_ExecutionT, bool]:
            receipt = await compute()
            redis_io_failed = False
            wrote_here = False
            async with AsyncExitStack() as write_gate:
                await self.adapter.revalidate_before_publication(
                    ctx, dependencies=receipt.dependencies, publication=write_gate
                )
                try:
                    live = await read_write_fence(
                        store, self.config.cache_redis_timeout_sec
                    )
                    if live != fence:
                        raise McpEpochRevokedError
                    if not await put(
                        key, fence, receipt, self.config.evidence_cache_ttl_sec
                    ):
                        raise McpEpochRevokedError
                    wrote_here = True
                except CACHE_IO_ERRORS:
                    redis_io_failed = True
            if redis_io_failed:
                await owner.mark_bypassed()
            return receipt, wrote_here

        receipt, wrote_here, computed_here = await self._single_flight.run(
            key, fence, leader
        )
        return (
            receipt.model_copy(
                update={"cache_status": "MISS" if wrote_here else "BYPASSED"}
            ),
            DeliveryGrant(
                ctx=ctx,
                dependencies=receipt.dependencies,
                expected_fence=fence if wrote_here else None,
            ),
            computed_here,
        )

    async def _evaluate(
        self,
        ctx: ReadContext,
        request: QueryDesignContextRequest,
        route: RouteDecision,
        deps: set[ObservationDependency],
    ) -> VerificationResult:
        history = request.mode == "history"
        roles: tuple[SectionRole, ...] = (
            ("normative", "rejected_alternatives")
            if self.config.include_alternatives
            else ("normative",)
        )
        children = await self.adapter.search_children(
            ctx,
            question=request.decision_question,
            queries=route.rewritten_queries,
            symbols=request.symbols,
            roles=roles,
        )
        deps.update(children.reference_dependencies)
        loaded = await self.adapter.fetch_parents(
            ctx,
            select_parent_refs(
                children.children, min_score=self.config.rerank_min_score
            ),
            allowed_roles=roles,
            recall_reason="direct_match",
        )
        direct = loaded.parents
        deps.update(loaded.reference_dependencies)
        deps.update(parent.dependency for parent in direct)
        if not direct:
            return VerificationResult(status=StrataStatus.INSUFFICIENT_EVIDENCE)

        if history:
            eligible = list(direct)
        else:
            eligible = [
                parent
                for parent in direct
                if is_active_kep(
                    kep_status=parent.item.kep_status,
                    latest_milestone=parent.item.latest_milestone,
                    target_version=ctx.target.version,
                    is_superseded=parent.is_superseded,
                )
            ]
            eligible.extend(
                await self._expand(
                    ctx,
                    request,
                    route,
                    roles,
                    deps,
                    tuple(parent for parent in direct if parent.is_superseded),
                    relation="superseded_by",
                    active_only=True,
                )
            )
            if not eligible:
                return VerificationResult(status=StrataStatus.EXPIRED_OR_DRAFT_ONLY)
        if route.expand_1hop:
            eligible.extend(
                await self._expand(
                    ctx,
                    request,
                    route,
                    roles,
                    deps,
                    tuple(parent for parent in eligible if parent.authorized_see_also),
                    relation="see_also",
                    active_only=not history,
                )
            )

        budget = assemble_atomic_budget(
            merge_and_rank_parents(eligible),
            token_budget=self.config.token_budget,
            token_counter=self._token_counter,
        )
        if not budget.selected:
            return VerificationResult(status=StrataStatus.INSUFFICIENT_EVIDENCE)
        if history or not self.config.enable_llm_verifier:
            return VerificationResult(
                status=StrataStatus.OK, evidences=tuple(p.item for p in budget.selected)
            )
        if self._llm_verifier is None:
            raise VerifierUnavailableError
        if not all(p.item.is_current_at_target for p in budget.selected):
            raise VerifierUnavailableError
        async with self.adapter.hold_verifier_gate(
            ctx, dependencies=unique_dependencies(deps)
        ):
            return await verify_parents(
                self._llm_verifier,
                decision_question=request.decision_question,
                parents=budget.selected,
                timeout_sec=self.config.llm_timeout_sec,
            )

    async def _expand(
        self,
        ctx: ReadContext,
        request: QueryDesignContextRequest,
        route: RouteDecision,
        roles: tuple[SectionRole, ...],
        deps: set[ObservationDependency],
        sources: Sequence[RankedParentEvidence],
        *,
        relation: Literal["see_also", "superseded_by"],
        active_only: bool,
    ) -> tuple[RankedParentEvidence, ...]:
        visited: set[str] = set()
        expanded: list[RankedParentEvidence] = []
        for parent in sources:
            dep = parent.dependency
            if dep.observation_id in visited:
                continue
            visited.add(dep.observation_id)
            related = await self.adapter.fetch_related(
                ctx,
                source_obs_ref=dep,
                relation=relation,
                question=request.decision_question,
                queries=route.rewritten_queries,
                symbols=request.symbols,
                roles=roles,
                rerank_min_score=self.config.rerank_min_score,
                active_only=active_only,
            )
            expanded.extend(related.parents)
            deps.update(related.dependencies)
            deps.update(item.dependency for item in related.parents)
        return tuple(expanded)
