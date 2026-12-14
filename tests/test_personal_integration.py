"""Personal acceptance against disposable PG databases, Milvus collections and CUDA."""

import asyncio
import json
import os
import shutil
import socket
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx
import psycopg
import pytest
import pytest_asyncio
import uvicorn
from atlasrag.providers.embedding.qwen import QwenEmbeddingProvider
from atlasrag.providers.index.milvus import MilvusIndexProvider
from atlasrag.services.indexing.build import DocumentBuildServices
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from test_personal_mcp import call_stdio, initialize, rpc, stdio_process, tool_call
from test_personal_parser import doc, write

from strata.adapters.atlasrag_adapter import object_path
from strata.config import StrataConfig
from strata.ingestion import ingest as ingestion
from strata.ingestion.schema import PERSONAL_DOMAIN, PersonalCatalog
from strata.mcp_server import create_http_app
from strata.runtime import open_embedding, open_milvus

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]
_PATHS = {"file_paths": ["src/retry/controller.py"]}
_QUESTION = {
    **_PATHS,
    "decision_question": "What is the RetryCap for transient requests?",
    "symbols": ["RetryCap"],
}
_SOURCE = "# Retry policy\n\nRetryCap is four attempts for a transient request. Count each retry.\n"


@pytest.fixture(scope="module")
def endpoints():
    postgres = os.getenv(
        "STRATA_TEST_POSTGRES_DSN", "postgresql://strata:strata@127.0.0.1:15432/strata"
    )
    milvus = os.getenv("STRATA_TEST_MILVUS_URI", "http://127.0.0.1:29530")
    pg = conninfo_to_dict(postgres)
    url = urlsplit(milvus)
    for host, port in (
        (pg.get("host", "localhost"), int(pg.get("port", 5432))),
        (url.hostname, url.port or 19530),
    ):
        try:
            with socket.create_connection((host, port), timeout=3):
                pass
        except OSError as error:
            pytest.skip(
                f"Personal integration socket {host}:{port} unavailable ({type(error).__name__})"
            )
    return postgres, milvus


@asynccontextmanager
async def new_database(admin_dsn: str) -> AsyncIterator[str]:
    name = "strata_personal_" + uuid4().hex
    parsed = urlsplit(admin_dsn)
    dsn = urlunsplit((parsed.scheme, parsed.netloc, "/" + name, parsed.query, ""))
    async with await psycopg.AsyncConnection.connect(
        admin_dsn, autocommit=True
    ) as conn:
        await conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield dsn
        finally:
            await conn.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )


class Workspace:
    def __init__(self, config, admin_dsn, embeds):
        self.config = config
        self.admin_dsn = admin_dsn
        self.embeds = embeds

    async def sql(self, statement, params=(), *, config=None):
        async with await psycopg.AsyncConnection.connect(
            (config or self.config).postgres_dsn,
            row_factory=dict_row,
        ) as conn:
            return await (await conn.execute(statement, params)).fetchall()

    async def rows(self, **options):
        return await self.sql(
            "SELECT * FROM strata_personal_docs ORDER BY file_path", **options
        )

    async def vectors(self, d=None):
        async with open_milvus(self.config) as milvus:
            if not await milvus.exists():
                return ()
            result = (
                milvus.index.iter_all_projection()
                if d is None
                else milvus.index.iter_document_projection(d)
            )
            async with aclosing(result) as rows:
                return tuple([row async for row in rows])


