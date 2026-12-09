"""Frozen corpus checks for the Strata parser and AtlasRAG canonical boundary."""

import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from atlasrag.domain.ingestion.chunks import ChunkType
from atlasrag.domain.ingestion.enums import ElementType
from atlasrag.domain.ingestion.source import SourceFile
from atlasrag.domain.ingestion.validation import ValidationOutcome
from atlasrag.services.ingestion.chunking import ChunkingProfile
from atlasrag.services.ingestion.identity import build_candidate_context
from atlasrag.services.ingestion.mapping import (
    map_chunks_from_stored,
    map_chunks_to_stored,
)
from atlasrag.services.ingestion.validation import (
    validate_chunk_set,
    validate_parsed_document,
)

from strata.adapters.atlasrag_adapter import (
    AtlasRagAdapter,
    ObservationConflict,
    match_frozen_observation,
)
from strata.ingestion.ingest_snapshot import ingest_snapshot, load_snapshot
from strata.ingestion.kep_parser import (
    build_kep_chunks,
    canonical_kep_document,
    parse_sections,
)
from strata.models import FrozenObservation, git_blob_sha, read_frozen_document

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "data/snapshots/manifest.json"


@pytest.fixture(scope="module")
def frozen():
    manifest, parsed = load_snapshot(MANIFEST, workspace=ROOT)
    return manifest, {item.entry.kep_id: item for item in parsed}


def _section(document, path):
    return next(item for item in document.sections if item.section_path == path)


def _slice(document, first, last):
    lines = re.split(rb"\r\n|\r|\n", document.readme_bytes)
    if lines[-1] == b"":
        lines.pop()
    return b"\n".join(lines[first - 1 : last]).decode()


def _canonical(manifest, document):
    source = SourceFile.from_knowledge_directory(
        ROOT / manifest.raw_root, document.entry.file_path
    )
    ctx = build_candidate_context(source, "a" * 64)
    canonical = canonical_kep_document(source, ctx, document.sections)
    return canonical, build_kep_chunks(canonical, ChunkingProfile())


def test_kep_3329_full_parent_and_independent_exit_code_child(frozen):
    manifest, parsed = frozen
    doc = parsed["3329"]
    assert doc.entry.blob_sha == "03043b6dc8b2baa2d1a0464c769c73c013fbb82e"
    assert git_blob_sha(doc.readme_bytes) == doc.entry.blob_sha
    section = _section(doc, "Design Details > JobSpec API")
    assert (section.line_start, section.line_end) == (1354, 1535)
    assert section.content == _slice(doc, 1354, 1535)
    child = next(
        c for c in section.children if c.line_start <= 1388 and c.line_end >= 1393
    )
    assert child.content != section.content
    assert "exit code 0) are excluded" in child.content
    _, chunks = _canonical(manifest, doc)
    parent = next(
        c
        for c in chunks
        if c.chunk_type is ChunkType.TEXT_PARENT and c.raw_content == section.content
    )
    assert any(
        c.chunk_type is ChunkType.TEXT_CHILD
        and c.parent_id == parent.chunk_id
        and c.raw_content == child.content
        for c in chunks
    )
    assert doc.metadata.see_also == ("KEP-3939",)
    h4s = [section for section in doc.sections if len(section.headings) == 3]
    assert any("##### Preemption" in section.content for section in h4s)
    assert not any(s.section_path == "Alternatives" for s in doc.sections)


def test_kep_3939_defaulting_lines_and_reciprocal_relation(frozen):
    manifest, parsed = frozen
    doc = parsed["3939"]
    raw = ROOT / manifest.raw_root
    entry = doc.entry
    assert git_blob_sha((raw / entry.file_path).read_bytes()) == entry.blob_sha
    assert (
        git_blob_sha((raw / entry.kep_yaml_path).read_bytes())
        == entry.kep_yaml_blob_sha
    )
    section = _section(
        doc, "Design Details > Job API Definition > Defaulting and validation"
    )
    assert (section.line_start, section.line_end) == (400, 408)
    assert section.content == _slice(doc, 400, 408)
    assert _slice(doc, 402, 405) in section.content
    assert doc.metadata.see_also == ("KEP-3329",)


def test_kep_9901_pipe_table_and_note_share_one_parent(frozen):
    manifest, parsed = frozen
    doc = parsed["9901"]
    assert doc.entry.synthetic and doc.metadata.kep_status == "provisional"
    section = _section(doc, "Design Details > Preemption Retry Matrix")
    assert (section.line_start, section.line_end) == (15, 25)
    assert section.content == _slice(doc, 15, 25)
    table = next(c for c in section.children if c.content.startswith("|"))
    assert "| --- | --- | --- |" in table.content and "Note" in section.content
    assert table.content.rstrip("\n") == _slice(doc, table.line_start, table.line_end)
    canonical, chunks = _canonical(manifest, doc)
    assert all(
        elem.element_type is ElementType.PARAGRAPH for elem in canonical.elements
    )
    parent = next(c for c in chunks if c.raw_content == section.content)
    child = next(c for c in chunks if c.raw_content == table.content)
    assert (
        parent.chunk_type is ChunkType.TEXT_PARENT
        and child.parent_id == parent.chunk_id
    )


