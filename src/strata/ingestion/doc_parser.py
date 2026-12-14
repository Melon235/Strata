"""Preflight personal Markdown and preserve canonical section and child anchors."""

from __future__ import annotations

import hashlib
import logging
import posixpath
import re
import stat
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Hashable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Literal

import yaml  # type: ignore[import-untyped]
from atlasrag.domain.enums import SourceType
from atlasrag.domain.errors import SourceMutationError
from atlasrag.domain.ingestion.chunks import (
    ChunkingStrategy,
    ChunkRecord,
    ChunkType,
    ElementSpan,
    RetrievalRole,
    TextChildProvenance,
    TextParentProvenance,
    build_canonical_chunk,
)
from atlasrag.domain.ingestion.document import DocumentContainer, ParseInfo
from atlasrag.domain.ingestion.document import DocumentMetadata as CanonicalMetadata
from atlasrag.domain.ingestion.elements import (
    build_canonical_element,
    normalize_canonical_text,
)
from atlasrag.domain.ingestion.enums import ElementType, ParseOutcome, ParseReliability
from atlasrag.domain.ingestion.source import (
    CandidateBuildContext,
    CanonicalSource,
    SourceFile,
)
from atlasrag.domain.ingestion.validation import ValidationOutcome
from atlasrag.providers.parsing.base import read_source_bytes, validate_parse_request
from atlasrag.services.ingestion.validation import validate_chunk_set

from strata.models import ChunkAnchor, DocStatus, DocumentMetadata, SectionRole
from strata.paths import (
    is_explicit_relative_path,
    matches_directory,
    matches_path,
    relative_path,
    validate_pattern,
)

PARSER_VERSION = "strata-personal-parser-v1"
CHUNKER_VERSION = "strata-personal-chunker-v1"
INDEX_CHILD_BYTES = 60_000
QWEN_CHILD_TOKENS = 7_800
BGE_CHILD_TOKENS = 5_500
_SKIP_DIRS = {"node_modules", "__pycache__", "vendor", "dist", "build", "target"}
_MD = {".md", ".markdown"}
_ALT = {
    "alternatives",
    "alternatives considered",
    "rejected alternatives",
    "considered options",
    "non-goals",
    "non goals",
    "out of scope",
    "trade-offs rejected",
    "备选方案",
    "否决方案",
    "非目标",
}
_HEADING = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*)|$)")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_BLANK_BREAK = re.compile(r"\n(?:[ \t]*\n)+")
_KEP_ALIAS = re.compile(r"(?:KEP-)?([0-9]+)", re.IGNORECASE)
_KEP_PATH = re.compile(r"/?keps/[^/]+/([0-9]+)(?:-[^/]+)?/?")
_STATUS: dict[DocStatus, set[str]] = {
    "active": {
        "active",
        "implemented",
        "implementable",
        "accepted",
        "approved",
        "final",
        "stable",
        "current",
    },
    "draft": {
        "draft",
        "proposed",
        "provisional",
        "wip",
        "rfc",
        "in-progress",
        "experimental",
    },
    "deprecated": {
        "deprecated",
        "rejected",
        "obsolete",
        "withdrawn",
        "archived",
        "replaced",
    },
    "superseded": {"superseded"},
}
_LOG = logging.getLogger(__name__)
Relation = Literal["see_also", "supersedes", "superseded_by"]


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Section:
    headings: tuple[str, ...]
    role: SectionRole
    first_line: int
    last_line: int
    text: str


@dataclass(frozen=True)
class ParsedDocument:
    metadata: DocumentMetadata
    raw: bytes
    sections: tuple[Section, ...]
    kep_number: str | None = None


@dataclass(frozen=True)
class ScanResult:
    root: Path
    admitted: tuple[ParsedDocument, ...]
    skipped: frozenset[str]
    excluded: frozenset[str]
    patterns: tuple[str, ...]

    def confirmed_missing(self, path: str) -> bool:
        parts = relative_path(path).split("/")
        if (
            path in self.skipped
            or path in self.excluded
            or _excluded(path, self.patterns)
            or any(item.metadata.file_path == path for item in self.admitted)
            or any(_default_skip(part) for part in parts[:-1])
            or any(
                prefix in self.excluded
                or _excluded(prefix, self.patterns)
                or any(matches_directory(pattern, prefix) for pattern in self.patterns)
                for prefix in ("/".join(parts[:i]) for i in range(1, len(parts)))
            )
        ):
            return False
        current = self.root
        for part in parts:
            current /= part
            try:
                current.lstat()
            except FileNotFoundError:
                return True
            except NotADirectoryError:
                return False
            _inside(self.root, current)
        return False