@pytest_asyncio.fixture(loop_scope="module")
async def workspace(tmp_path, endpoints, monkeypatch):
    import torch

    if not torch.cuda.is_available():
        pytest.skip("CUDA is required for Personal acceptance")
    embeds = []
    original = QwenEmbeddingProvider.embed

    async def embed(provider, texts):
        embeds.extend(texts)
        return await original(provider, texts)

    monkeypatch.setattr(QwenEmbeddingProvider, "embed", embed)
    async with new_database(endpoints[0]) as dsn:
        config = StrataConfig(
            postgres_dsn=dsn,
            milvus_uri=endpoints[1],
            milvus_collection="strata_personal_" + uuid4().hex,
            docs_dir=tmp_path / "docs",
            data_dir=tmp_path / "workspace-data",
            embedding_device=os.getenv("STRATA_TEST_EMBEDDING_DEVICE", "cuda"),
            reranker_device=os.getenv("STRATA_TEST_RERANKER_DEVICE", "cuda"),
        )
        config.docs_dir.mkdir()
        try:
            yield Workspace(config, endpoints[0], embeds)
        finally:
            async with open_milvus(config) as milvus:
                if await milvus.exists():
                    await asyncio.to_thread(
                        milvus.client.drop_collection,
                        collection_name=config.milvus_collection,
                    )


@pytest_asyncio.fixture(loop_scope="module")
async def reuse_ingestion_embedding(workspace, monkeypatch):
    """Reuse Qwen within a sync test with many ingestion runs."""
    async with open_embedding(workspace.config) as provider:
        @asynccontextmanager
        async def embedding(_config):
            yield provider

        with monkeypatch.context() as patch:
            patch.setattr(ingestion, "open_embedding", embedding)
            yield


def _kep(root):
    readme = write(root, "kep/README.md", _SOURCE)
    sidecar = write(
        root,
        "kep/kep.yaml",
        "kep-number: 101\ntitle: Original title\nstatus: implemented\n",
    )
    return readme, sidecar


def _pair(row):
    return row["physical_document_id"], row["physical_revision_id"]


async def _actions(config, **kwargs):
    return [row.action for row in await ingestion.ingest(config, **kwargs)]


@pytest.mark.usefixtures("reuse_ingestion_embedding")
async def test_empty_database_and_full_incremental_sync(workspace):
    cfg = workspace.config
    readme, sidecar = _kep(cfg.docs_dir)
    assert await workspace.sql("SELECT to_regclass('documents') AS table_name") == [
        {"table_name": None}
    ]
    assert await _actions(cfg) == ["created"]
    assert await workspace.sql(
        "SELECT domain_id FROM domain_security_state WHERE domain_id=%s",
        (PERSONAL_DOMAIN,),
    ) == [
        {"domain_id": PERSONAL_DOMAIN},
    ]
    (row,) = await workspace.rows()
    physical = _pair(row)
    assert row["published"] and row["doc_id"] == "KEP-101"
    assert (await workspace.sql("SELECT classification_rank FROM documents")) == [
        {"classification_rank": 0}
    ]
    original = await workspace.vectors(physical[0])
    assert original and all(vector.revision_id == physical[1] for vector in original)
    started = len(workspace.embeds)
    assert await _actions(cfg) == ["reused"]

    sidecar.write_text(
        "kep-number: 101\ntitle: New display title\nstatus: implemented\n"
    )
    assert await _actions(cfg) == ["metadata_updated"]
    assert _pair((await workspace.rows())[0]) == physical
    assert await workspace.vectors(physical[0]) == original
    sidecar.write_text("kep-number: 101\ntitle: New display title\nstatus: draft\n")
    assert await _actions(cfg) == ["updated"]
    new = await workspace.vectors(physical[0])
    assert (
        _pair((await workspace.rows())[0]) == physical
        and len(workspace.embeds) == started
    )
    assert {vector.chunk_id for vector in new} == {
        vector.chunk_id for vector in original
    }
    assert all(
        vector.structured_metadata["strata"]["kep_status"] == "draft" for vector in new
    )

    readme.write_text(_SOURCE.replace("four", "six"))
    assert await _actions(cfg) == ["updated"]
    (other,) = await workspace.rows()
    assert other["physical_revision_id"] != physical[1]
    readme.write_text(_SOURCE)
    assert await _actions(cfg) == ["updated"]
    assert _pair((await workspace.rows())[0]) == physical
    assert {vector.revision_id for vector in await workspace.vectors(physical[0])} == {
        physical[1]
    }
    for table in ("chunks", "document_elements"):
        statement = sql.SQL(
            "SELECT DISTINCT revision_id FROM {} WHERE document_id=%s"
        ).format(sql.Identifier(table))
        assert await workspace.sql(statement, (physical[0],)) == [
            {"revision_id": physical[1]}
        ]

    doc(cfg.docs_dir, "kep/README.md", _SOURCE, id="A")
    assert await _actions(cfg) == ["deleted", "created"]
    doc(cfg.docs_dir, "b.md", "# Other rule\n\nTimeout is 10 seconds.\n", id="B")
    assert sorted(await _actions(cfg)) == ["created", "reused"]
    doc(cfg.docs_dir, "kep/README.md", _SOURCE, id="B")
    doc(cfg.docs_dir, "b.md", "# Other rule\n\nTimeout is 10 seconds.\n", id="A")
    assert sorted(await _actions(cfg)) == ["created", "created", "deleted", "deleted"]
    assert [(row["file_path"], row["doc_id"]) for row in await workspace.rows()] == [
        ("b.md", "A"),
        ("kep/README.md", "B"),
    ]
    readme.unlink()
    assert sorted(await _actions(cfg)) == ["deleted", "reused"]
    assert await workspace.vectors(physical[0]) == ()
    assert not (cfg.data_dir / object_path("kep/README.md")).exists()
    assert (
        await workspace.sql(
            "SELECT * FROM documents WHERE document_id=%s", (physical[0],)
        )
        == []
    )


