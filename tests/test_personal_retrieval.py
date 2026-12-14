from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from atlasrag.domain.enums import (
    CandidateOrdering,
    RetrievalBranch,
    RetrievalBranchStatus,
    RetrievalChunkType,
    RetrievalMode,
)
from atlasrag.domain.retrieval import (
    CandidatePool,
    CandidateScores,
    RetrievalBranchResult,
    RetrievalCandidate,
)
from pydantic import ValidationError
from test_personal_parser import doc

from strata.ingestion.doc_parser import content_hash, scan_documents
from strata.models import (
    ChunkAnchor,
    EvidenceItem,
    QueryDesignContextRequest,
    StoredDocument,
    StrataStatus,
)
from strata.pipeline import service
from strata.pipeline.budget import assemble_atomic_budget
from strata.pipeline.probe import probe
from strata.pipeline.retrieval import PersonalSearch, RankedParent


def record(name, **fields):
    digest = content_hash(name.encode())
    return StoredDocument(
        **(
            {
                "doc_id": name,
                "file_path": f"{name}.md",
                "title": name,
                "doc_status": "active",
                "raw_status": "active",
                "content_sha256": digest,
                "metadata_hash": digest,
                "physical_document_id": f"doc_{digest}",
                "physical_revision_id": f"rev_{digest}",
                "pipeline_fingerprint": "a" * 64,
                "published": True,
            }
            | fields
        )
    )


def parent(doc, *, reason="direct_match", text="A complete rule.", score=0.8):
    return RankedParent(
        item=EvidenceItem(
            doc_id=doc.doc_id,
            title=doc.title,
            file_path=doc.file_path,
            content_sha256=doc.content_sha256,
            section_path="Contract",
            section_role="normative",
            line_start=3,
            line_end=3,
            doc_status=doc.doc_status,
            version=doc.version,
            is_current=doc.is_current,
            recall_reason=reason,
            content=text,
        ),
        parent_id=f"parent-{doc.doc_id}",
        score=score,
    )


async def answer(search, **options):
    request = QueryDesignContextRequest(
        decision_question="What does policy allow?", **options
    )
    return await service.query(
        search,
        request,
        threshold=0.35,
        token_budget=request.token_budget or 1800,
        include_alternatives=request.include_alternatives
        if request.include_alternatives is not None
        else True,
    )


def search_fixture(documents, direct):
    return SimpleNamespace(
        catalog=SimpleNamespace(published=AsyncMock(return_value=documents)),
        parents=AsyncMock(
            side_effect=lambda _req, docs, _roles, _cut, reason: tuple(
                parent(doc, reason=reason)
                for doc in (direct if reason == "direct_match" else docs)
            )
        ),
        parent_counter=SimpleNamespace(count_tokens=len),
    )


@pytest.mark.asyncio
async def test_probe_keeps_only_current_and_merges_explicit_paths(tmp_path):
    a = record("a", applies_to=("src/auth/",), version="v2")
    b = record("b")
    draft = record("draft", doc_status="draft", applies_to=("src",))
    old = record("old", superseded_by=("missing",), applies_to=("src",))
    catalog = SimpleNamespace(published=AsyncMock(return_value=(a, b, draft, old)))
    from strata.models import ProbeDesignConstraintsRequest

    request = ProbeDesignConstraintsRequest(
        file_paths=("src/auth/x", "src/authz/x", "lib/a/x.py")
    )
    path = tmp_path / "probe.yaml"
    path.write_text("mappings: [{paths: ['lib/**/*.py'], doc_ids: ['b']}]\n")
    response = await probe(catalog, request, path)
    assert response.status is StrataStatus.OK
    assert [(c.doc_id, c.matched_paths) for c in response.constraints] == [
        ("a", ("src/auth/x",)),
        ("b", ("lib/a/x.py",)),
    ]
    assert (await probe(catalog, request, None)).constraints == response.constraints[:1]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "active", "history"])
async def test_see_also_respects_mode_roles_and_per_call_settings(mode):
    a = record("a", see_also=("draft", "b"))
    b = record("b", see_also=("third",))
    draft = record("draft", doc_status="draft")
    third = record("third")
    search = search_fixture((a, b, draft, third), (a,))
    result = await answer(
        search, mode=mode, include_alternatives=False, token_budget=100
    )
    ids = {item.doc_id for item in result.evidences}
    assert ids == ({"a", "b", "draft"} if mode == "history" else {"a", "b"})
    assert all(
        call.args[2:4] == (("normative",), 0.35)
        for call in search.parents.await_args_list
    )
    assert search.parents.await_count == 2
    assert all(
        item.recall_reason == "see_also_1hop"
        for item in result.evidences
        if item.doc_id != "a"
    )