def _headings(lines: list[str]) -> Iterator[tuple[int, int, str]]:
    fence = ""
    for index, line in enumerate(lines):
        marker = _FENCE.fullmatch(line)
        if fence:
            if (
                marker
                and marker[1][0] == fence[0]
                and len(marker[1]) >= len(fence)
                and not marker[2].strip()
            ):
                fence = ""
        elif marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
        elif match := _HEADING.fullmatch(line):
            title = re.sub(r"(?:^|[ \t]+)#+[ \t]*$", "", match[2] or "")
            yield index, len(match[1]), " ".join(title.split())


def _sections(
    lines: list[str],
    headings: list[tuple[int, int, str]],
    offset: int,
    fallback: str,
) -> tuple[Section, ...]:
    result = []
    ancestry: list[tuple[int, str]] = []
    start = 0
    level = 0
    for stop, next_level, title in (*headings, (len(lines), 0, "")):
        first, last = start, stop
        while first < last and not lines[first].strip():
            first += 1
        while last > first and not lines[last - 1].strip():
            last -= 1
        if first < last and not (
            level > 0 and next_level > level and last == start + 1
        ):
            path = tuple(name for _, name in ancestry if name)
            role: SectionRole = (
                "rejected_alternatives"
                if any(name.casefold() in _ALT for name in path)
                else "normative"
            )
            result.append(
                Section(
                    headings=path or (fallback,),
                    role=role,
                    first_line=first + offset + 1,
                    last_line=last + offset,
                    text="\n".join(lines[first:last]),
                )
            )
        while ancestry and ancestry[-1][0] >= next_level:
            ancestry.pop()
        ancestry.append((next_level, title))
        start, level = stop, next_level
    return tuple(result)


class _UniqueKeySafeLoader(yaml.SafeLoader):
    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._checked_mappings: set[yaml.MappingNode] = set()

    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        # Check explicit keys before SafeLoader applies merge precedence.
        if node not in self._checked_mappings:
            seen: set[object] = set()
            for key_node, _ in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    key = (key_node.tag,)
                elif key_node.tag == "tag:yaml.org,2002:value":
                    key = key_node.value
                else:
                    key = self.construct_object(key_node)
                if isinstance(key, Hashable):
                    if key in seen:
                        raise ValueError(f"duplicate YAML key {key_node.value!r}")
                    seen.add(key)
            self._checked_mappings.add(node)
        super().flatten_mapping(node)


def _yaml_mapping(text: str, name: str) -> dict[str, object]:
    try:
        value = yaml.load(text, Loader=_UniqueKeySafeLoader)
    except ValueError as exc:
        raise ValueError(f"{name}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ValueError(f"{name}: invalid YAML metadata") from exc
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"{name}: expected a YAML mapping with string keys")
    return value


def _strings(value: object, field: str) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise ValueError(
            f"{field} must be a nonblank string or a list of nonblank strings"
        )
    return tuple(dict.fromkeys(item.strip() for item in value))


def _text(value: object, field: str, *, blank: bool = False) -> str:
    if not isinstance(value, str) or (not blank and not value.strip()) or "\0" in value:
        raise ValueError(
            f"{field} must be a string" + ("" if blank else " with nonblank content")
        )
    return value


def _status(data: dict[str, object], name: str) -> tuple[DocStatus, str]:
    raw = _text(data.get("status", "active"), "status")
    for status, aliases in _STATUS.items():
        if raw.strip().casefold() in aliases:
            return status, raw
    _LOG.warning("%s: unknown status %r; treating as draft", name, raw)
    return "draft", raw


def _id_for(path: PurePosixPath) -> str:
    if path.name.casefold() in {"readme.md", "readme.markdown"} and path.parent.parts:
        return path.parent.as_posix()
    return path.with_suffix("").as_posix()