@pytest.mark.usefixtures("reuse_ingestion_embedding")
async def test_recovery_before_and_after_vendor_publish_and_during_projection_and_delete(
    workspace, monkeypatch
):
    cfg = workspace.config
    readme, sidecar = _kep(cfg.docs_dir)
    await ingestion.ingest(cfg)
    (original,) = await workspace.rows()
    d, r = _pair(original)

    async def interrupt(*_args, **_kwargs):
        raise RuntimeError("injected interruption")

    readme.write_text(_SOURCE.replace("four", "six"))
    with monkeypatch.context() as patch:
        patch.setattr(DocumentBuildServices, "publish_revision", interrupt)
        with pytest.raises(RuntimeError, match="injected interruption"):
            await ingestion.ingest(cfg)
    (working,) = await workspace.sql(
        "SELECT current_revision_id, building_revision_id FROM documents WHERE document_id=%s",
        (d,),
    )
    assert working["current_revision_id"] == r and working[
        "building_revision_id"
    ] not in (None, r)
    assert not (await workspace.rows())[0]["published"]
    before_rollback = len(workspace.embeds)
    readme.write_text(_SOURCE)
    await ingestion.ingest(cfg)
    assert len(workspace.embeds) == before_rollback
    assert {row.revision_id for row in await workspace.vectors(d)} == {r}
    assert await _actions(cfg) == ["reused"]

    readme.write_text(_SOURCE.replace("four", "eight"))
    with monkeypatch.context() as patch:
        patch.setattr(PersonalCatalog, "check_pending", interrupt)
        with pytest.raises(RuntimeError, match="injected"):
            await ingestion.ingest(cfg)
    (pending,) = await workspace.rows()
    assert not pending["published"] and pending["physical_revision_id"] != r
    assert await workspace.sql(
        "SELECT ingestion_status,current_revision_id FROM documents WHERE document_id=%s",
        (d,),
    ) == [
        {
            "ingestion_status": "READY",
            "current_revision_id": pending["physical_revision_id"],
        },
    ]
    embeddings = len(workspace.embeds)
    await ingestion.ingest(cfg)
    assert len(workspace.embeds) == embeddings
    assert (await workspace.rows())[0]["published"]

    upsert = MilvusIndexProvider.upsert_structured_metadata_in_place

    async def upsert_then_interrupt(self, rows):
        await upsert(self, rows)
        raise RuntimeError("interrupted after upsert")

    sidecar.write_text("kep-number: 101\ntitle: Keep\nstatus: draft\n")
    with monkeypatch.context() as patch:
        patch.setattr(
            MilvusIndexProvider,
            "upsert_structured_metadata_in_place",
            upsert_then_interrupt,
        )
        with pytest.raises(RuntimeError, match="after upsert"):
            await ingestion.ingest(cfg)
    assert not (await workspace.rows())[0]["published"]
    await ingestion.ingest(cfg)
    assert len(workspace.embeds) == embeddings
    assert (await workspace.rows())[0]["doc_status"] == "draft"

    text = readme.read_bytes()
    readme.unlink()
    delete = MilvusIndexProvider.delete_document

    async def delete_then_interrupt(self, document_id):
        await delete(self, document_id)
        raise RuntimeError("interrupted after vector deletion")

    with monkeypatch.context() as patch:
        patch.setattr(MilvusIndexProvider, "delete_document", delete_then_interrupt)
        with pytest.raises(RuntimeError, match="vector deletion"):
            await ingestion.ingest(cfg)
    assert await workspace.vectors(d) == ()
    assert not (await workspace.rows())[0]["published"]
    assert (cfg.data_dir / object_path("kep/README.md")).is_file()
    readme.write_bytes(text)
    await ingestion.ingest(cfg)
    assert await workspace.vectors(d)
    assert (await workspace.rows())[0]["published"]
    readme.unlink()
    assert await _actions(cfg) == ["deleted"]


