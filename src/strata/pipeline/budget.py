"""Select and budget complete canonical parent sections."""

from collections.abc import Sequence
from functools import lru_cache
from typing import Protocol

from atlasrag.providers.embedding.qwen import QWEN_MODEL_ID, QWEN_REVISION

from strata.models import FrozenModel, ParentRef, RankedParentEvidence, ScoredChild


class TokenCounter(Protocol):
    def count_tokens(self, text: str) -> int: ...


class _Tokenizer(Protocol):
    def encode(self, text: str, *, add_special_tokens: bool) -> Sequence[int]: ...


@lru_cache(maxsize=1)
def _qwen_tokenizer() -> _Tokenizer:
    from huggingface_hub import snapshot_download
    from transformers import AutoTokenizer  # type: ignore[attr-defined,import-untyped]

    snapshot = snapshot_download(
        repo_id=QWEN_MODEL_ID,
        revision=QWEN_REVISION,
        local_files_only=True,
        allow_patterns=[
            "tokenizer.json",
            "tokenizer_config.json",
            "vocab.json",
            "merges.txt",
            "special_tokens_map.json",
            "added_tokens.json",
        ],
    )
    return AutoTokenizer.from_pretrained(snapshot, local_files_only=True)


class QwenLocalTokenCounter:
    def count_tokens(self, text: str) -> int:
        return len(_qwen_tokenizer().encode(text, add_special_tokens=False))


def select_parent_refs(
    scored_children: Sequence[ScoredChild], *, min_score: float
) -> tuple[tuple[ParentRef, float], ...]:
    best: dict[tuple[str, str, str], ScoredChild] = {}
    for child in scored_children:
        if child.rerank_score < min_score:
            continue
        key = (child.document_id, child.revision_id, child.parent_id)
        existing = best.get(key)
        if existing is None or child.rerank_score > existing.rerank_score:
            best[key] = child
    ranked = sorted(
        best.values(), key=lambda c: (-c.rerank_score, c.doc_id, c.parent_id)
    )
    return tuple(
        (
            ParentRef(
                document_id=c.document_id,
                revision_id=c.revision_id,
                parent_id=c.parent_id,
                observation_id=c.observation_id,
            ),
            c.rerank_score,
        )
        for c in ranked
    )


_RECALL_PRIORITY = {"direct_match": 0, "superseded_by": 1, "see_also_1hop": 2}


def merge_and_rank_parents(
    parents: Sequence[RankedParentEvidence],
) -> tuple[RankedParentEvidence, ...]:
    best: dict[tuple[str, str, str], RankedParentEvidence] = {}
    for parent in parents:
        ref = parent.ref
        key = (ref.document_id, ref.revision_id, ref.parent_id)
        old = best.get(key)
        if old is None:
            best[key] = parent
            continue
        if old.ref != ref or old.dependency != parent.dependency:
            raise ValueError("inconsistent parent identity")
        reason = min(
            (old.item.recall_reason, parent.item.recall_reason),
            key=_RECALL_PRIORITY.__getitem__,
        )
        winner = parent if parent.score > old.score else old
        best[key] = winner.model_copy(
            update={
                "item": winner.item.model_copy(update={"recall_reason": reason}),
            }
        )
    return tuple(
        sorted(best.values(), key=lambda p: (-p.score, p.item.doc_id, p.ref.parent_id))
    )


class BudgetAssemblyResult(FrozenModel):
    selected: tuple[RankedParentEvidence, ...]
    first_parent_exceeded: bool = False
    rejected_first: RankedParentEvidence | None = None


def assemble_atomic_budget(
    parents: Sequence[RankedParentEvidence],
    *,
    token_budget: int,
    token_counter: TokenCounter,
    max_parents: int = 3,
) -> BudgetAssemblyResult:
    if token_budget < 1 or not 1 <= max_parents <= 3:
        raise ValueError("invalid parent budget")
    selected: list[RankedParentEvidence] = []
    remaining = token_budget
    for position, parent in enumerate(parents):
        tokens = token_counter.count_tokens(parent.item.content)
        if type(tokens) is not int or tokens < 0:
            raise ValueError("invalid token count")
        if tokens > remaining:
            if position == 0:
                return BudgetAssemblyResult(
                    selected=(), first_parent_exceeded=True, rejected_first=parent
                )
            continue
        selected.append(parent)
        remaining -= tokens
        if len(selected) == max_parents:
            break
    return BudgetAssemblyResult(selected=tuple(selected))