def _parse(root: Path, path: Path, raw: bytes) -> ParsedDocument:
    rel = relative_path(path.relative_to(root).as_posix())
    text = normalize_canonical_text(raw.decode("utf-8"), allow_empty=True)
    lines = text.removesuffix("\n").split("\n")
    offset = 0
    data: dict[str, object] = {}
    kep_number = None
    if lines[0] == "---":
        stop = next(
            (i for i, line in enumerate(lines[1:], 1) if line in {"---", "..."}), None
        )
        if stop is None:
            raise ValueError("unclosed YAML frontmatter")
        data = _yaml_mapping("\n".join(lines[1:stop]), rel)
        offset = stop + 1
    elif path.name.casefold() == "readme.md":
        sidecar = path.with_name("kep.yaml")
        try:
            sidecar.lstat()
        except FileNotFoundError:
            pass
        else:
            data = _yaml_mapping(
                _read_file(root, sidecar).decode("utf-8"), str(sidecar)
            )
            if "kep-number" in data:
                number = data["kep-number"]
                if (
                    not isinstance(number, (str, int))
                    or isinstance(number, bool)
                    or not re.fullmatch(r"[0-9]+", str(number))
                ):
                    raise ValueError("kep-number must be a numeric KEP identifier")
                kep_number = str(number)
            data = {
                **data,
                "see_also": data.get("see-also", []),
                "supersedes": [
                    *_strings(data.get("supersedes", []), "supersedes"),
                    *_strings(data.get("replaces", []), "replaces"),
                ],
                "superseded_by": data.get("superseded-by", []),
                "version": data.get("latest-milestone", ""),
            }
    body = lines[offset:]
    headings = list(_headings(body))
    label = next(
        (title for _, level, title in headings if level == 1 and title), path.stem
    )
    doc_id = (
        f"KEP-{kep_number}"
        if kep_number is not None
        else _text(data.get("id", _id_for(PurePosixPath(rel))), "id")
    )
    if is_explicit_relative_path(doc_id):
        raise ValueError("id cannot start with './' or '../'")
    if (
        ("id" in data and len(doc_id) > 128)
        or doc_id != doc_id.strip()
        or any(ord(char) < 32 or ord(char) == 127 for char in doc_id)
    ):
        raise ValueError(
            "id must be nonblank and contain no control characters or surrounding whitespace"
        )
    status, raw_status = _status(data, rel)
    superseded_by = _strings(data.get("superseded_by", []), "superseded_by")
    metadata = DocumentMetadata(
        doc_id=doc_id,
        file_path=rel,
        content_sha256=content_hash(raw),
        title=_text(data.get("title", label), "title").strip(),
        doc_status="superseded" if superseded_by else status,
        raw_status=raw_status,
        version=_text(
            data.get(
                "version", data.get("milestone", data.get("latest_milestone", ""))
            ),
            "version",
            blank=True,
        ),
        applies_to=_strings(
            data.get("applies_to", data.get("paths", [])), "applies_to"
        ),
        see_also=_strings(data.get("see_also", []), "see_also"),
        supersedes=_strings(data.get("supersedes", []), "supersedes"),
        superseded_by=superseded_by,
    )
    return ParsedDocument(
        metadata,
        raw,
        _sections(body, [h for h in headings if h[1] <= 4], offset, label),
        kep_number,
    )


def _number(alias: str) -> str | None:
    match = _KEP_ALIAS.fullmatch(alias) or _KEP_PATH.fullmatch(alias)
    return (match[1].lstrip("0") or "0") if match else None


def _resolve_relations(
    documents: tuple[ParsedDocument, ...],
) -> tuple[ParsedDocument, ...]:
    ids = {doc.metadata.doc_id: doc.metadata.file_path for doc in documents}
    paths = {doc.metadata.file_path: doc.metadata.doc_id for doc in documents}
    aliases: dict[str, set[str]] = {}
    for doc in documents:
        number = _number(doc.kep_number or doc.metadata.doc_id) or _number(
            doc.metadata.file_path.removesuffix("/README.md")
        )
        if number is not None:
            aliases.setdefault(number, set()).add(doc.metadata.doc_id)

    def resolve(source: str, target: str) -> str:
        explicit_path = is_explicit_relative_path(target)
        found = {target} if not explicit_path and target in ids else set()
        normalized = target
        number = _number(target)
        if explicit_path:
            normalized = relative_path(
                posixpath.normpath(posixpath.join(posixpath.dirname(source), target))
            )
        elif not target.startswith("/") and target not in ids:
            normalized = relative_path(target)
        elif target.startswith("/") and number is None and not found:
            raise ValueError(f"{source}: invalid relation path {target!r}")
        if normalized in paths:
            found.add(paths[normalized])
        if number is not None:
            found.update(aliases.get(number, ()))
        if len(found) > 1:
            raise ValueError(
                f"{source}: ambiguous relation {target!r} targets {sorted(found)}"
            )
        if found:
            return next(iter(found))
        _LOG.warning("%s: unresolved relation %r", source, target)
        return f"./{normalized}" if explicit_path else normalized

    relations: tuple[Relation, ...] = ("see_also", "supersedes", "superseded_by")
    return tuple(
        replace(
            doc,
            metadata=doc.metadata.model_copy(
                update={
                    field: tuple(
                        dict.fromkeys(
                            resolve(doc.metadata.file_path, target)
                            for target in getattr(doc.metadata, field)
                        )
                    )
                    for field in relations
                }
            ),
        )
        for doc in documents
    )