@pytest.mark.usefixtures("reuse_ingestion_embedding")
async def test_binding_and_whole_batch_rejection_with_live_backends(
    workspace, monkeypatch
):
    cfg = workspace.config
    invalid = cfg.model_copy(update={"docs_dir": cfg.docs_dir / "missing"})
    with pytest.raises(FileNotFoundError):
        await ingestion.ingest(invalid)
    assert await workspace.sql("SELECT * FROM strata_personal_workspace") == []
    assert await workspace.vectors() == () and not cfg.data_dir.exists()
    async with ingestion.ingest_lock(cfg.postgres_dsn):
        with pytest.raises(ValueError, match="another Personal ingest"):
            await ingestion.ingest(cfg)

    doc(cfg.docs_dir, "a.md", "Do not change the rule.", id="X")
    await ingestion.ingest(cfg)
    original = await workspace.rows()
    actual_vectors = await workspace.vectors()
    other_endpoint = cfg.model_copy(update={"milvus_uri": "http://127.0.0.1:1"})
    with pytest.raises(ValueError, match="workspace binding"):
        await ingestion.ingest(other_endpoint)

    async with new_database(workspace.admin_dsn) as dsn:
        unbound = cfg.model_copy(
            update={"postgres_dsn": dsn, "data_dir": cfg.data_dir.parent / "other-data"}
        )
        with pytest.raises(ValueError, match="nonempty Milvus collection"):
            await ingestion.ingest(unbound)
        assert (
            await workspace.sql(
                "SELECT * FROM strata_personal_workspace", config=unbound
            )
            == []
        )

    added = doc(cfg.docs_dir, "b.md", "Try registering the same ID.", id="X")
    for kwargs, config in (
        ({}, cfg.model_copy(update={"exclude_globs": ("a.md",)})),
        ({"no_sync": True}, cfg.model_copy(update={"exclude_globs": ("a.md",)})),
    ):
        with pytest.raises(ValueError, match="conflicting"):
            await ingestion.ingest(config, **kwargs)
        assert (
            await workspace.rows() == original
            and await workspace.vectors() == actual_vectors
        )
    added.unlink()
    (cfg.docs_dir / "a.md").unlink()
    bad = cfg.docs_dir / "outside.md"
    bad.symlink_to(write(cfg.docs_dir.parent, "outside.md", "outside"))
    with pytest.raises(ValueError, match="escapes"):
        await ingestion.ingest(cfg)
    bad.unlink()
    forbidden = cfg.docs_dir / "unreadable"
    forbidden.mkdir()
    original_iter = Path.iterdir

    def fail(path):
        if path == forbidden:
            raise PermissionError(path)
        return original_iter(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "iterdir", fail)
        with pytest.raises(PermissionError):
            await ingestion.ingest(cfg)
    assert (
        await workspace.rows() == original
        and await workspace.vectors() == actual_vectors
    )


