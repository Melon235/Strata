import logging
from pathlib import Path

import pytest
from atlasrag.domain.ingestion.chunks import ChunkType
from atlasrag.domain.ingestion.validation import ValidationOutcome
from atlasrag.services.ingestion.validation import (
    validate_chunk_set,
    validate_parsed_document,
)

from strata.adapters.atlasrag_adapter import prepare_document
from strata.ingestion.doc_parser import (
    BGE_CHILD_TOKENS,
    INDEX_CHILD_BYTES,
    QWEN_CHILD_TOKENS,
    scan_documents,
)
from strata.paths import matches_path, relative_path, validate_pattern


def write(root, path, text):
    destination = root / path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(text, encoding="utf-8")
    return destination


def doc(root, filename, text, **metadata):
    import yaml

    front = f"---\n{yaml.safe_dump(metadata)}---\n" if metadata else ""
    return write(root, filename, front + text)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/a.py", True),
        ("src/a/b.py", True),
        ("src/a/b/c.py", True),
        ("test/src/a/b.py", False),
    ],
)
def test_segment_globstar_is_anchored(path, expected):
    assert matches_path("src/**/*.py", path) is expected


@pytest.mark.parametrize(
    "pattern",
    [
        "/src/a.py",
        "C:/src",
        "src\\a",
        "src/../a",
        "src//a",
        "./src",
        "a**b",
        "aa/**a",
        "a\0z",
    ],
)
def test_rejects_non_posix_and_malformed_patterns(pattern):
    with pytest.raises(ValueError):
        validate_pattern(pattern)


def test_directory_prefix_and_wildcards():
    assert matches_path("src/auth/", "src/auth/a.py")
    assert not matches_path("src/auth/", "src/authz/a.py")
    assert not matches_path("src/auth/", "src/auth")
    assert matches_path("src/auth", "src/auth")
    assert matches_path("src/auth", "src/auth/a.py")
    assert not matches_path("src/a?.py", "src/auth/a.py")
    assert matches_path("**/*.MD", "A.MD")
    assert not matches_path("**/*.MD", "A.md")
    with pytest.raises(ValueError):
        relative_path("a/")


def test_markdown_frontmatter_and_kep_metadata(tmp_path, caplog):
    write(
        tmp_path,
        "README.MD",
        "Intro\n\n# Project\n\nThe contract.\n##\nA section with an empty heading.\n",
    )
    doc(
        tmp_path,
        "adr/001-auth.markdown",
        "# Design\n\nAccepted.\n## Alternatives\n### Child\nRejected.\n",
        status="AcCePtEd",
        paths="src/auth/",
        milestone="v2",
        see_also="../README.MD",
    )
    write(tmp_path, "keps/sig-apps/19-something/README.md", "Intro from a KEP.\n")
    write(
        tmp_path,
        "keps/sig-apps/19-something/kep.yaml",
        "kep-number: 19\ntitle: External title\nstatus: not-yet-known\nsee-also: /keps/sig-apps/20-other\n",
    )
    write(tmp_path, "keps/sig-apps/20-other/README.md", "# KEP 20\n\nBody.\n")
    write(
        tmp_path,
        "keps/sig-apps/20-other/kep.yaml",
        "kep-number: '20'\nstatus: implemented\nreplaces: 19-old\n",
    )
    with caplog.at_level(logging.WARNING):
        scan = scan_documents(tmp_path)
    docs = {item.metadata.doc_id: item for item in scan.admitted}
    assert docs["README"].metadata.title == "Project"
    assert (
        docs["README"].metadata.doc_status
        == docs["README"].metadata.raw_status
        == "active"
    )
    assert [
        (section.headings, section.first_line) for section in docs["README"].sections
    ] == [
        (("Project",), 1),
        (("Project",), 3),
        (("Project",), 6),
    ]
    adr = docs["adr/001-auth"]
    assert adr.metadata.see_also == ("README",)
    assert adr.metadata.raw_status == "AcCePtEd" and adr.metadata.doc_status == "active"
    assert adr.metadata.applies_to == ("src/auth/",) and adr.metadata.version == "v2"
    assert adr.sections[-1].role == "rejected_alternatives"
    assert adr.sections[-1].headings == ("Design", "Alternatives", "Child")
    assert docs["KEP-19"].metadata.see_also == ("KEP-20",)
    assert docs["KEP-19"].metadata.doc_status == "draft"
    assert "19-something/README.md" in caplog.text and "not-yet-known" in caplog.text
    assert docs["KEP-20"].metadata.doc_status == "active"