def _inside(root: Path, path: Path) -> Path:
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise ValueError(f"path escapes document root: {path}")
    return resolved


def _read_file(root: Path, path: Path) -> bytes:
    target = _inside(root, path)
    if not stat.S_ISREG(target.stat().st_mode):
        raise ValueError(f"not a regular document file: {path}")
    return target.read_bytes()


def _default_skip(name: str) -> bool:
    return name.startswith(".") or name in _SKIP_DIRS


def _excluded(path: str, patterns: tuple[str, ...]) -> bool:
    return any(matches_path(pattern, path) for pattern in patterns)


def scan_documents(directory: Path, patterns: tuple[str, ...] = ()) -> ScanResult:
    root = directory.resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"document root is not a directory: {root}")
    for pattern in patterns:
        validate_pattern(pattern)
    admitted = []
    skipped: set[str] = set()
    excluded: set[str] = set()
    ids: dict[str, str] = {}

    def visit(folder: Path, ancestry: tuple[Path, ...]) -> None:
        for path in sorted(folder.iterdir()):
            rel = path.relative_to(root).as_posix()
            # A trailing-slash exclusion also suppresses the traversal itself.
            if _excluded(rel, patterns):
                excluded.add(rel)
                continue
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode) and (
                _default_skip(path.name)
                or any(matches_directory(p, rel) for p in patterns)
            ):
                excluded.add(rel)
                continue
            target = _inside(root, path)
            if target.is_dir():
                if (
                    _default_skip(path.name)
                    or any(
                        _default_skip(part) for part in target.relative_to(root).parts
                    )
                    or any(matches_directory(p, rel) for p in patterns)
                ):
                    excluded.add(rel)
                elif target in ancestry:
                    raise ValueError(f"cyclic directory symlink: {path}")
                else:
                    visit(path, (*ancestry, target))
            elif path.suffix.lower() in _MD:
                try:
                    raw = _read_file(root, path)
                    parsed = _parse(root, path, raw)
                except (OSError, ValueError) as exc:
                    raise ValueError(f"{rel}: {exc}") from exc
                if not parsed.sections:
                    skipped.add(rel)
                    continue
                existing = ids.setdefault(parsed.metadata.doc_id, rel)
                if existing != rel:
                    raise ValueError(
                        f"duplicate doc_id {parsed.metadata.doc_id!r}: {existing}, {rel}"
                    )
                admitted.append(parsed)

    visit(root, (root,))
    ordered = tuple(sorted(admitted, key=lambda doc: doc.metadata.file_path))
    return ScanResult(
        root,
        _resolve_relations(ordered),
        frozenset(skipped),
        frozenset(excluded),
        patterns,
    )


def _largest_fit(stops: range | list[int], fits: Callable[[int], bool]) -> int | None:
    lo, hi = 0, len(stops)
    while lo < hi:
        mid = (lo + hi) // 2
        if fits(stops[mid]):
            lo = mid + 1
        else:
            hi = mid
    return stops[lo - 1] if lo else None


def child_spans(
    text: str, qwen_count: Callable[[str], int], bge_count: Callable[[str], int]
) -> Iterator[tuple[int, int]]:
    newline_ends = [match.end() for match in re.finditer("\n", text)]
    start = 0
    for end in (*[match.end() for match in _BLANK_BREAK.finditer(text)], len(text)):
        while start < end:

            def fits(stop: int, begin: int = start) -> bool:
                piece = text[begin:stop]
                return (
                    len(piece.encode("utf-8")) <= INDEX_CHILD_BYTES
                    and qwen_count(piece) <= QWEN_CHILD_TOKENS
                    and bge_count(piece) <= BGE_CHILD_TOKENS
                )

            limit = min(start + INDEX_CHILD_BYTES, end)
            stop: int | None
            if limit == end and fits(end):
                stop = end
            else:
                first_newline = bisect_right(newline_ends, start)
                last_newline = bisect_right(newline_ends, limit)
                stop = _largest_fit(newline_ends[first_newline:last_newline], fits)
                if stop is None:
                    line_limit = (
                        newline_ends[first_newline] - 1
                        if first_newline < len(newline_ends)
                        else limit
                    )
                    stop = _largest_fit(
                        range(start + 1, min(limit, line_limit) + 1), fits
                    )
                    if stop is None and fits(start + 1):
                        stop = start + 1
                    if stop is None:
                        raise ValueError(
                            "one character exceeds the child indexing limits"
                        )
            yield start, stop
            start = stop


