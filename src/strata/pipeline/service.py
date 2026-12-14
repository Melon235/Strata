"""Deterministic applicability, relationship expansion and parent assembly."""

import asyncio
import logging
from collections import deque
from collections.abc import Sequence

from atlasrag.domain.errors import CanonicalDataError

from strata.models import (
    QueryDesignContextRequest,
    QueryDesignContextResponse,
    SectionRole,
    StoredDocument,
    StrataStatus,
)
from strata.paths import is_explicit_relative_path
from strata.pipeline.budget import assemble_atomic_budget
from strata.pipeline.retrieval import PersonalSearch, RankedParent

_LOG = logging.getLogger(__name__)
_REASONS = {"direct_match": 0, "superseded_by": 1, "see_also_1hop": 2}


def current_replacements(
    roots: Sequence[StoredDocument],
    published: dict[str, StoredDocument],
) -> tuple[StoredDocument, ...]:
    queue = deque((target, 1) for root in roots for target in root.superseded_by)
    seen = {root.doc_id for root in roots}
    result = []
    while queue:
        target, depth = queue.popleft()
        if (
            depth > 5
            or is_explicit_relative_path(target)
            or target in seen
            or target not in published
        ):
            continue
        seen.add(target)
        doc = published[target]
        if doc.is_current:
            result.append(doc)
        else:
            queue.extend((successor, depth + 1) for successor in doc.superseded_by)
    return tuple(result)


def _unique_parents(parents: Sequence[RankedParent]) -> tuple[RankedParent, ...]:
    best: dict[str, RankedParent] = {}
    for parent in sorted(
        parents, key=lambda p: (-p.score, _REASONS[p.item.recall_reason], p.parent_id)
    ):
        best.setdefault(parent.parent_id, parent)
    return tuple(best.values())


async def query(
    search: PersonalSearch,
    request: QueryDesignContextRequest,
    *,
    threshold: float,
    include_alternatives: bool,
    token_budget: int,
) -> QueryDesignContextResponse:
    try:
        visible = {doc.doc_id: doc for doc in await search.catalog.published()}
        roles: tuple[SectionRole, ...] = (
            ("normative", "rejected_alternatives")
            if include_alternatives
            else ("normative",)
        )
        direct = await search.parents(
            request, tuple(visible.values()), roles, threshold, "direct_match"
        )
        if not direct:
            return QueryDesignContextResponse(status=StrataStatus.INSUFFICIENT_EVIDENCE)
        historical = request.mode == "history"
        selected = list(
            direct
            if historical
            else (parent for parent in direct if parent.item.is_current)
        )
        if not historical:
            rejected = tuple(
                visible[parent.item.doc_id]
                for parent in direct
                if not parent.item.is_current
            )
            substitutes = current_replacements(rejected, visible)
            if substitutes:
                selected.extend(
                    await search.parents(
                        request, substitutes, roles, threshold, "superseded_by"
                    )
                )
            if not selected:
                return QueryDesignContextResponse(
                    status=StrataStatus.EXPIRED_OR_DRAFT_ONLY
                )
        related = dict.fromkeys(
            target
            for parent in selected
            for target in visible[parent.item.doc_id].see_also
        )
        neighbors = tuple(
            visible[target]
            for target in related
            if not is_explicit_relative_path(target)
            and target in visible
            and (historical or visible[target].is_current)
        )
        if neighbors:
            selected.extend(
                await search.parents(
                    request, neighbors, roles, threshold, "see_also_1hop"
                )
            )

        parents = tuple(parent.item for parent in _unique_parents(selected))
        evidence = await asyncio.to_thread(
            assemble_atomic_budget, parents, token_budget, search.parent_counter
        )
        if not evidence:
            return QueryDesignContextResponse(status=StrataStatus.INSUFFICIENT_EVIDENCE)
        latest = {doc.doc_id: doc for doc in await search.catalog.published()}
        if any(latest.get(item.doc_id) != visible[item.doc_id] for item in evidence):
            raise CanonicalDataError
        return QueryDesignContextResponse(status=StrataStatus.OK, evidences=evidence)
    except Exception as exc:  # noqa: BLE001 - public tool returns only stable failure status.
        _LOG.warning("Personal retrieval failed (%s)", type(exc).__name__)
        return QueryDesignContextResponse(status=StrataStatus.SERVICE_ERROR)
