"""Parse the admitted Markdown sections and build canonical AtlasRAG chunks."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

from atlasrag.domain.enums import SourceType
from atlasrag.domain.errors import InvariantViolationError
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
from atlasrag.domain.ingestion.document import DocumentContainer
from atlasrag.domain.ingestion.elements import build_canonical_element
from atlasrag.domain.ingestion.enums import ElementType
from atlasrag.domain.ingestion.source import CandidateBuildContext, SourceFile
from atlasrag.providers.parsing.base import (
    read_source_bytes,
    successful_document,
    validate_parse_request,
)
from atlasrag.services.ingestion.chunking import ChunkingProfile

from strata.models import (
    FrozenDocumentEntry,
    ParsedChild,
    ParsedKepDocument,
    ParsedSection,
    SectionRole,
    parse_kep_metadata,
    read_frozen_bytes,
)

PARSER_VERSION = "strata-kep-parser-v1"
CHUNKER_VERSION = "strata-kep-chunker-v1"

_ALLOWED: dict[str, SectionRole] = {
    "summary": "normative",
    "proposal": "normative",
    "design details": "normative",
    "alternatives": "rejected_alternatives",
}
_BLOCKED = {
    "test plan",
    "graduation criteria",
    "implementation history",
    "infrastructure needed",
}
_HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.+?)\s*$")
_FENCE = re.compile(r" {0,3}([\x60]{3,}|~{3,})(.*)")


def _headings(lines: list[str]) -> Iterator[tuple[int, int, str]]:
    fence: str | None = None
    for index, line in enumerate(lines):
        marker = _FENCE.fullmatch(line)
        if fence is not None:
            if (
                marker
                and marker[1][0] == fence[0]
                and len(marker[1]) >= len(fence)
                and not marker[2].strip()
            ):
                fence = None
            continue
        if marker and (marker[1][0] == "~" or chr(96) not in marker[2]):
            fence = marker[1]
            continue
        match = _HEADING.fullmatch(line)
        if match:
            title = re.sub(r"[ \t]+#+$", "", match[2]).strip()
            if title:
                yield index, len(match[1]), title


def _name(title: str) -> str:
    title = re.sub(r"\s*\(optional\)$", "", title, flags=re.IGNORECASE)
    return " ".join(title.casefold().split())


def _children(text: str, first_line: int) -> tuple[ParsedChild, ...]:
    lines = text.split("\n")
    children = []
    start = offset = first = last = 0
    after_blank = False
    for row, line in enumerate(lines):
        if line.strip():
            if after_blank:
                children.append(
                    ParsedChild(
                        start_char=start,
                        end_char=offset,
                        line_start=first_line + first,
                        line_end=first_line + last,
                        content=text[start:offset],
                    )
                )
                start, first = offset, row
            last = row
        after_blank = not line.strip()
        offset += len(line) + 1
    children.append(
        ParsedChild(
            start_char=start,
            end_char=len(text),
            line_start=first_line + first,
            line_end=first_line + last,
            content=text[start:],
        )
    )
    return tuple(children)


def parse_sections(
    raw: bytes,
) -> tuple[tuple[ParsedSection, ...], tuple[tuple[int, int], ...]]:
    text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.removesuffix("\n").split("\n")
    headings = [*_headings(lines), (len(lines), 1, "")]
    sections: list[ParsedSection] = []
    excluded: list[tuple[int, int]] = []
    stack: list[tuple[int, str]] = []
    role: SectionRole | None = None
    start: int | None = None
    owner_level = 0

    def flush(stop: int, *, has_children: bool) -> None:
        if start is None or role is None:
            return
        end = stop
        while end > start and not lines[end - 1].strip():
            end -= 1
        if end == start or (has_children and end == start + 1):
            return
        content = "\n".join(lines[start:end])
        sections.append(
            ParsedSection(
                headings=tuple(title for _, title in stack),
                section_role=role,
                line_start=start + 1,
                line_end=end,
                content=content,
                children=_children(content, start + 1),
            )
        )

    i = 0
    while i < len(headings):
        index, level, title = headings[i]
        normalized = _name(title)
        if normalized in _BLOCKED:
            flush(index, has_children=level > owner_level)
            j = i + 1
            while j < len(headings) and headings[j][1] > level:
                j += 1
            stop = headings[j][0]
            excluded.append((index + 1, stop))
            if level <= 2:
                stack.clear()
                role = None
            elif level <= 4:
                while stack and stack[-1][0] >= level:
                    stack.pop()
            # After a blocked branch the next admitted heading decides ownership.
            start = None
            i = j
            continue
        if level <= 4:
            flush(index, has_children=level > owner_level)
            while stack and stack[-1][0] >= level:
                stack.pop()
            if level <= 2:
                role = _ALLOWED.get(normalized) if level == 2 else None
            start = None
            if role is not None:
                stack.append((level, title))
                start, owner_level = index, level
        elif role is not None and start is None and stack:
            # Resume the surrounding H2–H4 section after an excluded deep subtree.
            start, owner_level = index, stack[-1][0]
        i += 1
    if not sections:
        raise ValueError("KEP README has no admitted sections")
    return tuple(sections), tuple(excluded)


def parse_kep(raw_root: Path, entry: FrozenDocumentEntry) -> ParsedKepDocument:
    readme, yaml_bytes = read_frozen_bytes(raw_root, entry)
    metadata = parse_kep_metadata(entry, yaml_bytes)
    sections, excluded = parse_sections(readme)
    return ParsedKepDocument(
        entry=entry,
        metadata=metadata,
        readme_bytes=readme,
        kep_yaml_bytes=yaml_bytes,
        sections=sections,
        excluded_line_ranges=excluded,
    )


def canonical_kep_document(
    source: SourceFile,
    context: CandidateBuildContext,
    sections: tuple[ParsedSection, ...],
) -> DocumentContainer:
    elements = tuple(
        build_canonical_element(
            document_id=context.document_id,
            revision_id=context.revision_id,
            element_type=ElementType.PARAGRAPH,
            order=order,
            content=section.content,
            section_path=section.headings,
        )
        for order, section in enumerate(sections)
    )
    if any(
        element.content != section.content
        for element, section in zip(elements, sections, strict=True)
    ):
        raise ValueError("README must preserve canonical text and exact source lines")
    return successful_document(
        source,
        context,
        parser_name="strata-kep",
        parser_version=PARSER_VERSION,
        elements=elements,
    )


class KepMarkdownParser:
    async def parse(
        self, source: SourceFile, context: CandidateBuildContext
    ) -> DocumentContainer:
        source, context = validate_parse_request(
            source, context, allowed_source_types=(SourceType.MD,)
        )
        sections, _ = parse_sections(await read_source_bytes(source))
        return canonical_kep_document(source, context, sections)


def build_kep_chunks(
    document: DocumentContainer, profile: ChunkingProfile
) -> tuple[ChunkRecord, ...]:
    """Use the same canonical elements and offsets when resuming from PARSED."""
    chunks: list[ChunkRecord] = []
    for element in document.elements:
        if element.element_type is not ElementType.PARAGRAPH:
            raise InvariantViolationError
        parent = build_canonical_chunk(
            document_id=document.document_id,
            revision_id=document.revision_id,
            chunk_type=ChunkType.TEXT_PARENT,
            retrieval_role=RetrievalRole.CONTEXT_ONLY,
            chunking_strategy=ChunkingStrategy.STRUCTURE,
            raw_content=element.content,
            parent_id=None,
            order=len(chunks),
            section_path=element.section_path,
            provenance=TextParentProvenance(
                source_spans=(
                    ElementSpan(
                        element_id=element.element_id,
                        element_order=element.order,
                        char_start=0,
                        char_end=len(element.content),
                    ),
                )
            ),
        )
        chunks.append(parent)
        for child in _children(parent.raw_content, 1):
            chunks.append(
                build_canonical_chunk(
                    document_id=document.document_id,
                    revision_id=document.revision_id,
                    chunk_type=ChunkType.TEXT_CHILD,
                    retrieval_role=RetrievalRole.RETRIEVABLE,
                    chunking_strategy=ChunkingStrategy.RECURSIVE,
                    raw_content=child.content,
                    parent_id=parent.chunk_id,
                    order=len(chunks),
                    section_path=element.section_path,
                    provenance=TextChildProvenance(
                        parent_char_start=child.start_char,
                        parent_char_end=child.end_char,
                        source_spans=(
                            ElementSpan(
                                element_id=element.element_id,
                                element_order=element.order,
                                char_start=child.start_char,
                                char_end=child.end_char,
                            ),
                        ),
                    ),
                )
            )
    return tuple(chunks)