@pytest.mark.parametrize("id_", ["3329", "3939", "9901"])
def test_white_and_black_lists_role_and_exact_storage_round_trip(frozen, id_):
    manifest, parsed = frozen
    doc = parsed[id_]
    assert len(doc.excluded_line_ranges) == 4
    canonical, chunks = _canonical(manifest, doc)
    assert len(canonical.elements) == len(doc.sections)
    forbidden = {
        "Release Signoff Checklist",
        "Motivation",
        "Production Readiness Review Questionnaire",
        "Drawbacks",
    }
    for section, element in zip(doc.sections, canonical.elements, strict=True):
        assert section.headings[0] not in forbidden
        assert section.headings[0] in {
            "Summary",
            "Proposal",
            "Design Details",
            "Alternatives",
        }
        assert section.section_role == (
            "rejected_alternatives"
            if section.headings[0] == "Alternatives"
            else "normative"
        )
        assert element.content == section.content
        assert section.content == _slice(doc, section.line_start, section.line_end)
        for span in (section, *section.children):
            assert all(
                span.line_end < lo or hi < span.line_start
                for lo, hi in doc.excluded_line_ranges
            )
        assert "".join(child.content for child in section.children) == section.content
        assert [child.start_char for child in section.children] == [
            0,
            *(child.end_char for child in section.children[:-1]),
        ]
    if id_ in {"3329", "3939"}:
        assert any(section.headings[-1] == "Downgrade" for section in doc.sections)
    assert validate_parsed_document(canonical).outcome is ValidationOutcome.PASS
    assert validate_chunk_set(canonical, chunks).outcome is ValidationOutcome.PASS
    stored = map_chunks_to_stored(
        chunks,
        chunker_behavior_version="chunker-v7",
        profile_fingerprint=ChunkingProfile().profile_fingerprint,
        created_at=datetime.now(UTC),
    )
    assert map_chunks_from_stored(stored) == chunks


def test_nested_blacklist_and_fenced_pseudo_headings():
    markdown = (
        "## motivation\nexcluded\n## Design  Details\n\n### Parent\n\n"
        "Plan body\n\n#### Gates\n\n~~~markdown\n## Test Plan\n~~~\n\n"
        "##### Deep\nretained\n###### Infrastructure Needed (OPTIONAL)\n"
        "excluded subtree\n###### Safety Note\nretained exception\n"
    )
    sections, blocked = parse_sections(markdown.encode())
    assert [section.section_path for section in sections] == [
        "Design  Details > Parent",
        "Design  Details > Parent > Gates",
        "Design  Details > Parent > Gates",
    ]
    assert blocked == ((17, 18),)
    assert "## Test Plan" in sections[1].content and "##### Deep" in sections[1].content
    assert (
        "###### Safety Note" in sections[2].content
        and "retained exception" in sections[2].content
    )
    assert all("excluded" not in section.content for section in sections)


@pytest.mark.parametrize("eol", [b"\n", b"\r\n"])
def test_physical_line_anchors_preserve_unicode_separator(eol):
    raw = eol.join(
        (
            b"# KEP",
            b"",
            b"## Summary",
            "Retry\u2028budget caf\u00e9".encode(),
            b"",
            b"Keep the exception.",
            b"Second line.",
            b"",
            b"",
        )
    )
    # Count the physical LF bytes, then remove the CR from each CRLF boundary.
    lines = [line.removesuffix(b"\r") for line in raw.split(b"\n")]
    (section,), excluded = parse_sections(raw)
    assert not excluded
    assert (section.line_start, section.line_end) == (3, 7)
    assert section.content == b"\n".join(lines[2:7]).decode()
    assert "Retry\u2028budget caf\u00e9" in section.content

    first, second = section.children
    prefix = (b"\n".join(lines[2:5]) + b"\n").decode()
    suffix = b"\n".join(lines[5:7]).decode()
    assert (first.line_start, first.line_end) == (3, 4)
    assert (second.line_start, second.line_end) == (6, 7)
    assert (first.start_char, first.end_char) == (0, len(prefix))
    assert (second.start_char, second.end_char) == (
        len(prefix),
        len(prefix) + len(suffix),
    )
    assert first.content == prefix == section.content[first.start_char : first.end_char]
    assert second.content == suffix == section.content[second.start_char : second.end_char]