@pytest.mark.asyncio
async def test_successor_walk_uses_current_terminal_and_caps_depth():
    a = record("a", doc_status="superseded", superseded_by=("a", "b", "missing"))
    b = record("b", doc_status="draft", superseded_by=("c",))
    c = record("c", see_also=("b",))
    search = search_fixture((a, b, c), (a,))
    result = await answer(search)
    assert [(item.doc_id, item.recall_reason) for item in result.evidences] == [
        ("c", "superseded_by")
    ]
    chain = tuple(
        record(str(i), doc_status="superseded", superseded_by=(str(i + 1),))
        for i in range(6)
    )
    final = record("6")
    assert not service.current_replacements(
        chain[:1], {doc.doc_id: doc for doc in (*chain, final)}
    )
    # A nonempty hit set with only inapplicable documents yields the 4A status.
    search = search_fixture((a, b), (a,))
    failure = await answer(search)
    assert (
        failure.status is StrataStatus.EXPIRED_OR_DRAFT_ONLY and failure.evidences == ()
    )
    history = await answer(search, mode="history")
    assert history.evidences[0].doc_id == "a" and not history.evidences[0].is_current


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old_path", "guide_path", "reference"),
    [
        ("old.md", "guide.md", "./new.md"),
        ("adr/old.md", "adr/guide.md", "../new.md"),
    ],
)
async def test_unresolved_relative_relationships_do_not_expand_matching_ids(
    tmp_path, old_path, guide_path, reference
):
    doc(tmp_path, old_path, "Historical rule.", id="old", superseded_by=reference)
    doc(tmp_path, guide_path, "Current reference.", id="guide", see_also=reference)
    doc(tmp_path, "elsewhere.md", "Unrelated rule.", id="new.md")
    published = {
        parsed.metadata.doc_id: record(
            parsed.metadata.doc_id, **parsed.metadata.model_dump()
        )
        for parsed in scan_documents(tmp_path).admitted
    }
    # A previously published ID in the now-reserved namespace must also be ignored.
    published["./new.md"] = record("./new.md", file_path="legacy.md")
    old, guide = published["old"], published["guide"]
    assert old.superseded_by == guide.see_also == ("./new.md",)
    assert old.doc_status == "superseded"

    search = search_fixture(tuple(published.values()), (old,))
    result = await answer(search)
    assert result.status is StrataStatus.EXPIRED_OR_DRAFT_ONLY
    assert result.evidences == ()
    search.parents.assert_awaited_once()

    search = search_fixture(tuple(published.values()), (guide,))
    result = await answer(search)
    assert result.status is StrataStatus.OK
    assert [evidence.doc_id for evidence in result.evidences] == ["guide"]
    search.parents.assert_awaited_once()


def test_parent_budget_is_atomic_first_over_and_later_overflow():
    a, b, c = (
        parent(record(name), text=text).item
        for name, text in (
            ("a", "a" * 60),
            ("b", "b" * 90),
            ("c", "c" * 40),
        )
    )
    counter = SimpleNamespace(count_tokens=len)
    assert assemble_atomic_budget((a, b, c), 100, counter) == (a, c)
    assert assemble_atomic_budget((a, c), 59, counter) == ()
    for invalid in (-1, 99, 16001, True, "100"):
        with pytest.raises(ValidationError):
            QueryDesignContextRequest(
                decision_question="Decision?", token_budget=invalid
            )
    assert (
        QueryDesignContextRequest(
            decision_question="Decision?", token_budget=16000
        ).token_budget
        == 16000
    )


def _candidate(doc, text, suffix="a"):
    return RetrievalCandidate(
        chunk_id="chunk_" + suffix * 64,
        document_id=doc.physical_document_id,
        revision_id=doc.physical_revision_id,
        chunk_type=RetrievalChunkType.TEXT_CHILD,
        parent_id="chunk_" + "p" * 64,
        retrieval_text=text,
        scores=CandidateScores(),
    )


