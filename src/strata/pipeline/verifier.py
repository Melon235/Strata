"""Constrain optional external verification to selected current parents."""

import asyncio
from collections.abc import Mapping, Sequence
from typing import Annotated, Protocol

from pydantic import Field, StrictBool

from strata.models import (
    EvidenceItem,
    FrozenModel,
    KepId,
    Nonblank,
    RankedParentEvidence,
    StrataStatus,
    extract_all_kep_references,
)

MAX_EXCERPT_CHARS = 240
_MAX_CONFLICT_POINT_CHARS = 1024
_Excerpt = Annotated[Nonblank, Field(max_length=MAX_EXCERPT_CHARS)]


class VerifierUnavailableError(RuntimeError):
    """The optional verifier failed or returned an invalid judgement."""


class VerifierParent(FrozenModel):
    parent_id: Nonblank
    doc_id: KepId
    section_path: Nonblank
    content: Nonblank


class LlmVerifierClient(Protocol):
    async def verify(
        self,
        *,
        decision_question: str,
        parents: tuple[VerifierParent, ...],
        timeout_sec: float,
    ) -> tuple[Mapping[str, object], int]: ...


class VerifierJudgement(FrozenModel):
    answers_question: StrictBool
    conflict_detected: StrictBool
    conflict_summary: (
        Annotated[Nonblank, Field(max_length=_MAX_CONFLICT_POINT_CHARS)] | None
    )
    kept_parent_ids: Annotated[tuple[Nonblank, ...], Field(max_length=3)]
    conflict_excerpts: tuple[_Excerpt, _Excerpt] | None = None


class VerificationResult(FrozenModel):
    status: StrataStatus
    evidences: tuple[EvidenceItem, ...] = ()
    conflict_summary: str | None = None
    verifier_tokens: int = 0


def validate_verifier_output(
    payload: Mapping[str, object],
    selected: Sequence[RankedParentEvidence],
    *,
    tokens: int,
) -> VerificationResult:
    try:
        judgement = VerifierJudgement.model_validate(payload)
    except ValueError as exc:
        raise VerifierUnavailableError from exc
    by_id = {parent.ref.parent_id: parent.item for parent in selected}
    ids = judgement.kept_parent_ids
    if (
        type(tokens) is not int
        or tokens < 0
        or len(by_id) != len(selected)
        or len(set(ids)) != len(ids)
        or not set(ids).issubset(by_id)
        or not all(item.is_current_at_target for item in by_id.values())
    ):
        raise VerifierUnavailableError
    if judgement.conflict_detected:
        if len(ids) != 2 or judgement.conflict_summary is None:
            raise VerifierUnavailableError
        kept = (by_id[ids[0]], by_id[ids[1]])
        excerpts = judgement.conflict_excerpts
        if excerpts is None:
            excerpts = (
                kept[0].content[:MAX_EXCERPT_CHARS],
                kept[1].content[:MAX_EXCERPT_CHARS],
            )
        if any(
            excerpt not in item.content
            for item, excerpt in zip(kept, excerpts, strict=True)
        ):
            raise VerifierUnavailableError
        summary = "\n\n".join(
            (
                *(
                    f"{item.doc_id} · {item.section_path}\n{excerpt}"
                    for item, excerpt in zip(kept, excerpts, strict=True)
                ),
                judgement.conflict_summary,
            )
        )
        if not extract_all_kep_references(summary).issubset(
            {item.doc_id for item in kept}
        ):
            raise VerifierUnavailableError
        if judgement.answers_question:
            return VerificationResult(
                status=StrataStatus.CONFLICT_DETECTED,
                evidences=kept,
                conflict_summary=summary,
                verifier_tokens=tokens,
            )
    elif (
        judgement.conflict_summary is not None
        or judgement.conflict_excerpts is not None
    ):
        raise VerifierUnavailableError
    if not judgement.answers_question or not ids:
        return VerificationResult(
            status=StrataStatus.INSUFFICIENT_EVIDENCE, verifier_tokens=tokens
        )
    return VerificationResult(
        status=StrataStatus.OK,
        verifier_tokens=tokens,
        evidences=tuple(
            parent.item for parent in selected if parent.ref.parent_id in ids
        ),
    )


async def verify_parents(
    client: LlmVerifierClient,
    *,
    decision_question: str,
    parents: tuple[RankedParentEvidence, ...],
    timeout_sec: float,
) -> VerificationResult:
    try:
        payload, tokens = await asyncio.wait_for(
            client.verify(
                decision_question=decision_question,
                timeout_sec=timeout_sec,
                parents=tuple(
                    VerifierParent(
                        parent_id=parent.ref.parent_id,
                        doc_id=parent.item.doc_id,
                        section_path=parent.item.section_path,
                        content=parent.item.content,
                    )
                    for parent in parents
                ),
            ),
            timeout=timeout_sec,
        )
        return validate_verifier_output(payload, parents, tokens=tokens)
    except VerifierUnavailableError:
        raise
    except Exception as exc:
        raise VerifierUnavailableError from exc
