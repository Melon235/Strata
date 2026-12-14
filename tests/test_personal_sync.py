from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from atlasrag.config.fingerprint import pipeline_fingerprint
from atlasrag.domain.errors import CanonicalDataError
from atlasrag.repositories.postgres.records import IngestionStatus
from atlasrag.services.sync.models import RecoveryBoundary
from test_personal_parser import doc, write

from strata.adapters import atlasrag_adapter
from strata.adapters.atlasrag_adapter import AtlasRagAdapter, prepare_document
from strata.config import StrataConfig, milvus_endpoint
from strata.ingestion import ingest as ingestion
from strata.ingestion.doc_parser import scan_documents
from strata.ingestion.schema import PERSONAL_DOMAIN, PersonalCatalog, WorkspaceBinding
from strata.runtime import atlas_runtime


@pytest.fixture
def prepared(tmp_path):
    root = tmp_path / "docs"
    doc(root, "a.md", "# Rule\n\nKeep retries bounded.\n", id="X")
    config = StrataConfig(docs_dir=root, data_dir=tmp_path / "objects-runtime")
    runtime = atlas_runtime(config)
    item = prepare_document(
        scan_documents(root).admitted[0],
        pipeline_fingerprint(runtime),
        "representation-v1",
        len,
        len,
    )
    return config, runtime, item


def test_plans_swap_and_rename_from_one_old_snapshot(prepared):
    cfg, _, item = prepared
    a = item.row
    b = a.model_copy(
        update={
            "file_path": "b.md",
            "doc_id": "Y",
            "physical_document_id": "doc_" + "b" * 64,
        }
    )
    doc(cfg.docs_dir, "a.md", "New Y", id="Y")
    doc(cfg.docs_dir, "b.md", "New X", id="X")
    scan = scan_documents(cfg.docs_dir)
    plan = ingestion.plan_sync(scan, (a, b), no_sync=False)
    assert plan.conflicts == (a, b) and plan.missing == ()
    with pytest.raises(ValueError, match="--no-sync"):
        ingestion.plan_sync(scan, (a, b), no_sync=True)
    (cfg.docs_dir / "a.md").unlink()
    plan = ingestion.plan_sync(scan_documents(cfg.docs_dir), (a,), no_sync=False)
    assert plan.conflicts == (a,) and not plan.missing


@pytest.mark.parametrize("protected", ["excluded", "skipped", "unconfirmed"])
def test_conflicts_reject_protected_paths_for_whole_batch(prepared, protected):
    cfg, _, item = prepared
    a = item.row
    b = a.model_copy(
        update={
            "file_path": "b.md",
            "doc_id": "Y",
            "physical_document_id": "doc_" + "b" * 64,
        }
    )
    if protected == "unconfirmed":
        (cfg.docs_dir / "a.md").unlink()
        (cfg.docs_dir / "a.md").mkdir()
    elif protected == "skipped":
        write(cfg.docs_dir, "a.md", "\n  ")
    doc(cfg.docs_dir, "b.md", "# Change to Z\n", id="Z")
    doc(cfg.docs_dir, "c.md", "# Try to claim X\n", id="X")
    scan = scan_documents(cfg.docs_dir, ("a.md",) if protected == "excluded" else ())
    with pytest.raises(ValueError, match="conflicting document 'X'"):
        ingestion.plan_sync(scan, (b, a), no_sync=False)
    assert (cfg.docs_dir / "a.md").exists()


def index_rows(rows):
    async def iterate(*args):
        for row in rows:
            yield row

    return iterate


def adapter_for(runtime, *, stored=None, rows=()):
    catalog = SimpleNamespace(
        pool=object(), atlas_document=AsyncMock(return_value=stored)
    )
    index = SimpleNamespace(
        iter_revision_projection=index_rows(rows),
        iter_document_projection=index_rows(rows),
        upsert_structured_metadata_in_place=AsyncMock(),
        delete_document=AsyncMock(),
    )
    adapter = AtlasRagAdapter(catalog, index, runtime, AsyncMock(return_value=object()))
    return adapter