@pytest.mark.parametrize("case", ["readme", "yaml", "swap", "escape"])
def test_bad_frozen_input_rejected_before_canonical_construction(
    tmp_path, frozen, case
):
    manifest, parsed = frozen
    raw = ROOT / manifest.raw_root
    entry = parsed["3329"].entry
    readme, kep_yaml = tmp_path / entry.file_path, tmp_path / entry.kep_yaml_path
    readme.parent.mkdir(parents=True)
    shutil.copyfile(raw / entry.file_path, readme)
    shutil.copyfile(raw / entry.kep_yaml_path, kep_yaml)
    if case == "readme":
        readme.write_bytes(readme.read_bytes() + b"\nmodified")
    elif case == "yaml":
        kep_yaml.write_bytes(kep_yaml.read_bytes() + b"\n# modified")
    elif case == "swap":
        data = (raw / parsed["3939"].entry.kep_yaml_path).read_bytes()
        kep_yaml.write_bytes(data)
        entry = entry.model_copy(update={"kep_yaml_blob_sha": git_blob_sha(data)})
    else:
        readme.unlink()
        readme.symlink_to(raw / entry.file_path)
    with pytest.raises(
        ValueError, match="blob mismatch|kep-number mismatch|escapes raw_root"
    ):
        read_frozen_document(tmp_path, entry)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("readme", "Git blob mismatch: .*README.md"),
        ("yaml", "Git blob mismatch: .*kep.yaml"),
        ("metadata", "parsed KEP differs from frozen bytes"),
        ("line_anchor", "parsed KEP differs from frozen bytes"),
    ],
)
async def test_first_ingest_rejects_forged_document_before_adapter_work(
    frozen, case, message
):
    manifest, parsed = frozen
    doc = parsed["9901"]
    if case == "readme":
        changed = doc.model_copy(
            update={"readme_bytes": doc.readme_bytes + b"\nmodified"}
        )
    elif case == "yaml":
        raw_yaml = (ROOT / manifest.raw_root / doc.entry.kep_yaml_path).read_bytes()
        changed = doc.model_copy(update={"kep_yaml_bytes": raw_yaml + b"\n# modified"})
    elif case == "metadata":
        changed = doc.model_copy(
            update={"metadata": doc.metadata.model_copy(update={"title": "Modified"})}
        )
    else:
        section, *sections = doc.sections
        child, *children = section.children
        modified = child.model_copy(update={"line_end": child.line_end + 1})
        section = section.model_copy(update={"children": (modified, *children)})
        changed = doc.model_copy(update={"sections": (section, *sections)})

    adapter = Mock(spec=AtlasRagAdapter)
    with pytest.raises(ValueError, match=message):
        await ingest_snapshot(adapter, manifest, (parsed["3329"], changed))
    assert adapter.mock_calls == []


def test_observation_checks_immutable_metadata_even_after_closing(frozen):
    manifest, parsed = frozen
    obs = FrozenObservation.from_document(manifest, parsed["9901"], "doc", "rev")
    persisted = {
        **obs.model_dump(mode="json"),
        "published": True,
        "valid_to_ts": 1800000000,
        "closed_at_ts": 1800000000,
    }
    match_frozen_observation(obs, persisted)
    with pytest.raises(ObservationConflict, match="conflicting frozen metadata"):
        match_frozen_observation(
            obs.model_copy(update={"title": "different"}), persisted
        )
    with pytest.raises(ValueError, match="duplicate"):
        type(manifest).model_validate(
            manifest.model_dump()
            | {
                "documents": [*manifest.documents, manifest.documents[0]],
            }
        )


def test_manifest_subset_and_relation_normalization(frozen, tmp_path):
    manifest, parsed = frozen
    _, documents = load_snapshot(
        MANIFEST, workspace=ROOT, subset="3329, KEP-9901, 3329"
    )
    assert tuple(doc.entry.kep_id for doc in documents) == ("3329", "9901")
    with pytest.raises(ValueError, match="absent"):
        load_snapshot(MANIFEST, workspace=ROOT, subset="333")
    entry = parsed["9901"].entry
    readme = tmp_path / entry.file_path
    readme.parent.mkdir(parents=True)
    readme.write_bytes(parsed["9901"].readme_bytes)
    path = tmp_path / entry.kep_yaml_path
    yaml_bytes = (ROOT / manifest.raw_root / entry.kep_yaml_path).read_bytes() + (
        b"\nreplaces: [3939, KEP-3939, /keps/sig-apps/3329-title]\n"
        b"superseded-by: [KEP-9910, 9910]\n"
    )
    path.write_bytes(yaml_bytes)
    _, metadata = read_frozen_document(
        tmp_path,
        entry.model_copy(update={"kep_yaml_blob_sha": git_blob_sha(yaml_bytes)}),
    )
    assert metadata.supersedes == ("KEP-3939", "KEP-3329")
    assert metadata.superseded_by == ("KEP-9910",)
