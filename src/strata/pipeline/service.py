"""Orchestrate the read pipeline and publish complete, revalidated receipts."""

from collections.abc import Sequence
from contextlib import AsyncExitStack
from time import monotonic
from typing import Literal

from strata.adapters.atlasrag_adapter import AtlasRagAdapter
from strata.auth import ReadContext, StrataAuthenticator
from strata.config import StrataConfig
from strata.models import (
    ObservationDependency,
    ProbeDesignConstraintsRequest,
    ProbeDesignConstraintsResponse,
    ProbeExecution,
    QueryDesignContextRequest,
    QueryDesignContextResponse,
    QueryExecution,
    QueryMetrics,
    RankedParentEvidence,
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
    load_probe_map,
    probe_design_constraints_with_receipt,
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
        return await probe_design_constraints_with_receipt(
            self.adapter,
            self._authenticator,
            self.config.target,
            self._probe_map,
            authorization_header,
            request,
            publication=publication,
        )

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
        commit = self.config.target.commit_sha
        try:
            request = QueryDesignContextRequest.model_validate(request)
            principal = await self._authenticator.authenticate(authorization_header)
            ctx = await self.adapter.open_read_context(
                principal,
                self._authenticator.resolve_scope(principal),
                self.config.target,
            )
            route = await route_query(request, self.config, llm_client=self._llm_router)
            deps: set[ObservationDependency] = set()
            outcome = await self._evaluate(ctx, request, route, deps)
            missing = None
            if outcome.status is StrataStatus.INSUFFICIENT_EVIDENCE:
                missing = _MISSING_DECISION
            elif outcome.status is StrataStatus.EXPIRED_OR_DRAFT_ONLY:
                missing = _EXPIRED_DECISION
            receipt = QueryExecution(
                response=QueryDesignContextResponse(
                    status=outcome.status,
                    target_commit=commit,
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
                stamp=ctx.stamp(
                    request_mode=request.mode,
                    display_policy="history" if request.mode == "history" else "active",
                ),
            )
            await self.adapter.revalidate_before_publication(
                ctx,
                dependencies=receipt.dependencies,
                publication=publication,
            )
            metrics = receipt.response.metrics.model_copy(
                update={"latency_ms": int((monotonic() - started) * 1000)}
            )
            return receipt.model_copy(
                update={
                    "response": receipt.response.model_copy(update={"metrics": metrics})
                }
            )
        except Exception:  # noqa: BLE001 - the tool boundary returns only a safe status on failure.
            return QueryExecution(
                response=QueryDesignContextResponse(
                    status=StrataStatus.AUTH_OR_SERVICE_ERROR,
                    target_commit=commit,
                    metrics=QueryMetrics(),
                ),
                dependencies=(),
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