def canonical_chunks(
    parsed: ParsedDocument,
    materialized_path: str,
    document_id: str,
    revision_id: str,
    qwen_count: Callable[[str], int],
    bge_count: Callable[[str], int],
) -> tuple[DocumentContainer, tuple[ChunkRecord, ...], tuple[ChunkAnchor, ...]]:
    elements = tuple(
        build_canonical_element(
            document_id=document_id,
            revision_id=revision_id,
            element_type=ElementType.PARAGRAPH,
            order=i,
            content=section.text,
            section_path=section.headings,
        )
        for i, section in enumerate(parsed.sections)
    )
    document = DocumentContainer(
        document_id=document_id,
        revision_id=revision_id,
        source=CanonicalSource(
            relative_source_path=materialized_path,
            file_name="doc.md",
            source_type=SourceType.MD,
        ),
        metadata=CanonicalMetadata(),
        parse_info=ParseInfo(
            outcome=ParseOutcome.SUCCESS,
            reliability=ParseReliability.RELIABLE,
            parser_name="strata-personal",
            parser_version=PARSER_VERSION,
        ),
        elements=elements,
    )
    chunks: list[ChunkRecord] = []
    anchors: list[ChunkAnchor] = []
    for section, element in zip(parsed.sections, elements, strict=True):
        text = element.content
        parent = build_canonical_chunk(
            document_id=document_id,
            revision_id=revision_id,
            chunk_type=ChunkType.TEXT_PARENT,
            retrieval_role=RetrievalRole.CONTEXT_ONLY,
            chunking_strategy=ChunkingStrategy.STRUCTURE,
            raw_content=text,
            parent_id=None,
            order=len(chunks),
            section_path=element.section_path,
            provenance=TextParentProvenance(
                source_spans=(
                    ElementSpan(
                        element_id=element.element_id,
                        element_order=element.order,
                        char_start=0,
                        char_end=len(text),
                    ),
                )
            ),
        )
        chunks.append(parent)
        section_path = " > ".join(element.section_path)
        anchors.append(
            ChunkAnchor(
                chunk_id=parent.chunk_id,
                parent_id=None,
                chunk_type="parent",
                section_path=section_path,
                section_role=section.role,
                content_sha256=content_hash(text.encode()),
                line_start=section.first_line,
                line_end=section.last_line,
            )
        )
        newlines = [match.start() for match in re.finditer("\n", text)]
        for start, end in child_spans(text, qwen_count, bge_count):
            child = build_canonical_chunk(
                document_id=document_id,
                revision_id=revision_id,
                chunk_type=ChunkType.TEXT_CHILD,
                retrieval_role=RetrievalRole.RETRIEVABLE,
                chunking_strategy=ChunkingStrategy.RECURSIVE,
                raw_content=text[start:end],
                parent_id=parent.chunk_id,
                order=len(chunks),
                section_path=element.section_path,
                provenance=TextChildProvenance(
                    parent_char_start=start,
                    parent_char_end=end,
                    source_spans=(
                        ElementSpan(
                            element_id=element.element_id,
                            element_order=element.order,
                            char_start=start,
                            char_end=end,
                        ),
                    ),
                ),
            )
            chunks.append(child)
            anchors.append(
                ChunkAnchor(
                    chunk_id=child.chunk_id,
                    parent_id=parent.chunk_id,
                    chunk_type="child",
                    section_path=section_path,
                    section_role=section.role,
                    content_sha256=content_hash(child.raw_content.encode()),
                    line_start=section.first_line + bisect_left(newlines, start),
                    line_end=section.first_line + bisect_left(newlines, end - 1),
                )
            )
    if validate_chunk_set(document, chunks).outcome is ValidationOutcome.FAIL:
        raise ValueError(f"{parsed.metadata.file_path}: invalid canonical chunk set")
    return document, tuple(chunks), tuple(anchors)


@dataclass(frozen=True)
class PersonalMarkdownParser:
    document: DocumentContainer

    async def parse(
        self, source: SourceFile, context: CandidateBuildContext
    ) -> DocumentContainer:
        source, context = validate_parse_request(
            source, context, allowed_source_types=(SourceType.MD,)
        )
        if (
            self.document.document_id != context.document_id
            or self.document.revision_id != context.revision_id
            or self.document.source.relative_source_path != source.relative_source_path
            or content_hash(await read_source_bytes(source)) != context.content_hash
        ):
            raise SourceMutationError
        return self.document