def ready(item, *, building=None, status=IngestionStatus.READY):
    return SimpleNamespace(
        domain_id=PERSONAL_DOMAIN,
        classification_rank=0,
        acl_principals=("personal",),
        ingestion_status=status,
        current_revision_id=item.row.physical_revision_id,
        building_revision_id=building,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["FAILED", "SOURCE_MUTATED", "wrong-document", "wrong-revision"]
)
async def test_build_failures_leave_pending_and_stop_before_cleanup(
    prepared, monkeypatch, outcome
):
    cfg, runtime, item = prepared
    adapter = adapter_for(runtime)
    build = AsyncMock(
        return_value=SimpleNamespace(
            outcome="READY" if outcome.startswith("wrong") else outcome,
            document_id=item.row.physical_document_id
            if outcome != "wrong-document"
            else "unexpected",
            revision_id=item.row.physical_revision_id
            if outcome != "wrong-revision"
            else "unexpected",
        )
    )
    runner = Mock(return_value=SimpleNamespace(build=build))
    monkeypatch.setattr(atlasrag_adapter, "DocumentBuildRunner", runner)
    cat = adapter.catalog
    for method in ("stage", "check_pending", "publish"):
        setattr(cat, method, AsyncMock())
    adapter.clean_noncurrent = AsyncMock()
    sync = ingestion.WorkspaceSync(cat, adapter, cfg.data_dir)
    with pytest.raises(ValueError, match="did not publish"):
        await sync.publish(item, None)
    cat.stage.assert_awaited_once_with(item.row)
    cat.check_pending.assert_not_awaited()
    adapter.clean_noncurrent.assert_not_awaited()
    cat.publish.assert_not_awaited()
    request = build.await_args.args[0]
    assert request.expected_pipeline_fingerprint == item.row.pipeline_fingerprint
    assert request.expected_revision_id == item.row.physical_revision_id
    assert runner.call_args.kwargs["initial_security"] == (PERSONAL_DOMAIN, 0)
    assert request.source.absolute_path.read_bytes() == item.raw


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "boundary"),
    [
        (IngestionStatus.PARSED, RecoveryBoundary.PARSED),
        (IngestionStatus.CHUNKED, RecoveryBoundary.CHUNKED),
        (IngestionStatus.INDEXING, RecoveryBoundary.CHUNKED),
    ],
)
async def test_resumes_only_the_target_candidate(
    prepared, monkeypatch, status, boundary
):
    cfg, runtime, item = prepared
    adapter = adapter_for(
        runtime,
        stored=ready(item, building=item.row.physical_revision_id, status=status),
    )
    recover = SimpleNamespace(resume=AsyncMock(), reset_stale_candidate=AsyncMock())
    monkeypatch.setattr(adapter, "_recovery", Mock(return_value=recover))
    await adapter.prepare_current(item, ingestion.materialize(cfg.data_dir, item))
    target, source = recover.resume.await_args.args
    assert (
        target.boundary is boundary
        and target.revision_id == item.row.physical_revision_id
    )
    assert source.relative_source_path == item.relative_source
    recover.reset_stale_candidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_candidate_resets_and_rechecks_existing_current(
    prepared, monkeypatch
):
    cfg, runtime, item = prepared
    adapter = adapter_for(runtime, rows=tuple(item.projection.values()))
    other = "rev_" + "b" * 64
    adapter.catalog.atlas_document.side_effect = (
        ready(item, building=other),
        ready(item),
    )
    recover = SimpleNamespace(resume=AsyncMock(), reset_stale_candidate=AsyncMock())
    monkeypatch.setattr(adapter, "_recovery", Mock(return_value=recover))
    adapter._build_or_resume = AsyncMock()
    await adapter.prepare_current(item, ingestion.materialize(cfg.data_dir, item))
    recover.reset_stale_candidate.assert_awaited_once_with(*item.row.physical_pair)
    assert adapter.catalog.atlas_document.await_count == 2
    recover.resume.assert_not_awaited()
    adapter._build_or_resume.assert_not_awaited()
    assert adapter.embedding.await_count == 1  # only to construct the recovery service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "difference",
    ["exact", "status", "missing", "wrong-id", "duplicate", "content", "read-error"],
)
async def test_projection_decides_zero_embed_reprojection_or_repair(
    prepared, monkeypatch, difference
):
    cfg, runtime, item = prepared
    rows = tuple(item.projection.values())
    first, *tail = rows
    actual = {
        "exact": rows,
        "status": (
            first.model_copy(
                update={
                    "structured_metadata": {
                        **first.model_dump(mode="json")["structured_metadata"],
                        "strata": {
                            **first.model_dump(mode="json")["structured_metadata"][
                                "strata"
                            ],
                            "kep_status": "draft",
                        },
                    }
                }
            ),
            *tail,
        ),
        "missing": tuple(tail),
        "wrong-id": (first.model_copy(update={"chunk_id": "chunk_" + "a" * 64}), *tail),
        "duplicate": (first, first, *tail),
        "content": (first.model_copy(update={"content": "wrong text"}), *tail),
    }
    adapter = adapter_for(runtime, stored=ready(item))
    seen = 0

    async def projection(d, r):
        nonlocal seen
        assert (d, r) == item.row.physical_pair
        seen += 1
        if difference == "read-error":
            raise OSError("Strong read failed")
        for row in actual[difference] if seen == 1 else rows:
            yield row

    adapter.index.iter_revision_projection = projection
    repair = AsyncMock()
    factory = Mock(return_value=SimpleNamespace(reconcile_current=repair))
    monkeypatch.setattr(atlasrag_adapter, "CurrentIndexRepairService", factory)
    source = ingestion.materialize(cfg.data_dir, item)
    if difference == "read-error":
        with pytest.raises(OSError, match="Strong"):
            await adapter.prepare_current(item, source)
    else:
        await adapter.prepare_current(item, source)
    if difference in {"exact", "status", "read-error"}:
        adapter.embedding.assert_not_awaited()
        repair.assert_not_awaited()
    else:
        adapter.embedding.assert_awaited_once()
        repair.assert_awaited_once_with(item.row.physical_document_id)
        assert factory.call_args.kwargs["strata_metadata_provider"] is item
        assert (
            await item.load(
                *item.row.physical_pair, tuple(item.projection), published=True
            )
            == item.metadata
        )
    assert adapter.index.upsert_structured_metadata_in_place.await_count == int(
        difference == "status"
    )
    assert seen == (1 if difference in {"exact", "read-error"} else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_result", [False, True])
async def test_current_projection_cannot_coexist_with_old_rows_at_publication(
    prepared, monkeypatch, cleanup_result
):
    _, runtime, item = prepared
    rows = tuple(item.projection.values())
    stale = rows[0].model_copy(update={"revision_id": "rev_" + "b" * 64})
    adapter = adapter_for(runtime, rows=(*rows, stale))
    cleanup = AsyncMock(return_value=cleanup_result)
    monkeypatch.setattr(
        adapter,
        "_recovery",
        Mock(return_value=SimpleNamespace(cleanup_non_current=cleanup)),
    )
    with pytest.raises(CanonicalDataError):
        await adapter.clean_noncurrent(item)
    cleanup.assert_awaited_once_with(item.row.physical_document_id)


@pytest.mark.asyncio
async def test_reused_and_title_only_do_not_stage_or_load_embedding(prepared):
    cfg, runtime, item = prepared
    adapter = adapter_for(
        runtime, stored=ready(item), rows=tuple(item.projection.values())
    )
    catalog = adapter.catalog
    catalog.anchors = AsyncMock(return_value={a.chunk_id: a for a in item.anchors})
    catalog.update_metadata = AsyncMock()
    catalog.stage = AsyncMock()
    sync = ingestion.WorkspaceSync(catalog, adapter, cfg.data_dir)
    old = item.row.model_copy(update={"published": True})
    assert (await sync.publish(item, old)).action == "reused"
    old = old.model_copy(update={"title": "Previous title", "metadata_hash": "a" * 64})
    assert (await sync.publish(item, old)).action == "metadata_updated"
    catalog.update_metadata.assert_awaited_once_with(item.row)
    catalog.stage.assert_not_awaited()
    adapter.embedding.assert_not_awaited()
    assert not cfg.data_dir.exists()


@pytest.mark.asyncio
async def test_delete_hides_first_and_keeps_pg_until_vector_and_file_cleanup(prepared):
    cfg, runtime, item = prepared
    source = ingestion.materialize(cfg.data_dir, item)
    adapter = adapter_for(runtime)
    events = []

    async def hide(_):
        assert source.absolute_path.exists()
        events.append("hide")

    async def delete_vectors(_):
        assert events[-1] == "hide" and source.absolute_path.exists()
        events.append("vectors")

    async def purge(_):
        assert events[-1] == "vectors" and not source.absolute_path.exists()
        events.append("purge")

    adapter.catalog.hide = AsyncMock(side_effect=hide)
    adapter.catalog.purge = AsyncMock(side_effect=purge)
    adapter.delete_vectors = AsyncMock(
        side_effect=OSError("interrupted vector deletion")
    )
    sync = ingestion.WorkspaceSync(adapter.catalog, adapter, cfg.data_dir)
    with pytest.raises(OSError):
        await sync.delete(item.row)
    assert source.absolute_path.exists() and events == ["hide"]
    adapter.catalog.purge.assert_not_awaited()
    adapter.delete_vectors.side_effect = delete_vectors
    assert (await sync.delete(item.row)).action == "deleted"
    assert events == ["hide", "hide", "vectors", "purge"]
    assert (cfg.docs_dir / item.row.file_path).exists()


@pytest.mark.asyncio
async def test_collection_checks_close_iterator_and_preserve_connection_error():
    failed = SimpleNamespace(
        exists=AsyncMock(side_effect=OSError("Milvus unavailable"))
    )
    with pytest.raises(OSError, match="unavailable"):
        await ingestion.collection_nonempty(failed)
    closed = []

    async def rows():
        try:
            yield object()
            pytest.fail("must close after first row")
        finally:
            closed.append(True)

    full = SimpleNamespace(
        exists=AsyncMock(return_value=True),
        index=SimpleNamespace(iter_all_projection=rows),
    )
    assert await ingestion.collection_nonempty(full)
    assert closed == [True]
    with pytest.raises(ValueError, match="nonempty"):
        ingestion.validate_collection(has_docs=False, published=False, nonempty=True)
    with pytest.raises(ValueError, match="original Milvus"):
        ingestion.validate_collection(has_docs=True, published=True, nonempty=False)
    ingestion.validate_collection(has_docs=True, published=False, nonempty=True)


@pytest.mark.asyncio
async def test_migrate_passes_exact_dsn_to_alembic(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(ingestion.subprocess, "run", launch)
    dsn = "postgresql://strata@127.0.0.1/db?options=-c%20search_path%3Dprivate"
    await ingestion.migrate(dsn)
    command = launch.call_args.args[0]
    assert command[-2:] == ["upgrade", "head"] and Path(command[-3]).is_file()
    assert launch.call_args.kwargs["env"]["ATLASRAG_POSTGRES_DSN"] == dsn


@pytest.mark.asyncio
async def test_binding_and_domain_share_one_transaction(prepared, monkeypatch):
    from strata.ingestion import schema

    cfg, _, _ = prepared
    events = []
    conn = SimpleNamespace(
        execute=AsyncMock(side_effect=lambda *_: events.append("bind"))
    )

    @asynccontextmanager
    async def transaction(_):
        events.append("begin")
        yield conn
        events.append("commit")

    async def ensure(domain):
        assert domain == "strata-personal"
        events.append("domain")

    monkeypatch.setattr(schema, "transaction", transaction)
    monkeypatch.setattr(
        schema,
        "DomainSecurityRepository",
        lambda c: SimpleNamespace(ensure_domain=ensure) if c is conn else None,
    )
    catalog = PersonalCatalog(object(), WorkspaceBinding.from_config(cfg))
    await catalog.bind_first()
    assert events == ["begin", "bind", "domain", "commit"]
    assert (
        milvus_endpoint("http://u:pass@EXAMPLE.org:19530") == "http://example.org:19530"
    )
    with pytest.raises(ValueError, match="workspace binding"):
        catalog.binding.check(WorkspaceBinding.from_config(StrataConfig()))


@pytest.fixture
def preflight_backends(monkeypatch):
    catalog = SimpleNamespace(
        snapshot=AsyncMock(),
        bind_first=AsyncMock(),
        hide=AsyncMock(),
        stage=AsyncMock(),
        purge=AsyncMock(),
        publish=AsyncMock(),
    )
    backend = SimpleNamespace(
        index=SimpleNamespace(
            iter_all_projection=index_rows(()), initialize=AsyncMock()
        ),
        exists=AsyncMock(return_value=True),
    )
    migrate = AsyncMock()
    events = []

    @asynccontextmanager
    async def lock(_):
        events.append("lock")
        try:
            yield
        finally:
            events.append("unlock")

    @asynccontextmanager
    async def pg(_):
        yield None

    @asynccontextmanager
    async def milvus(_):
        events.append("probe")
        yield backend

    monkeypatch.setattr(ingestion, "ingest_lock", lock)
    monkeypatch.setattr(ingestion, "migrate", migrate)
    monkeypatch.setattr(ingestion, "open_postgres", pg)
    monkeypatch.setattr(ingestion, "transaction", pg)
    monkeypatch.setattr(ingestion, "apply_personal_schema", AsyncMock())
    monkeypatch.setattr(ingestion, "PersonalCatalog", lambda *_: catalog)
    monkeypatch.setattr(
        ingestion,
        "load_tokenizers",
        lambda: SimpleNamespace(qwen_input=len, bge_input=len),
    )
    monkeypatch.setattr(ingestion, "open_milvus", milvus)
    return SimpleNamespace(
        catalog=catalog, milvus=backend, migrate=migrate, events=events
    )


def assert_preflight_did_not_write(backends):
    catalog = backends.catalog
    for operation in (
        catalog.bind_first,
        catalog.hide,
        catalog.stage,
        catalog.purge,
        catalog.publish,
        backends.milvus.index.initialize,
    ):
        operation.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "invalid-root",
        "nonempty-on-first-bind",
        "nonempty-after-empty-bind",
        "excluded-conflict",
        "missing-published-index",
    ],
)
async def test_preflight_finishes_before_binding_or_milvus_initialization(
    prepared, preflight_backends, failure
):
    cfg, _, item = prepared
    old = item.row.model_copy(update={"published": True})
    first_bind = failure in {"invalid-root", "nonempty-on-first-bind"}
    if failure == "invalid-root":
        cfg = cfg.model_copy(update={"docs_dir": cfg.docs_dir / "missing"})
    elif failure == "excluded-conflict":
        doc(cfg.docs_dir, "new.md", "Conflicting design", id=old.doc_id)
        cfg = cfg.model_copy(update={"exclude_globs": ("a.md",)})
    bound = None if first_bind else WorkspaceBinding.from_config(cfg)
    rows = () if first_bind or failure == "nonempty-after-empty-bind" else (old,)
    preflight_backends.catalog.snapshot.return_value = (bound, rows)
    milvus = preflight_backends.milvus
    if failure == "missing-published-index":
        milvus.exists.return_value = False
    else:
        milvus.index.iter_all_projection = index_rows(tuple(item.projection.values()))

    with pytest.raises(FileNotFoundError if failure == "invalid-root" else ValueError):
        await ingestion.ingest(cfg)
    assert preflight_backends.events[0] == "lock"
    assert ("probe" in preflight_backends.events) == (failure != "invalid-root")
    assert_preflight_did_not_write(preflight_backends)
    assert not cfg.data_dir.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("already_bound", [False, True], ids=["first-bind", "bound"])