@pytest.mark.usefixtures("reuse_ingestion_embedding")
async def test_bound_published_workspace_rejects_missing_or_empty_collection(workspace):
    cfg = workspace.config
    _kep(cfg.docs_dir)
    await ingestion.ingest(cfg)
    old = await workspace.rows()
    async with open_milvus(cfg) as milvus:
        await asyncio.to_thread(
            milvus.client.drop_collection, collection_name=cfg.milvus_collection
        )
        with pytest.raises(ValueError, match="original Milvus"):
            await ingestion.ingest(cfg)
        assert not await milvus.exists()
        await milvus.index.initialize()
        with pytest.raises(ValueError, match="original Milvus"):
            await ingestion.ingest(cfg)
    assert await workspace.rows() == old


async def test_visible_workspace_is_rejected_and_hidden_workspace_keeps_draft(
    workspace,
):
    config = workspace.config
    source, sidecar = _kep(config.docs_dir)
    sidecar.write_text("kep-number: 101\nstatus: draft\n", encoding="utf-8")
    visible = config.model_copy(update={"data_dir": config.docs_dir / "runtime"})
    with pytest.raises(ValueError, match="STRATA_DATA_DIR outside STRATA_DOCS_DIR"):
        await ingestion.ingest(visible)
    binding = await workspace.sql("SELECT to_regclass('strata_personal_workspace') AS binding")
    assert binding == [{"binding": None}]
    assert await workspace.vectors() == () and not visible.data_dir.exists()

    hidden = config.model_copy(
        update={"data_dir": config.docs_dir / ".strata-data", "rerank_min_score": 0.0}
    )
    assert await _actions(hidden) == ["created"]
    assert await _actions(hidden) == ["reused"]
    (draft,) = await workspace.rows()
    assert draft["published"] and draft["doc_status"] == "draft"
    assert (draft["doc_id"], draft["file_path"]) == ("KEP-101", "kep/README.md")

    async with live_http(hidden) as client:
        answers = []
        for request_id, args in enumerate(
            (_QUESTION, _QUESTION | {"mode": "history"}), 1
        ):
            response = await client.post(
                "/mcp",
                headers={"Accept": "application/json, text/event-stream"},
                json=rpc(
                    "tools/call", request_id, tool_call("query_design_context", args)
                ),
            )
            assert response.status_code == 200
            answers.append(response.json()["result"]["structuredContent"])
        assert answers[0] == {"status": "EXPIRED_OR_DRAFT_ONLY", "evidences": []}
        assert answers[1]["status"] == "OK"
        (historical,) = answers[1]["evidences"]
        assert historical["file_path"] == "kep/README.md"
        assert historical["content"] == source.read_text().rstrip("\n")


