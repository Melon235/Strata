"""Project identical editable scope into native and Oracle inputs."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import Field

from eval.oracle.bank import Artifact, _Record
from eval.p24_followup.scoped_inputs import ScopedInput
from eval.pilot.protocol import checksum


class Mode(_Record):
    path: str
    mode: Literal["0644", "0755"]


class Parent(_Record):
    article: Artifact
    source: Literal["upstream", "synthetic"]
    label: str = Field(min_length=1, max_length=240)


@dataclass(frozen=True, repr=False)
class ExactScope(ScopedInput):
    @property
    def scope(self) -> bytes:
        return (
            super().scope.rstrip(b"\n")
            + b" Edit the listed existing files' contents only. "
            b"Do not rename, delete, or change the permissions of any file.\n\n"
        )


@dataclass(frozen=True, repr=False)
class InputPair:
    native: ExactScope
    oracle: ExactScope

    @classmethod
    def build(
        cls,
        prompt: bytes,
        editable: tuple[str, ...],
        parents: tuple[Parent, ...],
        root: Path,
    ) -> InputPair:
        if not parents or len({parent.article for parent in parents}) != len(parents):
            raise ValueError("Oracle requires distinct complete parent attachments")
        additions = [b"\n\nEngineering design context\n"]
        for parent in parents:
            block = parent.article.verified(root).read_bytes()
            if not block.startswith(b"#") or not block.endswith(b"\n") or not parent.label.isprintable():
                raise ValueError("expected a complete design parent and a single source label")
            block.decode("utf-8")
            additions.extend(
                (b"\nSource: ", parent.label.encode("utf-8"), b"\n\n", block)
            )
        return cls(
            ExactScope(prompt, editable),
            ExactScope(prompt + b"".join(additions), editable),
        )

    def hashes(self) -> dict[str, str]:
        return {
            "native": checksum(self.native.prompt),
            "oracle": checksum(self.oracle.prompt),
            "scope": checksum(self.native.scope),
        }
