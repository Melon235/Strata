"""Offline 4A, relation, budget, and optional verifier contracts."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from atlasrag.mcp.revalidation import McpEpochRevokedError
from test_probe_and_acl import (
    assert_empty_query_error,
    auth_snapshot,
    child,
    dependency,
    frozen_kep,
    header,
    memory_adapter,
    observation,
    provenance,
    service,
    settings,
)

from strata.adapters.atlasrag_adapter import _related_observations
from strata.models import (
    EvidenceItem,
    ParentRef,
    QueryDesignContextRequest,
    RankedParentEvidence,
    RelatedExpansionResult,
    SearchChildrenResult,
    StrataStatus,
    is_active_kep,
    parse_milestone_version,
)
from strata.pipeline.budget import (
    assemble_atomic_budget,
    merge_and_rank_parents,
    select_parent_refs,
)
from strata.pipeline.router import route_query
from strata.pipeline.verifier import (
    MAX_EXCERPT_CHARS,
    VerifierUnavailableError,
    validate_verifier_output,
)


def request(**fields):
    return QueryDesignContextRequest.model_validate(
        {"decision_question": "What decides the policy?"} | fields
    )


class Router:
    def __init__(self, outcome=None):
        if outcome is None:
            outcome = (
                {
                    "intent": "history",
                    "rewritten_queries": ["q1", "q1", "q2"],
                    "expand_1hop": False,
                },
                7,
            )
        self.route = AsyncMock(return_value=outcome)


def direct_adapter(obs, texts=("The policy permits retries.",), *, also=()):
    rows = tuple(provenance(obs, f"parent{n}", text) for n, text in enumerate(texts))
    adapter, _, calls = memory_adapter({"alice": auth_snapshot(obs, *also)}, rows)
    adapter.search_children = AsyncMock(
        return_value=SearchChildrenResult(
            children=tuple(
                child(
                    obs,
                    chunk_id=f"child{n}",
                    parent_id=f"parent{n}",
                    score=0.8 - n / 100,
                )
                for n, _ in enumerate(texts)
            )
        )
    )
    return adapter, calls


def ranked(obs, parent_id, text, *, score=0.75, reason="direct_match"):
    return RankedParentEvidence(
        ref=ParentRef(
            document_id=obs.physical_document_id,
            revision_id=obs.physical_revision_id,
            observation_id=obs.observation_id,
            parent_id=parent_id,
        ),
        dependency=dependency(obs),
        score=score,
        is_superseded=bool(obs.superseded_by),
        item=EvidenceItem(
            doc_id=obs.doc_id,
            repo=obs.repo,
            doc_commit_sha=obs.doc_commit_sha,
            file_path=obs.file_path,
            blob_sha=obs.blob_sha,
            section_path="Summary",
            section_role="normative",
            line_start=1,
            line_end=1,
            kep_status=obs.kep_status,
            stage=obs.stage,
            latest_milestone=obs.latest_milestone,
            recall_reason=reason,
            content=text,
            is_current_at_target=not obs.superseded_by,
        ),
    )


@pytest.mark.asyncio
async def test_router_short_circuit_and_validated_minimal_input():
    router = Router()
    config = settings(STRATA_ENABLE_LLM_ROUTER="true")
    for req, cfg in (
        (request(mode="active"), config),
        (request(mode="history"), config),
        (request(), settings()),
    ):
        result = await route_query(req, cfg, llm_client=router)
        assert (
            result.rewritten_queries == (req.decision_question,) and result.expand_1hop
        )
        assert not result.router_used and result.router_tokens == 0
    router.route.assert_not_awaited()
    req = request(symbols=("JobSpec",), file_paths=("./unmapped.go",))
    result = await route_query(req, config, llm_client=router)
    assert result.intent == "history" and result.rewritten_queries == ("q1", "q2")
    assert not result.expand_1hop and result.router_used and result.router_tokens == 7
    router.route.assert_awaited_once_with(
        decision_question=req.decision_question,
        symbols=("JobSpec",),
        file_paths=("unmapped.go",),
        timeout_sec=4.0,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload,tokens",
    [
        ("{bad JSON", 1),
        ({"intent": "skip", "rewritten_queries": ["q"], "expand_1hop": True}, 0),
        ({"intent": "history", "rewritten_queries": [], "expand_1hop": True}, 0),
        ({"intent": "history", "rewritten_queries": ["q"], "expand_1hop": "true"}, 0),
        ({"intent": "history", "rewritten_queries": ["q"], "expand_1hop": True}, True),
    ],
)
async def test_router_bad_output_uses_fallback(payload, tokens):
    result = await route_query(
        request(),
        settings(STRATA_ENABLE_LLM_ROUTER="true"),
        llm_client=Router((payload, tokens)),
    )
    assert not result.router_used and result.expand_1hop and result.router_tokens == 0


@pytest.mark.asyncio
async def test_router_timeout_cancels_injected_call_and_falls_back():
    cancelled = asyncio.Event()

    async def wait(**_):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    result = await route_query(
        request(),
        settings(STRATA_ENABLE_LLM_ROUTER="true", STRATA_LLM_TIMEOUT_SEC=".01"),
        llm_client=SimpleNamespace(route=wait),
    )
    assert cancelled.is_set() and not result.router_used and result.expand_1hop


@pytest.mark.asyncio
async def test_t4_auto_history_prediction_does_not_pass_4a():
    draft = observation(
        9901, kep_status="provisional", latest_milestone="v1.37", stage="alpha"
    )
    text = "| Reason | Retry |\n| --- | --- |\n| Preemption | Yes |\n\nNote: preserve the exception."
    adapter, calls = direct_adapter(draft, (text,))
    verifier = SimpleNamespace(verify=AsyncMock())
    pipeline = service(
        adapter,
        settings(STRATA_ENABLE_LLM_ROUTER="true", STRATA_ENABLE_LLM_VERIFIER="true"),
        llm_router=Router(),
        llm_verifier=verifier,
    )
    async with AsyncExitStack() as stack:
        auto = await pipeline.query_design_context_with_receipt(
            header(), request(), publication=stack
        )
        assert auto.response.status is StrataStatus.EXPIRED_OR_DRAFT_ONLY
        assert auto.response.metrics.router_used and auto.response.evidences == ()
        assert auto.stamp.display_policy == "active" and calls[-1] == (
            (dependency(draft),),
            stack,
        )
        history = await pipeline.query_design_context_with_receipt(
            header(), request(mode="history"), publication=stack
        )
        assert history.stamp.display_policy == "history" and calls[-1] == (
            (dependency(draft),),
            stack,
        )
    assert history.response.status is StrataStatus.OK
    assert (
        history.response.evidences[0].content == text
        and not history.response.evidences[0].is_current_at_target
    )
    verifier.verify.assert_not_awaited()


def test_threshold_and_atomic_parent_budget():
    obs = observation(3329)
    children = tuple(
        child(obs, chunk_id=f"c{n}", parent_id=name, score=score)
        for n, (name, score) in enumerate(
            (("drop", 0.349), ("p1", 0.35), ("p1", 0.40), ("p2", 0.35))
        )
    )
    assert [
        (ref.parent_id, score)
        for ref, score in select_parent_refs(children, min_score=0.35)
    ] == [("p1", 0.40), ("p2", 0.35)]
    assert [
        ref.parent_id for ref, _ in select_parent_refs(children, min_score=0.40)
    ] == ["p1"]
    first, middle, last, extra = (
        ranked(obs, name, text)
        for name, text in (
            ("p1", "AAAA"),
            ("p2", "BBBBBBB"),
            ("p3", "CC"),
            ("p4", "D"),
        )
    )
    counter = SimpleNamespace(count_tokens=len)
    budget = assemble_atomic_budget(
        (first, middle, last, extra), token_counter=counter, token_budget=7
    )
    assert budget.selected == (first, last, extra)
    assert (
        len(
            assemble_atomic_budget(
                (first, middle, last, extra), token_counter=counter, token_budget=99
            ).selected
        )
        == 3
    )
    too_short = assemble_atomic_budget(
        (first, last), token_counter=counter, token_budget=3
    )
    assert (
        too_short.selected == ()
        and too_short.first_parent_exceeded
        and too_short.rejected_first == first
    )
    indirect = ranked(obs, "p1", "AAAA", score=0.90, reason="see_also_1hop")
    successor = ranked(obs, "p1", "AAAA", score=0.85, reason="superseded_by")
    (merged,) = merge_and_rank_parents((indirect, first, successor))
    assert merged.score == 0.90 and merged.item.recall_reason == "direct_match"
    (merged,) = merge_and_rank_parents((indirect, successor))
    assert merged.score == 0.90 and merged.item.recall_reason == "superseded_by"


@pytest.mark.parametrize(
    "milestone,target,expected",
    [
        ("v1.9", "1.10", True),
        ("v1.10.1", "v1.10", False),
        ("v1.10.0", "v1.10", True),
        ("v1.9-rc1", "1.10", False),
        ("v1.9", "nightly", False),
        (None, "1.10", False),
        ("v1.9", None, False),
    ],
)
def test_semantic_milestone_is_fail_closed(milestone, target, expected):
    assert (
        is_active_kep(
            kep_status="implemented",
            latest_milestone=milestone,
            target_version=target,
            is_superseded=False,
        )
        is expected
    )
    assert not is_active_kep(
        kep_status="implemented",
        latest_milestone=milestone,
        target_version=target,
        is_superseded=True,
    )
    assert parse_milestone_version("v1.9") == (1, 9, 0)


def test_supersession_bfs_handles_terminal_cycle_depth_and_unavailable_edges():
    chain = [
        observation(9910 + n, superseded_by=(f"KEP-{9911 + n}",)) for n in range(6)
    ]
    chain.append(observation(9916))

    def walk(nodes):
        return _related_observations(
            nodes[0],
            {o.doc_id: o for o in nodes},
            relation="superseded_by",
            target_version="v1.36",
            active_only=True,
        )

    short = [*chain[:2], observation(9912)]
    assert walk(short) == ({"KEP-9912"}, [dependency(obs) for obs in short])
    cycle = [chain[0], observation(9911, superseded_by=("KEP-9910",))]
    assert walk(cycle) == (set(), [dependency(obs) for obs in cycle])
    assert walk(chain) == (set(), [dependency(obs) for obs in chain[:6]])
    assert walk([chain[0], short[-1]]) == (set(), [dependency(chain[0])])
    assert walk(short[:2]) == (set(), [dependency(obs) for obs in short[:2]])


@pytest.mark.asyncio
async def test_replaced_implemented_history_hides_unauthorized_successor_and_records_no_id():
    source = observation(3329, superseded_by=("KEP-3939",))
    adapter, _ = direct_adapter(source)
    pipeline = service(adapter)
    active = await pipeline.query_design_context_with_receipt(
        header(), request(mode="active")
    )
    assert active.response.status is StrataStatus.EXPIRED_OR_DRAFT_ONLY
    assert active.dependencies == (dependency(source),)
    result = await pipeline.query_design_context_with_receipt(
        header(), request(mode="history")
    )
    assert result.response.status is StrataStatus.OK
    assert result.response.evidences[0].kep_status == "implemented"
    assert not result.response.evidences[0].is_current_at_target
    assert "3939" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_expand_once_per_observation_and_retain_intermediate_dependency():
    a = observation(3329, see_also=("KEP-3939",))
    b, intermediate = observation(3939), observation(9911)
    adapter, calls = direct_adapter(
        a, ("First source.", "Second source."), also=(b, intermediate)
    )
    related = ranked(b, "related", "Independent rule.", reason="see_also_1hop")
    adapter.fetch_related = AsyncMock(
        return_value=RelatedExpansionResult(
            parents=(related,),
            dependencies=(dependency(a), dependency(intermediate), dependency(b)),
        )
    )
    pipeline = service(adapter)
    result = await pipeline.query_design_context_with_receipt(header(), request())
    assert (
        result.response.status is StrataStatus.OK
        and len(result.response.evidences) == 3
    )
    adapter.fetch_related.assert_awaited_once()
    assert adapter.fetch_related.await_args.kwargs["source_obs_ref"] == dependency(a)
    assert set(calls[-1][0]) == {dependency(a), dependency(b), dependency(intermediate)}


def judgement(*kept, **overrides):
    return {
        "answers_question": True,
        "conflict_detected": False,
        "conflict_summary": None,
        "kept_parent_ids": list(kept),
    } | overrides


def test_verifier_constructs_bounded_conflict_for_two_parents_of_same_kep():
    obs = observation(3329)
    a, b = ranked(obs, "a", "Alpha " * 100), ranked(obs, "b", "Beta " * 100)
    point = "KEP-3329 gives two different rules."
    output = validate_verifier_output(
        judgement("b", "a", conflict_detected=True, conflict_summary=point),
        (a, b),
        tokens=9,
    )
    assert output.status is StrataStatus.CONFLICT_DETECTED and output.evidences == (
        b.item,
        a.item,
    )
    assert output.conflict_summary == (
        f"KEP-3329 · Summary\n{b.item.content[:MAX_EXCERPT_CHARS]}\n\n"
        f"KEP-3329 · Summary\n{a.item.content[:MAX_EXCERPT_CHARS]}\n\n{point}"
    )
    explicit = validate_verifier_output(
        judgement(
            "a",
            "b",
            conflict_detected=True,
            conflict_summary=point,
            conflict_excerpts=["Alpha", "Beta"],
        ),
        (a, b),
        tokens=0,
    )
    assert (
        "\nAlpha\n\n" in explicit.conflict_summary
        and "\nBeta\n\n" in explicit.conflict_summary
    )


@pytest.mark.asyncio
async def test_conflict_receipt_rejects_unselected_kep_in_shared_prefix():
    obs = observation(3329)
    adapter, published = direct_adapter(obs, ("Alpha rule.", "Beta rule."))
    verifier = AsyncMock(
        return_value=(
            judgement(
                "parent0",
                "parent1",
                conflict_detected=True,
                conflict_summary="KEP-3329/3939 gives two conflicting rules.",
                conflict_excerpts=["Alpha rule.", "Beta rule."],
            ),
            4,
        )
    )
    pipeline = service(
        adapter,
        settings(STRATA_ENABLE_LLM_VERIFIER="true"),
        llm_verifier=SimpleNamespace(verify=verifier),
    )
    result = await pipeline.query_design_context_with_receipt(header(), request())
    verifier.assert_awaited_once()
    assert {parent.doc_id for parent in verifier.await_args.kwargs["parents"]} == {
        obs.doc_id
    }
    assert_empty_query_error(result)
    assert published == []


def test_verifier_accepts_conflict_with_frozen_exit_code_interval():
    doc = frozen_kep("3329")
    excerpt = doc.readme_bytes.decode("utf-8").split("\n")[370]
    assert "exit code in the 40-42 range" in excerpt
    obs = observation(3329, blob_sha=doc.entry.blob_sha)
    other = "Terminate immediately on these exit codes."
    a, b = ranked(obs, "a", excerpt), ranked(obs, "b", other)
    result = validate_verifier_output(
        judgement(
            "a",
            "b",
            conflict_detected=True,
            conflict_summary="The rules disagree on retrying exit codes 40-42.",
            conflict_excerpts=[excerpt, other],
        ),
        (a, b),
        tokens=4,
    )
    assert result.status is StrataStatus.CONFLICT_DETECTED
    assert result.evidences == (a.item, b.item)
    assert excerpt in result.conflict_summary


@pytest.mark.parametrize(
    "payload",
    [
        judgement("a", "a"),
        judgement("not-selected"),
        judgement("a", answers_question="true"),
        judgement(
            "a", conflict_detected=True, conflict_summary="There is only one parent."
        ),
        judgement(
            "a",
            "b",
            conflict_detected=True,
            conflict_summary="Inconsistent.",
            conflict_excerpts=["fake", "Beta"],
        ),
        judgement(
            "a",
            "b",
            conflict_detected=True,
            conflict_summary="See ../3939-hidden-policy/.",
            conflict_excerpts=["Alpha", "Beta"],
        ),
        judgement(
            "a",
            "b",
            conflict_detected=True,
            conflict_summary="See /keps/sig-apps/3939.",
            conflict_excerpts=["Alpha", "Beta"],
        ),
        judgement(
            "a",
            "b",
            conflict_detected=True,
            conflict_summary="Inconsistent.",
            conflict_excerpts=["A" * 241, "Beta"],
        ),
    ],
)
def test_invalid_verifier_claims_are_rejected(payload):
    obs = observation(3329)
    with pytest.raises(VerifierUnavailableError):
        validate_verifier_output(
            payload,
            (ranked(obs, "a", "Alpha " + "A" * 250), ranked(obs, "b", "Beta")),
            tokens=1,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        "over_budget",
        "veto",
        "conflict",
        "verifier_missing",
        "verifier_error",
        "revoked",
        "timeout",
    ],
)
async def test_query_receipt_final_gate_and_verifier_lock_cleanup(outcome):
    obs = observation(3329)
    adapter, calls = direct_adapter(obs, ("Alpha rule.", "Beta rule."))
    entered, exited, called = [], [], []

    @asynccontextmanager
    async def gate(ctx, *, dependencies):
        assert dependencies == (dependency(obs),)
        if outcome == "revoked":
            raise McpEpochRevokedError
        entered.append(ctx)
        try:
            yield
        finally:
            exited.append(ctx)

    async def verify(**kwargs):
        assert entered and not exited
        called.append(kwargs)
        assert set(kwargs) == {"decision_question", "parents", "timeout_sec"}
        assert set(kwargs["parents"][0].model_dump()) == {
            "parent_id",
            "doc_id",
            "section_path",
            "content",
        }
        if outcome == "timeout":
            await asyncio.Event().wait()
        if outcome == "verifier_error":
            raise OSError("external error")
        if outcome == "veto":
            return judgement(answers_question=False), 3
        return judgement(
            "parent0",
            "parent1",
            conflict_detected=True,
            conflict_summary="Two conflicting rules.",
        ), 4

    adapter.hold_verifier_gate = gate
    config = settings(
        STRATA_ENABLE_LLM_VERIFIER="true",
        STRATA_LLM_TIMEOUT_SEC=".01",
        STRATA_TOKEN_BUDGET="1" if outcome == "over_budget" else "1800",
    )
    pipeline = service(
        adapter,
        config,
        llm_verifier=None
        if outcome == "verifier_missing"
        else SimpleNamespace(verify=verify),
    )
    async with AsyncExitStack() as stack:
        result = await pipeline.query_design_context_with_receipt(
            header(), request(), publication=stack
        )
        if outcome in {"over_budget", "veto", "conflict"}:
            assert calls == [((dependency(obs),), stack)] and result.stamp is not None
            assert result.response.status is (
                StrataStatus.CONFLICT_DETECTED
                if outcome == "conflict"
                else StrataStatus.INSUFFICIENT_EVIDENCE
            )
            assert len(result.response.evidences) == (2 if outcome == "conflict" else 0)
        else:
            assert result.response.status is StrataStatus.AUTH_OR_SERVICE_ERROR
            assert (
                not calls
                and result.stamp is None
                and result.dependencies == ()
                and not result.response.evidences
            )
            assert (
                result.response.missing_decision is None
                and result.response.conflict_summary is None
            )
    assert entered == exited
    assert bool(called) == (
        outcome in {"veto", "conflict", "timeout", "verifier_error"}
    )