async def test_bound_empty_workspace_rejects_collection_filled_by_other_database(
    workspace,
):
    first = workspace.config
    assert await _actions(first) == []
    assert await workspace.sql("SELECT docs_root FROM strata_personal_workspace") == [
        {"docs_root": str(first.docs_dir.resolve())}
    ]
    async with open_milvus(first) as milvus:
        assert await milvus.exists()
    assert await workspace.rows() == [] and await workspace.vectors() == ()

    async with new_database(workspace.admin_dsn) as dsn:
        other = first.model_copy(
            update={
                "postgres_dsn": dsn,
                "docs_dir": first.docs_dir.with_name("other-docs"),
                "data_dir": first.data_dir.with_name("other-data"),
            }
        )
        write(other.docs_dir, "intro.md", "Project B publication.")
        assert await _actions(other) == ["created"]
        original = await workspace.rows(config=other)
        (published,) = original
        vectors = await workspace.vectors()
        assert published["published"] and vectors
        assert {(row.document_id, row.revision_id) for row in vectors} == {
            _pair(published)
        }

        write(first.docs_dir, "intro.md", "Different Project A publication.")
        with pytest.raises(ValueError, match="nonempty Milvus collection"):
            await ingestion.ingest(first)

        assert await workspace.rows() == [] and not first.data_dir.exists()
        assert await workspace.rows(config=other) == original
        assert await workspace.vectors() == vectors


@pytest.mark.usefixtures("reuse_ingestion_embedding")
async def test_deleted_test_plan_file_is_cleaned_but_excluded_directory_is_protected(
    workspace,
):
    config = workspace.config
    top = write(config.docs_dir, "adr/test-plan.md", "Top-level test plan.")
    nested = write(config.docs_dir, "adr/test-plan/x.md", "Directory test plan.")
    assert await _actions(config) == ["created", "created"]
    rows = {row["file_path"]: row for row in await workspace.rows()}
    assert rows.keys() == {"adr/test-plan.md", "adr/test-plan/x.md"}
    top_row = rows["adr/test-plan.md"]
    nested_row = rows["adr/test-plan/x.md"]
    top_d, _ = _pair(top_row)
    nested_d, _ = _pair(nested_row)
    assert await workspace.vectors(top_d)
    preserved = await workspace.vectors(nested_d)
    assert preserved

    top.unlink()
    nested.unlink()
    exclude_directory = config.model_copy(update={"exclude_globs": ("**/test*/",)})
    assert await _actions(exclude_directory) == ["deleted"]
    assert await workspace.rows() == [nested_row]
    assert await workspace.vectors(top_d) == ()
    assert await workspace.vectors(nested_d) == preserved
    assert not (config.data_dir / object_path(top_row["file_path"])).exists()
    assert (config.data_dir / object_path(nested_row["file_path"])).is_file()


@asynccontextmanager
async def live_http(config):
    app = create_http_app(config)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=host,
                port=port,
                lifespan="on",
                ws="none",
                log_config=None,
                access_log=False,
                proxy_headers=False,
                timeout_graceful_shutdown=3,
            )
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(120):
                while not server.started:
                    if task.done():
                        await task
                        pytest.fail("uvicorn exited before startup")
                    await asyncio.sleep(0.03)
            async with httpx.AsyncClient(
                base_url=f"http://{host}:{port}", trust_env=False, timeout=90
            ) as client:
                yield client
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 15)


def _assert_citation(response):
    assert response["status"] == "OK", response
    item = next(
        evidence for evidence in response["evidences"] if evidence["doc_id"] == "retry"
    )
    assert (item["line_start"], item["line_end"]) == (5, 7)
    assert item["content"] == _SOURCE.rstrip("\n")
    assert item["file_path"] == "retry.md"


