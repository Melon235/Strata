"""Local, revision-pinned tokenization and complete-parent budgeting."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from strata.models import EvidenceItem


class Tokenizer(Protocol):
    def encode(
        self, text: str, text_pair: str | None = None, *, add_special_tokens: bool
    ) -> Sequence[int]: ...


@dataclass(frozen=True)
class LocalTokenizers:
    qwen: Tokenizer
    bge: Tokenizer

    def qwen_input(self, text: str) -> int:
        return len(self.qwen.encode(text, add_special_tokens=True))

    def bge_input(self, text: str) -> int:
        return len(self.bge.encode(text, add_special_tokens=True))

    def bge_pair(self, question: str, child: str) -> int:
        return len(self.bge.encode(question, child, add_special_tokens=True))


@dataclass(frozen=True)
class QwenLocalTokenCounter:
    tokenizer: Tokenizer

    def count_tokens(self, text: str) -> int:
        return len(self.tokenizer.encode(text, add_special_tokens=False))


def load_tokenizers() -> LocalTokenizers:
    from atlasrag.providers.embedding.qwen import QWEN_MODEL_ID, QWEN_REVISION
    from atlasrag.providers.reranker.bge import (
        BGE_RERANKER_MODEL_ID,
        BGE_RERANKER_REVISION,
    )
    from huggingface_hub import snapshot_download
    from transformers import AutoTokenizer  # type: ignore[attr-defined,import-untyped]

    def load(model_id: str, revision: str) -> Tokenizer:
        directory = snapshot_download(
            repo_id=model_id,
            revision=revision,
            local_files_only=True,
            allow_patterns=[
                "tokenizer.json",
                "tokenizer_config.json",
                "vocab.json",
                "merges.txt",
                "special_tokens_map.json",
                "added_tokens.json",
                "sentencepiece.bpe.model",
                "config.json",
            ],
        )
        return AutoTokenizer.from_pretrained(
            directory, local_files_only=True, trust_remote_code=False
        )

    return LocalTokenizers(
        load(QWEN_MODEL_ID, QWEN_REVISION),
        load(BGE_RERANKER_MODEL_ID, BGE_RERANKER_REVISION),
    )


class TokenCounter(Protocol):
    def count_tokens(self, text: str) -> int: ...


def assemble_atomic_budget(
    parents: Sequence[EvidenceItem], budget: int, counter: TokenCounter
) -> tuple[EvidenceItem, ...]:
    selected: list[EvidenceItem] = []
    for i, parent in enumerate(parents):
        tokens = counter.count_tokens(parent.content)
        if tokens > budget:
            if i == 0:
                return ()
            continue
        selected.append(parent)
        budget -= tokens
        if len(selected) == 3:
            break
    return tuple(selected)