async def test_ingest_rejects_missing_component_before_dotdot(
    prepared, preflight_backends, monkeypatch, already_bound
):
    cfg, _, item = prepared
    (cfg.docs_dir / item.row.file_path).unlink()
    binding = WorkspaceBinding.from_config(cfg)
    if already_bound:
        published = item.row.model_copy(update={"published": True})
        preflight_backends.catalog.snapshot.return_value = (binding, (published,))
        preflight_backends.milvus.index.iter_all_projection = index_rows(
            tuple(item.projection.values())
        )
    else:
        preflight_backends.catalog.snapshot.return_value = (None, ())
    invalid_root = cfg.docs_dir.parent / "missing" / ".." / cfg.docs_dir.name
    cfg = cfg.model_copy(update={"docs_dir": invalid_root})
    assert WorkspaceBinding.from_config(cfg) == binding
    delete = AsyncMock()
    monkeypatch.setattr(ingestion.WorkspaceSync, "delete", delete)

    with pytest.raises(FileNotFoundError, match="missing"):
        await ingestion.ingest(cfg)

    assert preflight_backends.events == ["lock", "unlock"]
    assert_preflight_did_not_write(preflight_backends)
    delete.assert_not_awaited()
    assert not cfg.data_dir.exists()


@pytest.mark.asyncio
async def test_ingest_rejects_scan_root_changed_after_binding_check(
    prepared, preflight_backends, monkeypatch
):
    cfg, _, _ = prepared
    alias = cfg.docs_dir.with_name("docs-link")
    alias.symlink_to(cfg.docs_dir, target_is_directory=True)
    other = cfg.docs_dir.with_name("other-docs")
    write(other, "b.md", "A different source.")
    cfg = cfg.model_copy(update={"docs_dir": alias})

    def retarget_alias():
        alias.unlink()
        alias.symlink_to(other, target_is_directory=True)
        return None, ()

    preflight_backends.catalog.snapshot.side_effect = retarget_alias
    prepare = Mock(side_effect=AssertionError("documents must not be prepared"))
    monkeypatch.setattr(ingestion, "prepare_document", prepare)

    with pytest.raises(ValueError, match="document root changed"):
        await ingestion.ingest(cfg)

    prepare.assert_not_called()
    assert preflight_backends.events == ["lock", "unlock"]
    assert_preflight_did_not_write(preflight_backends)