async def test_live_http_and_unassisted_stdio_cite_frozen_bytes(workspace):
    cfg = workspace.config.model_copy(update={"rerank_min_score": 0.0})
    path = write(
        cfg.docs_dir,
        "retry.md",
        "---\nid: retry\napplies_to: [src/retry/]\n---\n" + _SOURCE,
    )
    # Two YAML keys plus the two delimiters precede the document body.
    raw = path.read_text()
    assert raw.splitlines()[4] == "# Retry policy"
    await ingestion.ingest(cfg)
    # Let the child release its memory before loading the parent's HTTP models.
    async with stdio_process(
        "-m",
        "strata",
        "serve",
        "--transport",
        "stdio",
        environ={
            "STRATA_DOCS_DIR": str(cfg.docs_dir),
            "STRATA_DATA_DIR": str(cfg.data_dir),
            "STRATA_POSTGRES_DSN": cfg.postgres_dsn,
            "STRATA_MILVUS_URI": cfg.milvus_uri,
            "STRATA_MILVUS_COLLECTION": cfg.milvus_collection,
            "STRATA_RERANK_MIN_SCORE": "0",
            "STRATA_EMBEDDING_DEVICE": cfg.embedding_device,
            "STRATA_RERANKER_DEVICE": cfg.reranker_device,
        },
        eof_timeout=30,
    ) as process:
        await initialize(process)
        probe = await call_stdio(process, 2, "probe_design_constraints", _PATHS)
        assert probe["constraints"][0]["doc_id"] == "retry"
        result = await call_stdio(
            process, 3, "query_design_context", _QUESTION, timeout=120
        )
        _assert_citation(result)
        assert (
            result["evidences"][0]["content_sha256"]
            == sha256(path.read_bytes()).hexdigest()
        )
    async with live_http(cfg) as client:
        assert (await client.get("/healthz")).status_code == 200
        for name, args in (
            ("probe_design_constraints", _PATHS),
            ("query_design_context", _QUESTION),
        ):
            response = await client.post(
                "/mcp",
                headers={"Accept": "application/json, text/event-stream"},
                json=rpc("tools/call", 1, tool_call(name, args)),
            )
            assert response.status_code == 200
            result = response.json()["result"]["structuredContent"]
            if name == "probe_design_constraints":
                assert result["constraints"][0]["doc_id"] == "retry"
            else:
                _assert_citation(result)
                assert (
                    result["evidences"][0]["content_sha256"]
                    == sha256(path.read_bytes()).hexdigest()
                )


@pytest.fixture
def codex_cli():
    if os.getenv("STRATA_TEST_CODEX") != "1":
        pytest.skip(
            "host Codex acceptance requires STRATA_TEST_CODEX=1 and a configured model account"
        )
    binary = shutil.which("codex")
    if binary is None:
        pytest.fail("configured Codex acceptance requires codex on PATH")
    return binary


async def test_host_codex_exec_uses_both_personal_tools(codex_cli, workspace, tmp_path):
    cfg = workspace.config.model_copy(update={"rerank_min_score": 0.0})
    path = write(
        cfg.docs_dir,
        "retry.md",
        "---\nid: retry\napplies_to: [src/retry/]\n---\n" + _SOURCE,
    )
    await ingestion.ingest(cfg)
    cwd = tmp_path / "agent-workspace"
    cwd.mkdir()
    async with live_http(cfg) as client:
        url = str(client.base_url.join("/mcp"))
        process = await asyncio.create_subprocess_exec(
            codex_cli,
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "-c",
            f"mcp_servers.strata_personal.url={json.dumps(url)}",
            "-c",
            'web_search="disabled"',
            "-C",
            str(cwd),
            "Use the strata_personal MCP. Call probe_design_constraints for "
            "src/retry/controller.py, then call query_design_context asking what RetryCap "
            "is for transient requests with symbol RetryCap. Cite the returned SHA-256 and source lines.",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=180)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
    assert process.returncode == 0, stderr.decode(errors="replace")
    log = tmp_path / "personal-codex-live.jsonl"
    log.write_bytes(stdout)
    calls = {}
    for line in stdout.splitlines():
        item = json.loads(line).get("item", {})
        if item.get("type") == "mcp_tool_call" and item.get("status") == "completed":
            calls[item["tool"]] = item["result"]
    assert {"probe_design_constraints", "query_design_context"} <= calls.keys()
    evidence = calls["query_design_context"]
    structured = evidence.get("structured_content") or evidence.get("structuredContent")
    if structured is None:
        structured = json.loads(evidence["content"][0]["text"])
    _assert_citation(structured)
    assert (
        structured["evidences"][0]["content_sha256"]
        == sha256(path.read_bytes()).hexdigest()
    )