@pytest.mark.parametrize(
    "value", ["", " null", " ''", " '  '", " 0", " [active]", " false"]
)
@pytest.mark.parametrize("tier", ["frontmatter", "kep"])
def test_invalid_status_never_defaults(value, tier, tmp_path):
    text = f"status:{value}\n"
    if tier == "frontmatter":
        write(tmp_path, "README.md", f"---\n{text}---\n# Design\n")
    else:
        write(tmp_path, "README.md", "# Design\n")
        write(tmp_path, "kep.yaml", "kep-number: 10\n" + text)
    with pytest.raises(ValueError, match="status"):
        scan_documents(tmp_path)


@pytest.mark.parametrize(
    "front", ["---\na: [\n---", "---\n12\n...", "---\nstatus: active"]
)
def test_invalid_frontmatter_is_rejected(tmp_path, front):
    write(tmp_path, "x.md", front)
    with pytest.raises(ValueError, match="YAML|metadata|frontmatter"):
        scan_documents(tmp_path)


def test_yaml_merges_preserve_explicit_override_precedence(tmp_path):
    write(
        tmp_path,
        "guide.md",
        "---\ndefaults: &defaults {status: draft}\n"
        "accepted: &accepted {<<: *defaults, status: active}\n"
        "<<: *accepted\n---\n# Guide\n",
    )
    (parsed,) = scan_documents(tmp_path).admitted
    assert parsed.metadata.is_current


def test_replaces_and_superseded_by_have_distinct_directions(tmp_path, caplog):
    write(tmp_path, "old/README.md", "Historical rule.\n")
    write(
        tmp_path,
        "old/kep.yaml",
        "kep-number: 101\nsuperseded-by: '/keps/sig-apps/333-missing'\n",
    )
    write(tmp_path, "new/README.md", "Current rule.\n")
    write(
        tmp_path,
        "new/kep.yaml",
        "kep-number: 102\nreplaces: ['101']\nsee-also: [101, KEP-101]\n",
    )
    # YAML numbers are rejected as relation input rather than coerced.
    with pytest.raises(ValueError, match="see_also"):
        scan_documents(tmp_path)
    write(
        tmp_path,
        "new/kep.yaml",
        "kep-number: 102\nreplaces: ['101']\nsee-also: ['101', KEP-101]\n",
    )
    rows = {
        doc.metadata.doc_id: doc.metadata for doc in scan_documents(tmp_path).admitted
    }
    assert rows["KEP-102"].supersedes == ("KEP-101",)
    assert rows["KEP-102"].see_also == ("KEP-101",)
    assert rows["KEP-102"].is_current
    assert rows["KEP-101"].superseded_by == ("/keps/sig-apps/333-missing",)
    assert rows["KEP-101"].doc_status == "superseded"
    assert "333-missing" in caplog.text


def test_duplicate_ids_fail_before_relationships(tmp_path):
    write(tmp_path, "a.md", "Path-derived ID.\n")
    write(tmp_path, "a/README.md", "Same path-derived ID.\n")
    with pytest.raises(ValueError, match="duplicate doc_id 'a'"):
        scan_documents(tmp_path)


def test_ambiguous_and_outside_relations_fail(tmp_path):
    doc(tmp_path, "a.md", "First", id="b.md", see_also="b.md")
    doc(tmp_path, "b.md", "Second", id="B")
    with pytest.raises(ValueError, match="ambiguous relation"):
        scan_documents(tmp_path)
    doc(tmp_path, "a.md", "First", see_also="../outside.md")
    with pytest.raises(ValueError, match="repository-relative"):
        scan_documents(tmp_path)


@pytest.mark.parametrize("doc_id", ["./new.md", "../new.md"])
def test_document_id_cannot_use_the_relative_path_namespace(tmp_path, doc_id):
    doc(tmp_path, "other.md", "Unrelated design.", id=doc_id)
    with pytest.raises(ValueError, match="id cannot start"):
        scan_documents(tmp_path)


@pytest.mark.parametrize("sidecar", [False, True])
def test_resolved_markdown_and_sidecar_cannot_escape_root(tmp_path, sidecar):
    root = tmp_path / "docs"
    root.mkdir()
    outside = write(tmp_path, "outside", "kep-number: 8\n" if sidecar else "# Hidden\n")
    if sidecar:
        write(root, "README.md", "# Design\n")
        (root / "kep.yaml").symlink_to(outside)
    else:
        (root / "outside.md").symlink_to(outside)
    with pytest.raises(ValueError, match="escapes document root"):
        scan_documents(root)