@pytest.mark.parametrize(
    ("docs", "data", "allowed"),
    [
        ("docs", "docs", False),
        ("data/docs", "data", False),
        ("docs", "docs/runtime", False),
        (".", ".strata-data", True),
        ("docs", "docs/nested/.strata-data", True),
        ("docs", "runtime", True),
    ],
)
def test_workspace_binding_resolves_safe_data_directories(
    tmp_path, monkeypatch, docs, data, allowed
):
    monkeypatch.chdir(tmp_path)
    config = StrataConfig(docs_dir=Path(docs), data_dir=Path(data))
    if allowed:
        binding = WorkspaceBinding.from_config(config)
        assert (binding.docs_root, binding.data_dir) == (
            str((tmp_path / docs).resolve()),
            str((tmp_path / data).resolve()),
        )
    else:
        with pytest.raises(ValueError, match="STRATA_DATA_DIR outside STRATA_DOCS_DIR"):
            WorkspaceBinding.from_config(config)


@pytest.mark.asyncio
@pytest.mark.parametrize("link", ["none", "data", "objects"])
async def test_ingest_rejects_materialized_copies_before_migration(
    prepared, preflight_backends, link
):
    cfg, _, _ = prepared
    visible = cfg.docs_dir / "runtime"
    stale = write(visible, "objects/kept/doc.md", "Previously materialized Markdown.")
    data = visible
    if link == "data":
        cfg.data_dir.symlink_to(visible, target_is_directory=True)
        data = cfg.data_dir
    elif link == "objects":
        cfg.data_dir.mkdir()
        (cfg.data_dir / "objects").symlink_to(
            visible / "objects", target_is_directory=True
        )
        data = cfg.data_dir
    cfg = cfg.model_copy(update={"data_dir": data})
    with pytest.raises(ValueError, match="STRATA_DATA_DIR outside STRATA_DOCS_DIR"):
        await ingestion.ingest(cfg)
    preflight_backends.migrate.assert_not_awaited()
    preflight_backends.catalog.snapshot.assert_not_awaited()
    assert_preflight_did_not_write(preflight_backends)
    assert stale.read_text() == "Previously materialized Markdown."


