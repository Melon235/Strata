"""Offline tests of the read gates, probe, and authorized retrieval paths."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jwt
import psycopg
import pytest
from atlasrag.domain.enums import EvidenceType, RetrievalBranch, RetrievalBranchStatus
from atlasrag.domain.errors import DependencyUnavailableError
from atlasrag.domain.evidence import LocalEvidence, LocalProvenance
from atlasrag.domain.mcp import McpScopeDeniedError
from atlasrag.domain.retrieval import (
    CandidateScores,
    RetrievalBranchResult,
    RetrievalCandidate,
)
from atlasrag.mcp.auth import McpAuthenticationError
from atlasrag.mcp.revalidation import McpEpochRevokedError
from atlasrag.providers.index.models import MilvusSearchHit
from atlasrag.providers.reranker.base import RerankerUnavailableError
from atlasrag.providers.reranker.bge import BgeRerankerProvider
from atlasrag.services.local_evidence.profile import LocalEvidenceProfile
from atlasrag.services.local_evidence.scope import (
    PublishedRevision,
    PublishedRevisionSet,
)
from pydantic import ValidationError

from strata.adapters import atlasrag_adapter as storage
from strata.adapters.atlasrag_adapter import AtlasRagAdapter, AuthorizedObservations
from strata.auth import ReadContext, StrataAuthenticator
from strata.config import load_strata_config
from strata.ingestion.ingest_snapshot import load_snapshot
from strata.models import (
    KEP_DOMAIN,
    OPEN_ENDED_TS,
    ObservationDependency,
    ProbeDesignConstraintsRequest,
    PublishedObservation,
    QueryDesignContextRequest,
    QueryMetrics,
    ScoredChild,
    SearchChildrenResult,
    StrataStatus,
    extract_all_kep_references,
    find_referenced_kep_ids,
)
from strata.pipeline.probe import ProbeMap, ProbeMapping, load_probe_map
from strata.pipeline.service import StrataService

ROOT = Path(__file__).resolve().parents[1]
JWT_SECRET = "strata.tests only | u!62jfE|: 7Klrzq4xP&vTHd5bZ3Rb"
NOW = 1_800_000_000


def settings(**environ):
    return load_strata_config(
        {
            "STRATA_JWT_SECRET": JWT_SECRET,
            "STRATA_POSTGRES_DSN": "postgresql://offline.invalid/strata",
            **environ,
        },
        workspace=ROOT,
    )


def frozen_kep(kep_id):
    _, (doc,) = load_snapshot(
        ROOT / "data/snapshots/manifest.json", workspace=ROOT, subset=kep_id
    )
    return doc


def header(principal="alice", *, now=NOW, algorithm="HS256", **claims):
    return "Bearer " + jwt.encode(
        {
            "iss": "strata-local",
            "aud": "strata-mcp",
            "sub": principal,
            "iat": now,
            "exp": now + 90,
            "nbf": now,
            "atlasrag_domains": [KEP_DOMAIN],
            "security_clearance": "PUBLIC_INTERNAL",
            **claims,
        },
        JWT_SECRET if algorithm != "HS384" else JWT_SECRET * 2,
        algorithm=algorithm,
    )


def observation(number, **fields):
    key = f"{number:064x}"
    return PublishedObservation.model_validate(
        {
            "observation_id": f"ob-{number}",
            "snapshot_id": "test",
            "doc_commit_ts": 3,
            "doc_id": f"KEP-{number}",
            "kep_id": str(number),
            "repo": "kubernetes/enhancements",
            "doc_commit_sha": "1" * 40,
            "file_path": f"keps/sig-apps/{number}-test/README.md",
            "blob_sha": "2" * 40,
            "kep_yaml_blob_sha": "3" * 40,
            "kep_status": "implemented",
            "title": f"Policy {number}",
            "stage": "stable",
            "latest_milestone": "v1.31",
            "see_also": (),
            "supersedes": (),
            "superseded_by": (),
            "synthetic": True,
            "valid_from_ts": 1,
            "declared_valid_to_ts": OPEN_ENDED_TS,
            "valid_to_ts": OPEN_ENDED_TS,
            "physical_document_id": f"doc_{key}",
            "physical_revision_id": f"rev_{key}",
        }
        | fields
    )


def dependency(obs):
    return ObservationDependency.from_observation(obs)


def auth_snapshot(*observations):
    return AuthorizedObservations(
        PublishedRevisionSet(
            revisions=tuple(
                PublishedRevision(
                    document_id=obs.physical_document_id,
                    revision_id=obs.physical_revision_id,
                    domain_id=KEP_DOMAIN,
                    classification_rank=0,
                    file_name="README.md",
                    source_type="md",
                )
                for obs in observations
            )
        ),
        {
            (obs.physical_document_id, obs.physical_revision_id): obs
            for obs in observations
        },
        {KEP_DOMAIN: 1},
    )


class Cursor:
    def __init__(self, rows):
        self.rows = rows

    async def fetchone(self):
        return next(iter(self.rows), None)

    async def fetchall(self):
        return self.rows


def provenance(obs, key, text, *, role="normative", parent_id=None):
    return {
        "physical_document_id": obs.physical_document_id,
        "physical_revision_id": obs.physical_revision_id,
        "chunk_id": key,
        "content": text,
        "section_path": "Design Details > Evaluation",
        "section_role": role,
        "blob_sha": obs.blob_sha,
        "parent_id": parent_id,
        "canonical_parent": parent_id,
        "canonical_type": "TEXT_CHILD" if parent_id else "TEXT_PARENT",
        "chunk_type": "child" if parent_id else "parent",
        "line_start": 10,
        "line_end": 13,
    }


class MemoryConnection:
    def __init__(self, rows):
        self.rows = rows
        self.exact_scopes = []

    async def execute(self, statement, parameters):
        if "FROM chunks AS c" in statement:
            docs, revs, roles = parameters
            pairs = set(zip(docs, revs, strict=True))
            self.exact_scopes.append((pairs, roles))
            return Cursor(
                [
                    dict(
                        row,
                        document_id=row["physical_document_id"],
                        revision_id=row["physical_revision_id"],
                    )
                    for row in self.rows
                    if (row["physical_document_id"], row["physical_revision_id"])
                    in pairs
                    and row["chunk_type"] == "child"
                    and row["section_role"] in roles
                ]
            )
        assert "WHERE p.chunk_id=ANY" in statement
        return Cursor([row for row in self.rows if row["chunk_id"] in parameters[0]])


def memory_adapter(views, rows=(), *, profile=None):
    adapter = object.__new__(AtlasRagAdapter)
    adapter.index = SimpleNamespace()
    adapter.embedding = SimpleNamespace(embed_query=AsyncMock())
    adapter._evidence_profile = profile or LocalEvidenceProfile()
    adapter._reranker = SimpleNamespace(
        score=AsyncMock(side_effect=lambda _, texts: (0.75,) * len(texts))
    )
    connection = MemoryConnection(rows)
    recorded = []

    async def open_context(principal, scope, target):
        return ReadContext(
            principal=principal,
            scope=scope,
            target=target,
            epochs=((KEP_DOMAIN, 1),),
            corpus_generation=1,
        )

    @asynccontextmanager
    async def read_gate(ctx, *, dependencies=()):
        view = views[ctx.principal.principal_id]
        for ref in dependencies:
            assert ref == dependency(
                view.require(
                    ref.physical_document_id,
                    ref.physical_revision_id,
                    ref.observation_id,
                )
            )
        yield connection, view

    async def publish(ctx, *, dependencies, publication=None):
        async with read_gate(ctx, dependencies=dependencies):
            recorded.append((dependencies, publication))

    async def expand(refs):
        return tuple(
            LocalEvidence(
                context_id=ref.context_id,
                document_id=ref.document_id,
                revision_id=ref.revision_id,
                evidence_type=EvidenceType.TEXT_PARENT,
                content=next(
                    row["content"] for row in rows if row["chunk_id"] == ref.context_id
                ),
                provenance=LocalProvenance(
                    file_name="README.md",
                    relative_source_path="README.md",
                    section_path=("Design Details", "Evaluation"),
                ),
            )
            for ref in refs
        )

    adapter.open_read_context = open_context
    adapter._read_gate = read_gate
    adapter.revalidate_before_publication = AsyncMock(side_effect=publish)
    adapter._parent_context = SimpleNamespace(expand=AsyncMock(side_effect=expand))
    return adapter, connection, recorded


def service(adapter, config=None, **kwargs):
    config = config or settings()
    return StrataService(
        config,
        adapter,
        authenticator=StrataAuthenticator(config, clock=lambda: NOW),
        token_counter=SimpleNamespace(count_tokens=len),
        **kwargs,
    )


def assert_empty_query_error(receipt):
    assert receipt.response.status is StrataStatus.AUTH_OR_SERVICE_ERROR
    assert receipt.stamp is None and receipt.dependencies == ()
    assert receipt.response.evidences == ()
    assert receipt.response.conflict_summary is None
    assert receipt.response.missing_decision is None
    assert receipt.response.metrics == QueryMetrics()


def child(obs, *, chunk_id="child", parent_id="parent", score=0.75):
    return ScoredChild(
        chunk_id=chunk_id,
        parent_id=parent_id,
        doc_id=obs.doc_id,
        document_id=obs.physical_document_id,
        revision_id=obs.physical_revision_id,
        observation_id=obs.observation_id,
        kep_status=obs.kep_status,
        stage=obs.stage,
        latest_milestone=obs.latest_milestone,
        is_superseded=bool(obs.superseded_by),
        rerank_score=score,
        section_role="normative",
    )


def test_probe_map_boundaries_and_tool_contract():
    probe = load_probe_map(ROOT / "data/probe_map.yaml")
    request = ProbeDesignConstraintsRequest(
        file_paths=(
            "./pkg/controller/job/pod_failure_policy.go",
            "pkg/controller/jobs/unmapped.go",
            "pkg/apis/batch/v1/config.go",
            "pkg/apis/batch/v10/config.go",
        )
    )
    assert probe.match_paths(request.file_paths) == {
        doc: ("pkg/apis/batch/v1/config.go", "pkg/controller/job/pod_failure_policy.go")
        for doc in ("KEP-3329", "KEP-3939")
    }
    mapping = ProbeMapping(
        path_prefixes=("./pkg/job",), kep_ids=("KEP-3329",), rationale="role"
    )
    assert ProbeMap(mappings=(mapping,)).match_paths(
        ("pkg/job", "pkg/jobs", "pkg/job/a")
    ) == {"KEP-3329": ("pkg/job", "pkg/job/a")}
    for path in (
        "",
        " ",
        "../private",
        "pkg/../private",
        "/pkg/job",
        "pkg\\job",
        "pkg/\x00job",
    ):
        with pytest.raises(ValidationError):
            QueryDesignContextRequest(decision_question="why", file_paths=(path,))
    for extra in (
        "target_commit",
        "target_commit_ts",
        "target_version",
        "user_id",
        "scope",
    ):
        with pytest.raises(ValidationError):
            QueryDesignContextRequest.model_validate(
                {"decision_question": "why", extra: "forged"}
            )


def test_host_config_and_zero_skew():
    config = settings(
        STRATA_TOKEN_BUDGET="1762",
        STRATA_INCLUDE_ALTERNATIVES="false",
        STRATA_TARGET_COMMIT="b" * 40,
        STRATA_TARGET_COMMIT_TS="27",
        STRATA_TARGET_VERSION="v1.39",
        STRATA_TARGET_REPO="trusted/repo",
        STRATA_KEP_SUBSET="3329",
    )
    assert not config.include_alternatives and config.token_budget == 1762
    assert (
        config.target.repo,
        config.target.version,
        config.target.commit_ts,
        config.target.tag,
    ) == (
        "trusted/repo",
        "v1.39",
        27,
        None,
    )
    assert config.target.commit_sha == "b" * 40 and not hasattr(config, "kep_subset")
    assert not config.enable_llm_router and not config.enable_llm_verifier
    with pytest.raises(ValidationError):
        settings(STRATA_JWT_CLOCK_SKEW_SEC="1")
    with pytest.raises(ValidationError):
        settings(STRATA_TARGET_VERSION="nightly")
    with pytest.raises(ValidationError):
        StrataAuthenticator(settings(STRATA_JWT_SECRET="too weak"))


@pytest.mark.parametrize(
    ("overrides", "missing"),
    [
        pytest.param(
            {"STRATA_TARGET_COMMIT": "b" * 40},
            "STRATA_TARGET_COMMIT_TS",
            id="commit-only",
        ),
        pytest.param(
            {"STRATA_TARGET_COMMIT": "b" * 40, "STRATA_TARGET_VERSION": "v1.32"},
            "STRATA_TARGET_COMMIT_TS",
            id="missing-timestamp",
        ),
        pytest.param(
            {"STRATA_TARGET_COMMIT": "b" * 40, "STRATA_TARGET_COMMIT_TS": "27"},
            "STRATA_TARGET_VERSION",
            id="missing-version",
        ),
        pytest.param(
            {"STRATA_TARGET_REPO": "trusted/repo"},
            "STRATA_TARGET_COMMIT",
            id="repo-only",
        ),
        pytest.param(
            {
                "STRATA_TARGET_REPO": "trusted/repo",
                "STRATA_TARGET_COMMIT_TS": "27",
                "STRATA_TARGET_VERSION": "v1.32",
            },
            "STRATA_TARGET_COMMIT",
            id="missing-commit",
        ),
    ],
)
def test_host_target_change_rejects_partial_overrides(overrides, missing):
    with pytest.raises(ValueError, match=missing):
        settings(**overrides)


def test_host_target_accepts_complete_override_and_validates_version():
    overrides = {
        "STRATA_TARGET_COMMIT": "b" * 40,
        "STRATA_TARGET_COMMIT_TS": "27",
        "STRATA_TARGET_VERSION": "v1.32",
    }
    target = settings(**overrides).target
    assert target.repo == settings().target.repo
    assert (target.commit_sha, target.commit_ts, target.version, target.tag) == (
        "b" * 40,
        27,
        "v1.32",
        None,
    )
    with pytest.raises(ValidationError, match="invalid target version"):
        settings(**(overrides | {"STRATA_TARGET_VERSION": "nightly"}))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    [
        {"algorithm": "HS384"},
        {"iss": "elsewhere"},
        {"aud": "elsewhere"},
        {"sub": " "},
        {"iat": NOW + 1},
        {"exp": NOW, "iat": NOW - 2},
        {"exp": NOW + 3601},
        {"nbf": NOW + 1},
        {"atlasrag_domains": "strata-sig-apps"},
        {"security_clearance": "CLASSIFIED"},
        {"roles": "editor"},
    ],
)
async def test_jwt_rejects_invalid_claims(invalid):
    auth = StrataAuthenticator(settings(), clock=lambda: NOW)
    with pytest.raises(McpAuthenticationError):
        await auth.authenticate(header(**invalid))


@pytest.mark.asyncio
async def test_auth_uses_only_kep_domain_and_strict_expiry():
    auth = StrataAuthenticator(settings(), clock=lambda: NOW)
    denied = await auth.authenticate(header(atlasrag_domains=["other-domain"]))
    with pytest.raises(McpScopeDeniedError):
        auth.resolve_scope(denied)
    principal = await auth.authenticate(
        header(atlasrag_domains=[KEP_DOMAIN, "other-domain"], roles=["reviewer"])
    )
    scope = auth.resolve_scope(principal)
    assert scope.effective_domains == (KEP_DOMAIN,) and scope.acl_principals == (
        "alice",
        "reviewer",
    )
    with pytest.raises(McpAuthenticationError):
        auth.require_not_expired(principal, now=principal.expires_at_epoch_seconds)


@pytest.mark.asyncio
async def test_read_guard_locks_before_clock_and_rejects_watermark_epoch_generation(
    monkeypatch,
):
    config = settings()
    principal = await StrataAuthenticator(config, clock=lambda: NOW).authenticate(
        header()
    )
    scope = StrataAuthenticator.resolve_scope(principal)
    steps = []
    state = SimpleNamespace(domain_id=KEP_DOMAIN, domain_epoch=7, min_token_iat=NOW)

    async def domain_states(domains, *, for_share):
        assert domains == (KEP_DOMAIN,) and for_share
        steps.append("domain")
        return (state,)

    async def sql(statement, _params=()):
        assert statement.endswith("FOR SHARE") and "strata_corpus_state" in statement
        steps.append("corpus")
        return Cursor([{"generation": 3}])

    def clock():
        steps.append("clock")
        return NOW

    monkeypatch.setattr(
        storage,
        "DomainSecurityRepository",
        lambda _: SimpleNamespace(get_states=domain_states),
    )
    conn = SimpleNamespace(execute=sql)

    async def guard(**expected):
        return await AtlasRagAdapter._read_security_and_authorized(
            conn,
            scope,
            issued_at=NOW,
            target_commit_ts=30,
            lock_security=True,
            clock=clock,
            expires_at=expected.pop("expires_at", NOW + 1),
            **expected,
        )

    with pytest.raises(McpScopeDeniedError):
        await guard()
    assert steps == ["domain", "corpus", "clock"]
    state.min_token_iat -= 1
    with pytest.raises(McpAuthenticationError):
        await guard(expires_at=NOW)
    with pytest.raises(McpEpochRevokedError):
        await guard(expected_epochs={KEP_DOMAIN: 6})
    with pytest.raises(McpEpochRevokedError):
        await guard(expected_generation=2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "verifier_enabled", [True, False], ids=["verifier", "publication"]
)
async def test_read_gate_rechecks_expiry_after_authorized_document_read(
    monkeypatch, verifier_enabled
):
    obs = observation(3329)
    view = auth_snapshot(obs)
    adapter, memory_conn, _ = memory_adapter(
        {"alice": view}, (provenance(obs, "parent", "Unreleased body."),)
    )
    del adapter._read_gate
    del adapter.revalidate_before_publication
    adapter.search_children = AsyncMock(
        return_value=SearchChildrenResult(children=(child(obs),))
    )
    now = NOW
    expires_at = NOW + 1
    document_reads = []

    async def execute(statement, params=()):
        if "strata_corpus_state" in statement:
            assert statement.endswith("FOR SHARE")
            return Cursor([{"generation": 1}])
        if "SELECT o.* FROM strata_observations" in statement:
            assert now < expires_at
            return Cursor([obs.model_dump()])
        return await memory_conn.execute(statement, params)

    async def domain_states(domains, *, for_share):
        assert domains == (KEP_DOMAIN,) and for_share
        return (SimpleNamespace(domain_id=KEP_DOMAIN, domain_epoch=1, min_token_iat=0),)

    async def list_published(domains, document_ids):
        nonlocal now
        assert domains == (KEP_DOMAIN,) and document_ids == [obs.physical_document_id]
        assert now < expires_at
        await asyncio.sleep(0)
        document_reads.append(document_ids[0])
        if len(document_reads) == 2:
            now = expires_at
        return (
            SimpleNamespace(
                document_id=obs.physical_document_id,
                current_revision_id=obs.physical_revision_id,
                acl_principals=("alice",),
                classification_rank=0,
            ),
        )

    @asynccontextmanager
    async def transaction():
        yield

    conn = SimpleNamespace(execute=execute, transaction=transaction)
    adapter.pool = SimpleNamespace(
        getconn=AsyncMock(return_value=conn), putconn=AsyncMock()
    )
    adapter._clock = lambda: now
    monkeypatch.setattr(
        storage,
        "DomainSecurityRepository",
        lambda _: SimpleNamespace(get_states=domain_states),
    )
    monkeypatch.setattr(
        storage,
        "DocumentRepository",
        lambda _: SimpleNamespace(list_published_in_domains=list_published),
    )
    monkeypatch.setattr(
        storage,
        "PublishedRevisionSnapshotService",
        SimpleNamespace(from_documents=lambda _: view.published),
    )
    verifier = AsyncMock(
        return_value=(
            {
                "answers_question": True,
                "conflict_detected": False,
                "conflict_summary": None,
                "kept_parent_ids": ["parent"],
            },
            0,
        )
    )
    pipeline = service(
        adapter,
        settings(STRATA_ENABLE_LLM_VERIFIER=str(verifier_enabled)),
        llm_verifier=SimpleNamespace(verify=verifier),
    )
    async with AsyncExitStack() as publication:
        receipt = await pipeline.query_design_context_with_receipt(
            header(exp=expires_at),
            QueryDesignContextRequest(decision_question="why"),
            publication=publication,
        )
        assert document_reads == [obs.physical_document_id] * 2 and now == expires_at
        verifier.assert_not_awaited()
        assert_empty_query_error(receipt)
        assert adapter.pool.putconn.await_count == 2


@pytest.mark.asyncio
async def test_t1_acl_probe_is_metadata_only_and_keeps_all_authorized_dependencies():
    a, b = observation(3329), observation(3939)
    draft = observation(9901, kep_status="provisional")
    replaced = observation(9910, superseded_by=("KEP-9911",))
    adapter, _, calls = memory_adapter(
        {"alice": auth_snapshot(a, b, draft, replaced), "bob": auth_snapshot(a)}
    )
    probe = ProbeMap(
        mappings=(
            ProbeMapping(
                path_prefixes=("pkg/controller/job/",),
                kep_ids=(a.doc_id, b.doc_id, draft.doc_id, replaced.doc_id),
                rationale="test mapping",
            ),
        )
    )
    pipeline = service(adapter, probe_map=probe)
    request = ProbeDesignConstraintsRequest(
        file_paths=("pkg/controller/job/pod_failure_policy.go",)
    )
    async with AsyncExitStack() as stack:
        alice = await pipeline.probe_design_constraints_with_receipt(
            header(), request, publication=stack
        )
        assert calls[-1] == (alice.dependencies, stack)
        empty = await pipeline.probe_design_constraints_with_receipt(
            header(),
            ProbeDesignConstraintsRequest(file_paths=("unmapped.go",)),
            publication=stack,
        )
        assert (
            empty.response.status == "OK"
            and empty.response.constraints == ()
            and empty.stamp
        )
        assert calls[-1] == ((), stack)
    bob = await pipeline.probe_design_constraints_with_receipt(header("bob"), request)
    assert [item.kep_id for item in alice.response.constraints] == [a.doc_id, b.doc_id]
    assert {ref.doc_id for ref in alice.dependencies} == {
        a.doc_id,
        b.doc_id,
        draft.doc_id,
        replaced.doc_id,
    }
    assert "3939" not in bob.model_dump_json()
    adapter.embedding.embed_query.assert_not_awaited()
    adapter._reranker.score.assert_not_awaited()


@pytest.mark.asyncio
async def test_q1_whole_evaluation_parent_and_reference_receipts_in_history_and_active():
    a, b = observation(3329, see_also=("KEP-3939",)), observation(3939)
    text = "## Evaluation\n\nSee [replacement](../3939-allow-replacement-when-fully-terminated/)."
    adapter, _, _ = memory_adapter(
        {"alice": auth_snapshot(a, b), "bob": auth_snapshot(a)},
        (provenance(a, "parent", text),),
    )
    adapter.search_children = AsyncMock(
        return_value=SearchChildrenResult(children=(child(a),))
    )
    adapter.fetch_related = AsyncMock(
        side_effect=AssertionError("history with this probe has no authorized edges")
    )

    class NoHop:
        async def route(self, **_):
            return {
                "intent": "active",
                "rewritten_queries": ["Evaluation"],
                "expand_1hop": False,
            }, 0

    pipeline = service(
        adapter, settings(STRATA_ENABLE_LLM_ROUTER="true"), llm_router=NoHop()
    )
    request = QueryDesignContextRequest(
        decision_question="Evaluation", file_paths=("unmapped.go",)
    )
    alice = await pipeline.query_design_context_with_receipt(header(), request)
    assert (
        alice.response.status is StrataStatus.OK
        and alice.response.evidences[0].content == text
    )
    assert set(alice.dependencies) == {dependency(a), dependency(b)}
    for mode in ("auto", "history"):
        bob = await pipeline.query_design_context_with_receipt(
            header("bob"), request.model_copy(update={"mode": mode})
        )
        assert bob.response.status is StrataStatus.INSUFFICIENT_EVIDENCE
        assert not bob.response.evidences and bob.dependencies == (dependency(a),)
        assert "3939" not in bob.model_dump_json()
    adapter.fetch_related.assert_not_awaited()


def candidate(obs, row, *, dense=None):
    return RetrievalCandidate(
        chunk_id=row["chunk_id"],
        document_id=obs.physical_document_id,
        revision_id=obs.physical_revision_id,
        parent_id=row["parent_id"],
        chunk_type="TEXT_CHILD",
        retrieval_text=row["content"],
        scores=CandidateScores(dense_score=dense),
    )


def branch(which, *candidates):
    return RetrievalBranchResult(
        branch=which,
        candidates=candidates,
        status=RetrievalBranchStatus.OK if candidates else RetrievalBranchStatus.EMPTY,
    )


@pytest.mark.parametrize(
    "text", ["KEP-3329/3939", "KEP-3329/KEP-3939", "KEP-3329 / 3939"]
)
def test_extracts_shared_prefix_references(text):
    assert extract_all_kep_references(text) == {"KEP-3329", "KEP-3939"}


def test_reference_boundaries_and_canonical_paths():
    assert extract_all_kep_references(
        "40-42, ../3329-policy/, /keps/sig-apps/3939"
    ) == {
        "KEP-3329",
        "KEP-3939",
    }
    related = {"KEP-3329", "KEP-3939"}
    assert (
        find_referenced_kep_ids("In 3329, see KEP-3939 and 9901.", related) == related
    )
    assert (
        find_referenced_kep_ids("x3329, 3329b, 33290, 3939_code, _3939", related)
        == frozenset()
    )


@pytest.mark.asyncio
async def test_frozen_child_with_bare_related_number_is_excluded_before_bge(
    monkeypatch,
):
    doc = frozen_kep("3939")
    ((section, excerpt),) = (
        (section, excerpt)
        for section in doc.sections
        for excerpt in section.children
        if (excerpt.line_start, excerpt.line_end) == (328, 333)
    )
    assert excerpt.content.startswith("In 3329, there was a decision")
    assert doc.metadata.see_also == ("KEP-3329",)
    obs = observation(3939, see_also=doc.metadata.see_also, blob_sha=doc.entry.blob_sha)
    linked = provenance(obs, "link", excerpt.content, parent_id="parent")
    adapter, _, _ = memory_adapter(
        {"bob": auth_snapshot(obs)},
        (linked, provenance(obs, "parent", section.content)),
    )
    monkeypatch.setattr(
        storage,
        "DenseRetriever",
        lambda **_: SimpleNamespace(
            retrieve=AsyncMock(
                return_value=branch(RetrievalBranch.DENSE, candidate(obs, linked))
            ),
        ),
    )
    monkeypatch.setattr(
        storage,
        "BM25Retriever",
        lambda **_: SimpleNamespace(
            retrieve=AsyncMock(return_value=branch(RetrievalBranch.BM25)),
        ),
    )
    result = await service(adapter).query_design_context_with_receipt(
        header("bob"),
        QueryDesignContextRequest(decision_question="How does the pod transition?"),
    )
    adapter._reranker.score.assert_not_awaited()
    adapter._parent_context.expand.assert_not_awaited()
    assert result.response.status is StrataStatus.INSUFFICIENT_EVIDENCE
    assert result.stamp is not None and result.response.evidences == ()
    assert result.dependencies == (dependency(obs),)
    assert "3329" not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("principal_id", ["alice", "bob"])
async def test_child_link_reaches_bge_only_when_target_is_authorized(
    monkeypatch, principal_id
):
    a, b = observation(3329, see_also=("KEP-3939",)), observation(3939)
    linked = provenance(a, "link", "Read ../3939-policy/ for the rule.", parent_id="p1")
    adapter, _, _ = memory_adapter(
        {"alice": auth_snapshot(a, b), "bob": auth_snapshot(a)}, (linked,)
    )
    monkeypatch.setattr(
        storage,
        "DenseRetriever",
        lambda **_: SimpleNamespace(
            retrieve=AsyncMock(
                return_value=branch(RetrievalBranch.DENSE, candidate(a, linked))
            ),
        ),
    )
    monkeypatch.setattr(
        storage,
        "BM25Retriever",
        lambda **_: SimpleNamespace(
            retrieve=AsyncMock(return_value=branch(RetrievalBranch.BM25)),
        ),
    )
    config = settings()
    auth = StrataAuthenticator(config, clock=lambda: NOW)
    principal = await auth.authenticate(header(principal_id))
    ctx = await adapter.open_read_context(
        principal, auth.resolve_scope(principal), config.target
    )
    result = await adapter.search_children(
        ctx,
        question="rule",
        queries=("rule",),
        symbols=(),
        roles=("normative",),
    )
    if principal_id == "alice":
        adapter._reranker.score.assert_awaited_once_with("rule", (linked["content"],))
        assert len(result.children) == 1 and result.reference_dependencies == (
            dependency(b),
        )
    else:
        adapter._reranker.score.assert_not_awaited()
        assert result.children == () and result.reference_dependencies == (
            dependency(a),
        )


@pytest.mark.asyncio
async def test_exact_symbols_dense_rrf_q1_before_bge_and_unscored_tail(monkeypatch):
    a, b = observation(3329, see_also=("KEP-3939",)), observation(3939)
    denied = provenance(a, "restricted", "See KEP-3939", parent_id="p1")
    exact = provenance(a, "exact", "apply f(x) and Value", parent_id="p1")
    wrong = provenance(a, "wrong", "apply ff(x) or value, or f(x)ext", parent_id="p1")
    dense = provenance(a, "dense", "unrelated child", parent_id="p1")
    withheld = provenance(b, "withheld", "Value f(x)", parent_id="p2")
    other_role = provenance(
        a, "other_role", "Value f(x)", parent_id="p1", role="rejected_alternatives"
    )
    adapter, db, _ = memory_adapter(
        {"bob": auth_snapshot(a)},
        (denied, exact, wrong, dense, withheld, other_role),
        profile=LocalEvidenceProfile(max_rerank_candidates=1),
    )
    dense_search = AsyncMock(
        side_effect=[
            branch(RetrievalBranch.DENSE, candidate(a, denied), candidate(a, dense)),
            branch(RetrievalBranch.DENSE, candidate(a, denied), candidate(a, dense)),
        ]
    )
    bm25 = AsyncMock(return_value=branch(RetrievalBranch.BM25))
    monkeypatch.setattr(
        storage, "DenseRetriever", lambda **_: SimpleNamespace(retrieve=dense_search)
    )
    monkeypatch.setattr(
        storage, "BM25Retriever", lambda **_: SimpleNamespace(retrieve=bm25)
    )
    config = settings()
    auth = StrataAuthenticator(config, clock=lambda: NOW)
    principal = await auth.authenticate(header("bob"))
    ctx = await adapter.open_read_context(
        principal, auth.resolve_scope(principal), config.target
    )
    result = await adapter.search_children(
        ctx,
        question="Why?",
        queries=("q1", "q1", "q2"),
        symbols=("f(x)", "Value"),
        roles=("normative",),
    )
    assert [call.args[0] for call in dense_search.await_args_list] == ["q1", "q2"]
    assert bm25.await_args.args == ("Why? f(x) Value",)
    assert db.exact_scopes == [
        ({(a.physical_document_id, a.physical_revision_id)}, ["normative"])
    ]
    exact_hits = await storage._literal_symbol_candidates(
        db,
        published=auth_snapshot(a).published,
        symbols=("f(x)", "Value"),
        roles=("normative",),
        limit=20,
    )
    assert [hit.chunk_id for hit in exact_hits] == ["exact"]
    adapter._reranker.score.assert_awaited_once_with("Why?", (exact["content"],))
    assert [c.chunk_id for c in result.children] == ["exact"] and result.children[
        0
    ].bm25_score is None
    assert result.reference_dependencies == (dependency(a),)
    rrf = storage._merge_dense_queries(
        (
            branch(RetrievalBranch.DENSE, candidate(a, denied), candidate(a, exact)),
            branch(RetrievalBranch.DENSE, candidate(a, dense), candidate(a, exact)),
        ),
        rrf_k=60,
    )
    assert [item.chunk_id for item in rrf.candidates] == [
        "exact",
        "dense",
        "restricted",
    ]
    assert find_referenced_kep_ids(
        "KEP-39390 ./keps/sig-apps/3939 and ../3329-policy/", (a.doc_id, b.doc_id)
    ) == {a.doc_id, b.doc_id}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "where",
    [
        "open_read_context",
        "search_children",
        "fetch_parents",
        "revalidate_before_publication",
    ],
)
async def test_query_service_fail_closed_at_each_read_boundary(where):
    a = observation(3329)
    adapter, _, _ = memory_adapter(
        {"alice": auth_snapshot(a)}, (provenance(a, "parent", "Unreleased body."),)
    )
    adapter.search_children = AsyncMock(
        return_value=SearchChildrenResult(children=(child(a),))
    )
    error = (
        psycopg.OperationalError("secret details")
        if where == "open_read_context"
        else RuntimeError("secret details")
    )
    setattr(adapter, where, AsyncMock(side_effect=error))
    result = await service(adapter).query_design_context_with_receipt(
        header(), QueryDesignContextRequest(decision_question="why")
    )
    assert_empty_query_error(result)
    assert (
        "secret" not in result.model_dump_json()
        and "Unreleased body" not in result.model_dump_json()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    ["dense", "bm25", "no_reranker", "uninitialized_bge", "degraded", "empty"],
)
async def test_search_children_distinguishes_provider_failure_from_empty_recall(
    failure,
):
    obs = observation(3329)
    row = provenance(obs, "child", "Relevant policy body.", parent_id="parent")
    adapter, _, published = memory_adapter(
        {"alice": auth_snapshot(obs)},
        (row, provenance(obs, "parent", row["content"])),
    )
    hit = MilvusSearchHit(
        chunk_id=row["chunk_id"],
        parent_id=row["parent_id"],
        chunk_type="TEXT_CHILD",
        document_id=obs.physical_document_id,
        revision_id=obs.physical_revision_id,
        content=row["content"],
        score=0.8,
    )
    adapter.embedding.identity = SimpleNamespace(dimension=2)
    adapter.embedding.embed_query.return_value = (1.0, 0.0)
    adapter.index.search_dense = AsyncMock(
        return_value=() if failure == "empty" else (hit,)
    )
    adapter.index.search_bm25 = AsyncMock(return_value=())
    if failure == "dense":
        adapter.index.search_dense.side_effect = DependencyUnavailableError()
    elif failure == "bm25":
        adapter.index.search_bm25.side_effect = DependencyUnavailableError()
    elif failure == "no_reranker":
        adapter._reranker = None
    elif failure == "uninitialized_bge":
        adapter._reranker = BgeRerankerProvider(device="cuda")
        adapter._reranker.score = AsyncMock(wraps=adapter._reranker.score)
    elif failure == "degraded":
        adapter._reranker.score.side_effect = RerankerUnavailableError()

    result = await service(adapter).query_design_context_with_receipt(
        header(),
        QueryDesignContextRequest(decision_question="why"),
    )
    adapter.index.search_dense.assert_awaited_once()
    assert adapter.index.search_bm25.await_count == (0 if failure == "dense" else 1)
    adapter._parent_context.expand.assert_not_awaited()
    if failure in {"uninitialized_bge", "degraded"}:
        adapter._reranker.score.assert_awaited_once_with("why", (row["content"],))
    if failure == "empty":
        adapter._reranker.score.assert_not_awaited()
        assert result.response.status is StrataStatus.INSUFFICIENT_EVIDENCE
        assert result.response.evidences == () and result.response.missing_decision
        assert result.stamp is not None and result.dependencies == ()
        assert len(published) == 1
        assert published[0][0] == ()
        assert isinstance(published[0][1], AsyncExitStack)
    else:
        assert_empty_query_error(result)
        assert published == []
