"""The private bank format and its artifact integrity checks."""

from __future__ import annotations

import hashlib
from pathlib import Path, PurePosixPath
from stat import S_IMODE
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

_REPO_ROOT = Path(__file__).resolve().parents[2]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
CaseID = Annotated[str, Field(pattern=r"^Q[0-9]{2}$")]


def relative_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if (
        not path.parts
        or path.is_absolute()
        or path.as_posix() != value
        or any(part.casefold() in {"..", ".git", ".gitmodules"} for part in path.parts)
        or any(char in value for char in ("\\", "\0", "\r", "\n"))
    ):
        raise ValueError("invalid relative artifact path")
    return path


def regular_file(root: Path, name: str) -> Path:
    candidate = root.joinpath(relative_path(name))
    if candidate.resolve(strict=True) != candidate or not candidate.is_file():
        raise ValueError("expected a regular file inside the root without links")
    return candidate


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Artifact(_Record):
    path: str
    sha256: Digest

    @classmethod
    def capture(cls, root: Path, name: str) -> Self:
        path = regular_file(root, name)
        with path.open("rb") as handle:
            checksum = hashlib.file_digest(handle, "sha256").hexdigest()
        return cls(path=name, sha256=checksum)

    def verified(self, root: Path) -> Path:
        if self.capture(root, self.path).sha256 != self.sha256:
            raise ValueError("artifact digest does not match the bank")
        return root / self.path


class Toolchain(_Record):
    image: Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
    platform: Literal["linux/amd64", "linux/arm64"]
    go_version: Annotated[str, Field(pattern=r"^go[0-9]+\.[0-9]+\.[0-9]+$")]

    @property
    def cache_path(self) -> Path:
        return Path(self.platform.replace("/", "-")) / self.image.removeprefix(
            "sha256:"
        )


class TestGroup(_Record):
    package: Annotated[str, Field(min_length=1)]
    run: Annotated[str, Field(min_length=1)] | None
    expected: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        if self.package.startswith("-") or any(char.isspace() for char in self.package):
            raise ValueError("expected a Go import path")
        if len(set(self.expected)) != len(self.expected) or not all(
            name.startswith(("Test", "Example", "Fuzz")) and all(name.split("/"))
            for name in self.expected
        ):
            raise ValueError("expected unique names of tests or subtests")
        return self


class HiddenFile(_Record):
    destination: str
    artifact: Artifact


class Case(_Record):
    id: CaseID
    category: Literal["A", "B", "C"]
    toolchain: Toolchain
    snapshot: Artifact
    prompt: Artifact
    provenance: Artifact
    evidence_files: tuple[Artifact, ...] = Field(min_length=2)
    reference_patch: Artifact
    wrong_patch: Artifact
    allowed: tuple[str, ...] = Field(min_length=1)
    public: TestGroup
    hidden: TestGroup
    hidden_files: tuple[HiddenFile, ...] = Field(min_length=1)

    def assets(self) -> tuple[Artifact, ...]:
        return (
            self.snapshot,
            self.prompt,
            self.provenance,
            *self.evidence_files,
            self.reference_patch,
            self.wrong_patch,
            *(file.artifact for file in self.hidden_files),
        )

    @model_validator(mode="after")
    def validate_paths(self) -> Self:
        if (
            self.public.run is not None
            or self.hidden.run is None
            or self.public.package != self.hidden.package
        ):
            raise ValueError("expected full public package and selected hidden tests")
        paths = set(self.allowed)
        if len(paths) != len(self.allowed):
            raise ValueError("duplicate editable path")
        for path in paths:
            _validate_go_file(path, test=False)
        destinations = {item.destination for item in self.hidden_files}
        if len(destinations) != len(self.hidden_files):
            raise ValueError("duplicate hidden destination")
        for path in destinations:
            _validate_go_file(path, test=True)
        return self


def _validate_go_file(name: str, *, test: bool) -> None:
    path = relative_path(name)
    if (
        path.suffix != ".go"
        or path.name.endswith("_test.go") != test
        or any(
            part.startswith(".") or part in {"testdata", "vendor"}
            for part in path.parts
        )
        or any(char.isspace() for char in name)
    ):
        raise ValueError("expected a Go implementation path or a hidden test path")


class Bank(_Record):
    version: Literal[2]
    cases: tuple[Case, ...] = Field(min_length=3, max_length=5)

    @model_validator(mode="after")
    def validate_cases(self) -> Self:
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("duplicate case ID")
        if {case.category for case in self.cases} != {"A", "B", "C"}:
            raise ValueError("the bank must cover all three categories")
        return self


def private_root(directory: Path) -> Path:
    root = directory.resolve(strict=True)
    if (
        root.is_relative_to(_REPO_ROOT)
        or not root.is_dir()
        or S_IMODE(root.stat().st_mode) != 0o700
    ):
        raise ValueError(
            "use a private bank directory outside the repository with mode 0700"
        )
    return root


def open_bank(directory: Path) -> tuple[Path, Bank, bytes]:
    root = private_root(directory)
    manifest = regular_file(root, "bank.json").read_bytes()
    return root, Bank.model_validate_json(manifest), manifest