@pytest.mark.asyncio
async def test_pending_document_can_resume_with_nonempty_collection(
    prepared, preflight_backends, monkeypatch
):
    cfg, _, item = prepared
    preflight_backends.catalog.snapshot.return_value = (
        WorkspaceBinding.from_config(cfg), (item.row,)
    )
    index = preflight_backends.milvus.index
    index.iter_all_projection = index_rows(tuple(item.projection.values()))
    run = AsyncMock(return_value=())
    monkeypatch.setattr(ingestion.WorkspaceSync, "run", run)

    await ingestion.ingest(cfg)

    preflight_backends.catalog.bind_first.assert_not_awaited()
    index.initialize.assert_awaited_once()
    assert run.await_args.args[2] == (item.row,)


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize(
    ("tier", "key"),
    [
        ("frontmatter", "status"),
        ("frontmatter", "superseded_by"),
        ("kep", "status"),
        ("kep", "superseded-by"),
        ("kep", "superseded_by"),
    ],
)
async def test_duplicate_yaml_keys_abort_the_batch_before_writes(
    prepared, preflight_backends, tier, key, bound
):
    cfg, _, item = prepared
    old = item.row.model_copy(update={"published": True})
    (cfg.docs_dir / old.file_path).unlink()
    preflight_backends.catalog.snapshot.return_value = (
        WorkspaceBinding.from_config(cfg) if bound else None,
        (old,) if bound else (),
    )
    write(cfg.docs_dir, "b.md", "An unrelated valid addition.")
    duplicate = (
        "status: null\nstatus: active\n"
        if key == "status"
        else f"{key}: [successor]\n{key}: []\n"
    )
    if tier == "kep":
        name = "z-kep/kep.yaml"
        write(cfg.docs_dir, "z-kep/README.md", "# Proposal\n")
        write(cfg.docs_dir, name, f"kep-number: 42\n{duplicate}")
    else:
        name = "z.md"
        write(cfg.docs_dir, name, f"---\n{duplicate}---\n# Proposal\n")

    with pytest.raises(ValueError) as raised:
        await ingestion.ingest(cfg)
    assert name in str(raised.value)
    assert f"duplicate YAML key {key!r}" in str(raised.value)
    assert "probe" not in preflight_backends.events
    assert_preflight_did_not_write(preflight_backends)
    assert not cfg.data_dir.exists()


def test_endpoint_binding_cannot_ignore_a_database_selector():
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="without a database path"):
        StrataConfig(milvus_uri="http://127.0.0.1:29530/other_db")