def test_scan_failure_and_confirmed_missing_protection(tmp_path, monkeypatch):
    write(tmp_path, "docs/here.md", "Present")
    write(tmp_path, "docs/empty.md", " \n\t")
    write(tmp_path, "docs/vendor/ignore.md", "Ignored")
    write(tmp_path, "docs/excluded/file.md", "Ignored")
    write(tmp_path, "docs/stub.md", "Other")
    scan = scan_documents(tmp_path / "docs", ("excluded/",))
    assert scan.skipped == {"empty.md"}
    assert scan.excluded == {"vendor", "excluded"}
    assert scan.confirmed_missing("removed.md")
    for path in (
        "empty.md",
        "vendor/missing.md",
        "excluded/missing.md",
        "here.md",
        "stub.md/deep.md",
    ):
        assert not scan.confirmed_missing(path)
    original = Path.iterdir
    bad = tmp_path / "docs/sub"
    bad.mkdir()

    def fail(path):
        if path == bad:
            raise PermissionError(path)
        return original(path)

    monkeypatch.setattr(Path, "iterdir", fail)
    with pytest.raises(PermissionError):
        scan_documents(tmp_path / "docs", ("excluded/",))
    assert len(scan_documents(tmp_path / "docs", ("excluded/", "sub/")).admitted) == 2


def test_directory_excludes_protect_only_missing_paths_with_a_matching_ancestor(
    tmp_path,
):
    top = "adr/test-plan.md"
    nested = "adr/test-plan/x.md"
    write(tmp_path, top, "Plan file").unlink()
    write(tmp_path, nested, "Plan folder entry").unlink()

    scan = scan_documents(tmp_path, ("**/test*/",))

    assert scan.excluded == {"adr/test-plan"}
    assert scan.confirmed_missing(top)
    assert not scan.confirmed_missing(nested)
    assert not scan.confirmed_missing("adr/test-removed/x.md")


def test_materialized_stem_and_titles_are_separate(tmp_path):
    write(tmp_path, "old/README.md", "No headings.\n")
    sidecar = write(tmp_path, "old/kep.yaml", "kep-number: 5\ntitle: First title\n")
    first = prepare_document(
        scan_documents(tmp_path).admitted[0], "a" * 64, "representation-v1", len, len
    )
    sidecar.write_text("kep-number: 5\ntitle: Second title\n", encoding="utf-8")
    second = prepare_document(
        scan_documents(tmp_path).admitted[0], "a" * 64, "representation-v1", len, len
    )
    assert first.relative_source.endswith("/doc.md")
    assert (
        first.row.title != second.row.title
        and first.row.metadata_hash != second.row.metadata_hash
    )
    assert first.row.physical_pair == second.row.physical_pair
    assert first.chunks == second.chunks and first.projection == second.projection
    assert all(anchor.section_path == "README" for anchor in second.anchors)


def test_crlf_frontmatter_fences_and_table_line_numbers(tmp_path):
    (tmp_path / "design.md").write_bytes(
        b"---\r\nid: design\r\n...\r\n"
        b"# Design\r\n## Options\r\n~~~md\r\n## In a code fence\r\n~~~\r\n"
        b"|Column|\r\n|---|\r\n| Note |\r\n\r\n##\r\nTail.\r\n"
    )
    (parsed,) = scan_documents(tmp_path).admitted
    assert [(s.headings, s.first_line, s.last_line) for s in parsed.sections] == [
        (("Design", "Options"), 5, 11),
        (("Design",), 13, 14),
    ]
    assert "## In a code fence" in parsed.sections[0].text
    assert "| Note |" in parsed.sections[0].text


@pytest.mark.parametrize(
    ("source", "qwen", "bge", "first_child"),
    [
        ("x = 1\n" * 3000, lambda text: len(text), lambda text: len(text) // 2, 7800),
        ("㍑" * 21000, lambda _: 2, lambda _: 2, 20000),
        ("㍑" * 13000, lambda _: 2, lambda text: len(text) + 2, 5498),
    ],
)
def test_three_bounds_cover_complete_parent(tmp_path, source, qwen, bge, first_child):
    write(tmp_path, "doc.md", source)
    (parsed,) = scan_documents(tmp_path).admitted
    prepared = prepare_document(parsed, "a" * 64, "representation-v1", qwen, bge)
    parent, *children = prepared.chunks
    assert parent.chunk_type is ChunkType.TEXT_PARENT
    assert len(children[0].raw_content) == first_child
    assert "".join(c.raw_content for c in children) == parent.raw_content
    end = 0
    for chunk, anchor in zip(children, prepared.anchors[1:], strict=True):
        assert chunk.provenance.parent_char_start == end
        end = chunk.provenance.parent_char_end
        assert len(chunk.raw_content.encode()) <= INDEX_CHILD_BYTES
        assert qwen(chunk.raw_content) <= QWEN_CHILD_TOKENS
        assert bge(chunk.raw_content) <= BGE_CHILD_TOKENS
        if "\n" not in source:
            assert anchor.line_start == anchor.line_end == 1
        else:
            assert chunk.raw_content.endswith("\n") or end == len(parent.raw_content)
    assert end == len(parent.raw_content)
    assert validate_parsed_document(prepared.document).outcome is ValidationOutcome.PASS
    assert (
        validate_chunk_set(prepared.document, prepared.chunks).outcome
        is ValidationOutcome.PASS
    )