def _recall_search(*, behavior="ok"):
    doc = record("a")
    child = _candidate(doc, "㍑" * 1024)
    anchor = ChunkAnchor(
        chunk_id=child.chunk_id,
        parent_id=child.parent_id,
        chunk_type="child",
        section_path="Contract",
        section_role="normative",
        content_sha256=content_hash(child.retrieval_text.encode()),
        line_start=1,
        line_end=1,
    )
    tail = _candidate(doc, "unrated tail", "b")
    catalog = SimpleNamespace(
        published=AsyncMock(return_value=(doc,)),
        visible_anchors=AsyncMock(return_value={child.chunk_id: (doc, anchor)}),
    )
    provider = SimpleNamespace(score=AsyncMock(return_value=(0.8,)))
    tokenizers = SimpleNamespace(
        bge_pair=Mock(return_value=8193 if behavior == "too-long" else 8192),
        qwen=SimpleNamespace(encode=lambda text, **_: range(len(text))),
    )
    search = PersonalSearch(catalog, object(), object(), provider, tokenizers)
    dense = RetrievalBranchResult(
        branch=RetrievalBranch.DENSE,
        status=RetrievalBranchStatus.UNAVAILABLE
        if behavior == "unavailable"
        else RetrievalBranchStatus.OK,
        candidates=() if behavior == "unavailable" else (child,),
    )
    bm25 = RetrievalBranchResult(
        branch=RetrievalBranch.BM25,
        status=RetrievalBranchStatus.EMPTY,
        candidates=(),
    )
    search.hybrid = SimpleNamespace(
        retrieve=AsyncMock(return_value=SimpleNamespace(dense=dense, bm25=bm25))
    )
    if behavior == "degraded":
        search.reranker.rerank = AsyncMock(
            return_value=CandidatePool(
                candidates=(child,),
                ordering=CandidateOrdering.RRF,
                retrieval_mode=RetrievalMode.HYBRID,
                degraded=True,
            )
        )
    elif behavior == "unscored-tail":
        scored = child.model_copy(update={"scores": CandidateScores(rerank_score=0.8)})
        search.reranker.rerank = AsyncMock(
            return_value=CandidatePool(
                candidates=(scored, tail),
                ordering=CandidateOrdering.RERANKER,
                retrieval_mode=RetrievalMode.HYBRID,
                degraded=False,
            )
        )
    return search, doc, child, provider, tokenizers


@pytest.mark.asyncio
@pytest.mark.parametrize("behavior", ["too-long", "unavailable", "degraded"])
async def test_provider_failures_and_actual_rerank_pairs_return_empty_error(behavior):
    search, _, child, provider, tokens = _recall_search(behavior=behavior)
    result = await answer(search)
    assert result.status is StrataStatus.SERVICE_ERROR and result.evidences == ()
    if behavior == "too-long":
        tokens.bge_pair.assert_called_once_with(
            "What does policy allow?", child.retrieval_text
        )
    provider.score.assert_not_awaited()


@pytest.mark.asyncio
async def test_ranked_unscored_tail_is_skipped():
    search, doc, child, _, _ = _recall_search(behavior="unscored-tail")
    result = await search._rank(
        QueryDesignContextRequest(decision_question="Decision?"), (doc,), ("normative",)
    )
    assert [candidate.chunk_id for candidate in result] == [child.chunk_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_pool", [False, True])
async def test_normal_empty_and_below_threshold_are_insufficient(empty_pool):
    search, _, _, provider, tokens = _recall_search()
    if empty_pool:
        search.hybrid.retrieve.return_value.dense = RetrievalBranchResult(
            branch=RetrievalBranch.DENSE,
            status=RetrievalBranchStatus.EMPTY,
            candidates=(),
        )
    else:
        provider.score.return_value = (0.349,)
    result = await answer(search)
    assert (
        result.status is StrataStatus.INSUFFICIENT_EVIDENCE and result.evidences == ()
    )
    assert provider.score.await_count == (0 if empty_pool else 1)
    if empty_pool:
        tokens.bge_pair.assert_not_called()
        search.catalog.visible_anchors.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tampered", [False, True])
async def test_parent_is_returned_whole_with_pg_verified_provenance(tampered):
    search, doc, child, _, _ = _recall_search()
    parent_id = child.parent_id
    text = "A complete parent.\nSecond line."
    anchor = ChunkAnchor(
        chunk_id=parent_id,
        parent_id=None,
        chunk_type="parent",
        section_path="Contract",
        section_role="normative",
        content_sha256=content_hash(text.encode()),
        line_start=9,
        line_end=10,
    )
    children = search.catalog.visible_anchors.return_value
    search.catalog.visible_anchors.side_effect = [children, {parent_id: (doc, anchor)}]
    search.parent_context.expand = AsyncMock(
        return_value=(
            SimpleNamespace(
                context_id=parent_id,
                document_id=doc.physical_document_id,
                revision_id=doc.physical_revision_id,
                content=text.rstrip(".") if tampered else text,
                provenance=SimpleNamespace(section_path=("Contract",)),
            ),
        )
    )
    result = await answer(search)
    if tampered:
        assert result.status is StrataStatus.SERVICE_ERROR and not result.evidences
    else:
        (item,) = result.evidences
        assert result.status is StrataStatus.OK and item.content == text
        assert (item.line_start, item.line_end, item.content_sha256) == (
            9,
            10,
            doc.content_sha256,
        )
