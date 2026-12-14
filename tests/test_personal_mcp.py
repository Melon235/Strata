import asyncio
import builtins
import ctypes
import json
import os
import signal
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
import yaml
from starlette.testclient import TestClient
from test_personal_retrieval import record

from strata import runtime
from strata.config import StrataConfig, load_config
from strata.mcp_server import create_http_app

ROOT = Path(__file__).resolve().parents[1]
_HEADERS = {"accept": "application/json, text/event-stream"}
_PROBE_ARGS = {"file_paths": ["src/a.py"]}
_QUERY_ARGS = {"decision_question": "What behavior does the design require?"}
_STDIO_EOF_TIMEOUT = 8


def tool_call(name, arguments):
    return {"name": name, "arguments": arguments}


def rpc(method, id_=None, params=None):
    message = {"jsonrpc": "2.0", "method": method}
    if id_ is not None:
        message["id"] = id_
    if params is not None:
        message["params"] = params
    return message


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.10", "127.0.0.2"])
def test_http_only_allows_configured_loopback_hosts(host):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        load_config({"STRATA_MCP_HOST": host})
    with pytest.raises(ValidationError):
        load_config({}, mcp_host=host)


def test_ipv6_loopback_and_cuda_contract():
    config = StrataConfig(mcp_host="::1")
    assert "[::1]:*" in config.mcp_allowed_hosts
    assert "http://[::1]:*" in config.mcp_allowed_origins
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="requires a CUDA"):
        StrataConfig(reranker_device="cpu")


@pytest.mark.parametrize(
    ("transport", "flags", "eager"),
    [
        ("stdio", [], False),
        ("stdio", ["--eager-load"], True),
        ("http", [], True),
    ],
)
def test_cli_passes_eager_to_transport(monkeypatch, transport, flags, eager):
    import uvicorn

    from strata import cli, mcp_server

    config = StrataConfig()
    monkeypatch.setattr(cli, "os", SimpleNamespace(environ={}))
    monkeypatch.setattr(cli, "load_config", Mock(return_value=config))
    create_server = Mock()
    create_http_app = Mock()
    run_http = Mock()
    monkeypatch.setattr(mcp_server, "create_server", create_server)
    monkeypatch.setattr(mcp_server, "create_http_app", create_http_app)
    monkeypatch.setattr(uvicorn, "run", run_http)

    assert cli.main(["serve", "--transport", transport, *flags]) == 0
    if transport == "stdio":
        create_server.assert_called_once_with(config, eager=eager)
        create_server.return_value.run.assert_called_once_with(transport="stdio")
        create_http_app.assert_not_called()
    else:
        create_http_app.assert_called_once_with(config, eager=eager)
        assert run_http.call_args.args == (create_http_app.return_value,)
        create_server.assert_not_called()


@pytest.mark.parametrize(
    ("platform", "has_trim", "load_error"),
    [
        pytest.param("linux", True, None, id="glibc"),
        pytest.param("linux", False, OSError, id="missing-libc"),
        pytest.param("linux", False, None, id="missing-symbol"),
        pytest.param("darwin", False, None, id="non-linux"),
    ],
)
def test_collect_model_memory_trims_when_available(
    monkeypatch, platform, has_trim, load_error
):
    events = Mock()
    events.load_libc.side_effect = load_error
    events.load_libc.return_value = (
        SimpleNamespace(malloc_trim=events.trim) if has_trim else object()
    )
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(ctypes, "CDLL", events.load_libc)
    monkeypatch.setattr(runtime.gc, "collect", events.collect)
    cuda = SimpleNamespace(is_available=lambda: True, empty_cache=events.empty_cache)
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=cuda))

    runtime._collect_model_memory()

    expected = [call.collect(), call.empty_cache()]
    if platform == "linux":
        expected.append(call.load_libc("libc.so.6"))
    if has_trim:
        expected.append(call.trim(0))
    assert events.mock_calls == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("cuda_available", [None, False, True])
async def test_model_contexts_release_cuda_cache_without_importing_torch(
    monkeypatch, cuda_available
):
    from atlasrag.providers.embedding.qwen import QwenEmbeddingProvider
    from atlasrag.providers.reranker.bge import BgeRerankerProvider

    providers = []
    load_error = None

    async def initialize(provider, *, allow_download):
        assert not allow_download
        providers.append(provider)
        provider._loaded = object()
        if load_error is not None:
            raise load_error

    monkeypatch.setattr(QwenEmbeddingProvider, "initialize", initialize)
    monkeypatch.setattr(BgeRerankerProvider, "initialize", initialize)

    def empty_cache():
        assert all(provider._loaded is None for provider in providers)

    release = Mock(side_effect=empty_cache)
    if cuda_available is None:
        monkeypatch.delitem(sys.modules, "torch", raising=False)
    else:
        monkeypatch.setitem(
            sys.modules,
            "torch",
            SimpleNamespace(
                cuda=SimpleNamespace(
                    is_available=lambda: cuda_available, empty_cache=release
                )
            ),
        )
    original_import = builtins.__import__

    def deny_torch_import(name, *args, **kwargs):
        assert name.split(".", 1)[0] != "torch", "model cleanup imported torch"
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", deny_torch_import)
    factories = (runtime.open_embedding, runtime.open_reranker)
    for factory in factories:
        async with factory(StrataConfig()) as provider:
            assert provider._loaded is not None
        assert provider._loaded is None

    load_error = RuntimeError("initialization failed")
    for factory in factories:
        with pytest.raises(RuntimeError, match="initialization failed") as raised:
            async with factory(StrataConfig()):
                pytest.fail("failed model initialization entered the context")
        assert raised.value is load_error
        assert providers[-1]._loaded is None
    assert release.call_count == (4 if cuda_available else 0)


@pytest.mark.asyncio
async def test_cancelled_query_preserves_cancellation_through_cleanup_failures(monkeypatch):
    from atlasrag.providers.embedding.qwen import QwenEmbeddingProvider
    from atlasrag.providers.reranker.bge import BgeRerankerProvider

    from strata.pipeline import budget, retrieval

    started = asyncio.Event()
    cancellations = []
    models = []
    closed = []
    fail_cleanup = True

    async def init_embedding(provider, *, allow_download):
        provider._loaded = object()
        models.append(("embedding", provider))

    async def init_reranker(provider, *, allow_download):
        provider._loaded = object()
        models.append(("reranker", provider))
        if not started.is_set():
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError as exc:
                cancellations.append(exc)
                raise

    def empty_cache():
        name, provider = models.pop()
        assert provider._loaded is None
        closed.append(name)
        if fail_cleanup:
            raise RuntimeError("CUDA cache release failed")

    @asynccontextmanager
    async def milvus(_config):
        try:
            yield SimpleNamespace(index=SimpleNamespace(health=AsyncMock()))
        finally:
            await asyncio.sleep(0)
            closed.append("milvus")
            if fail_cleanup:
                raise OSError("Milvus close failed")

    cuda = SimpleNamespace(is_available=lambda: True, empty_cache=empty_cache)
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=cuda))
    monkeypatch.setattr(QwenEmbeddingProvider, "initialize", init_embedding)
    monkeypatch.setattr(BgeRerankerProvider, "initialize", init_reranker)
    monkeypatch.setattr(runtime, "open_milvus", milvus)
    monkeypatch.setattr(budget, "load_tokenizers", object)
    search = object()
    monkeypatch.setattr(retrieval, "PersonalSearch", Mock(return_value=search))

    async with runtime.resource_stack() as resources:
        personal = runtime.PersonalRuntime(StrataConfig(), resources)
        catalog = SimpleNamespace(require_binding=AsyncMock())
        monkeypatch.setattr(personal, "postgres", AsyncMock(return_value=catalog))

        task = asyncio.create_task(personal.query())
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel("cancel first query")
        with pytest.raises(asyncio.CancelledError, match="cancel first query") as raised:
            await task
        assert raised.value is cancellations[0] and task.cancelled()
        assert set(raised.value.__notes__) == {
            "reranker cleanup: RuntimeError",
            "embedding cleanup: RuntimeError",
            "resource stack cleanup: OSError",
        }
        assert not models and closed == ["reranker", "embedding", "milvus"]

        fail_cleanup = False
        assert await personal.query() is search
        assert await personal.query() is search
        assert catalog.require_binding.await_count == 2

    assert not models and closed == ["reranker", "embedding", "milvus"] * 2


@pytest.mark.asyncio
async def test_normal_resource_exit_propagates_failure_after_remaining_cleanup():
    closed = []
    failure = OSError("close failed")

    def fail_to_close():
        closed.append("broken resource")
        raise failure

    with pytest.raises(OSError) as raised:
        async with runtime.resource_stack() as resources:
            resources.callback(closed.append, "older resource")
            resources.callback(fail_to_close)

    assert raised.value is failure
    assert closed == ["broken resource", "older resource"]


def test_compose_is_four_services_on_loopback_and_has_no_required_environment():
    compose = (ROOT / "deploy/docker-compose.yml").read_text(encoding="utf-8")
    value = yaml.safe_load(compose)
    assert value["name"] == "strata-personal"
    assert set(value["services"]) == {"postgres", "etcd", "minio", "milvus"}
    assert sorted(
        port
        for service in value["services"].values()
        for port in service.get("ports", [])
    ) == [
        "127.0.0.1:15432:5432",
        "127.0.0.1:29530:19530",
    ]
    assert ":?" not in compose
    assert not (ROOT / "deploy/Dockerfile").exists()


def test_real_http_sdk_no_auth_strict_arguments_limits_and_ipv6(monkeypatch):
    docs = AsyncMock(return_value=(record("a", applies_to=("src/",)),))
    pg = AsyncMock(return_value=SimpleNamespace(published=docs))
    monkeypatch.setattr(runtime.PersonalRuntime, "postgres", pg)
    config = StrataConfig(mcp_host="::1")
    with TestClient(
        create_http_app(config, eager=False), base_url="http://[::1]:8080"
    ) as client:
        headers = _HEADERS | {"origin": "http://[::1]:8080"}
        assert client.get("/healthz").json() == {
            "status": "ok",
            "service": "strata-personal",
        }
        for name, args in (
            ("probe_design_constraints", _PROBE_ARGS),
            ("query_design_context", _QUERY_ARGS),
        ):
            response = client.post(
                "/mcp",
                headers=headers,
                json=rpc(
                    "tools/call",
                    1,
                    tool_call(name, args | {"tenant": "extra"}),
                ),
            )
            assert response.json()["error"]["code"] == -32602
        response = client.post(
            "/mcp",
            headers=headers,
            json=rpc(
                "tools/call",
                1,
                tool_call("query_design_context", _QUERY_ARGS | {"token_budget": 99}),
            ),
        )
        assert response.json()["error"]["code"] == -32602
        pg.assert_not_awaited()
        listing = client.post("/mcp", headers=headers, json=rpc("tools/list", 2)).json()
        assert {tool["name"] for tool in listing["result"]["tools"]} == {
            "probe_design_constraints",
            "query_design_context",
        }
        assert all(
            tool["annotations"]["readOnlyHint"] for tool in listing["result"]["tools"]
        )
        call = tool_call("probe_design_constraints", _PROBE_ARGS)
        response = client.post("/mcp", headers=headers, json=rpc("tools/call", 3, call))
        assert response.status_code == 200
        result = response.json()["result"]
        assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
        assert result["structuredContent"]["constraints"][0]["doc_id"] == "a"
        assert (
            client.post(
                "/mcp",
                headers=_HEADERS | {"origin": "http://example.net"},
                json=rpc("tools/list", 4),
            ).status_code
            == 403
        )
        response = client.post(
            "/mcp",
            headers=headers | {"content-type": "application/json"},
            content=b" " * 65537,
        )
        assert response.status_code == 413
    docs.return_value = (record("a", applies_to=("src/",), title="Oversize " * 500),)
    bounded = StrataConfig(mcp_host="::1", mcp_max_response_bytes=1024)
    with TestClient(
        create_http_app(bounded, eager=False), base_url="http://[::1]:8080"
    ) as client:
        for request_id, expected_id in ((4, 4), ("x" * 1500, None), ("文" * 500, None)):
            response = client.post(
                "/mcp", headers=headers, json=rpc("tools/call", request_id, call)
            )
            assert response.status_code == 500 and len(response.content) <= 1024
            error = response.json()
            assert error["id"] == expected_id and error["error"]["code"] == -32603
            assert "Oversize" not in response.text


_CHILD = r"""
import asyncio
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace

from anyio import CancelScope
from strata import runtime
from strata.cli import main
from strata.ingestion import schema
from strata.models import StoredDocument

trace = Path(os.environ["STRATA_TEST_STDIO_TRACE"])
scenario = os.environ["STRATA_TEST_STDIO_SCENARIO"]
attempts = 0

def event(label):
    with trace.open("a", encoding="utf-8") as log:
        log.write(label + "\n")

@asynccontextmanager
async def pg(_config):
    event("pg+")
    print("stray provider stdout")
    try:
        yield object()
    finally:
        await asyncio.sleep(0)
        event("pg-")

class Catalog:
    def __init__(self, pool, binding):
        self.pool = pool
    async def require_binding(self):
        event("binding")
    async def published(self):
        event("probe-pg")
        return (StoredDocument(
            doc_id="a", title="Design", file_path="a.md", doc_status="active", raw_status="active",
            content_sha256="a"*64, metadata_hash="b"*64, pipeline_fingerprint="c"*64,
            physical_document_id="doc_"+"d"*64, physical_revision_id="rev_"+"e"*64,
            applies_to=("src/",), published=True,
        ),)

async def health():
    event("milvus-health")

@asynccontextmanager
async def milvus(_config):
    event("milvus+")
    try:
        if scenario == "probe":
            raise RuntimeError("Milvus offline")
        yield SimpleNamespace(index=SimpleNamespace(health=health))
    finally:
        await asyncio.sleep(0)
        event("milvus-")

@asynccontextmanager
async def embedding(_config):
    event("qwen+")
    try:
        yield object()
    finally:
        await asyncio.sleep(0)
        event("qwen-")

@asynccontextmanager
async def reranker(_config):
    global attempts
    attempts += 1
    event("bge+")
    try:
        if attempts == 1 and scenario == "retry":
            raise RuntimeError("first model load fails")
        if attempts == 1 and scenario == "cancel":
            await asyncio.Event().wait()
        yield object()
    finally:
        with CancelScope(shield=True):
            await asyncio.sleep(0)
            event("bge-")

from strata.pipeline import budget

# This lifecycle fixture uses a stub search and needs no PyMilvus imports.
retrieval = ModuleType("strata.pipeline.retrieval")
retrieval.PersonalSearch = lambda *args: object()
retrieval.RankedParent = object
sys.modules[retrieval.__name__] = retrieval

from strata.pipeline import service
budget.load_tokenizers = lambda: object()
async def query(search, request, **config):
    from strata.models import QueryDesignContextResponse, StrataStatus
    event("query")
    assert config["include_alternatives"] is False
    assert config["token_budget"] == 100
    return QueryDesignContextResponse(status=StrataStatus.INSUFFICIENT_EVIDENCE)
service.query = query

schema.PersonalCatalog = Catalog
runtime.open_postgres = pg
runtime.open_milvus = milvus
runtime.open_embedding = embedding
runtime.open_reranker = reranker
raise SystemExit(main(["serve", "--transport", "stdio"]))
"""


@asynccontextmanager
async def stdio_process(*arguments, environ=None, eof_timeout: float | None = None):
    env = (
        os.environ
        | {"HF_HUB_OFFLINE": "1", "PYTHONPATH": str(ROOT / "src")}
        | (environ or {})
    )
    if arguments[0] == "-c":
        bootstrap = (
            "import sys\n"
            f"sys.path.insert(0, {str(ROOT / 'tests')!r})\n"
            "from conftest import enable_sandbox_asyncio\n"
            "enable_sandbox_asyncio()\n"
        )
        arguments = ("-c", bootstrap + arguments[1], *arguments[2:])
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        *arguments,
        cwd=ROOT,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    failure = None
    try:
        yield process
    except BaseException as exc:
        failure = exc
        raise
    finally:
        stderr = b""
        try:
            process.stdin.close()
            capture = asyncio.create_task(process.communicate())
            try:
                timeout = _STDIO_EOF_TIMEOUT if eof_timeout is None else eof_timeout
                async with asyncio.timeout(timeout):
                    stdout, stderr = await asyncio.shield(capture)
            except (TimeoutError, asyncio.CancelledError) as exc:
                diagnostic = failure if failure is not None else exc
                with suppress(ProcessLookupError):
                    process.kill()
                diagnostic.add_note("Sent SIGKILL to the stdio server during teardown")
                try:
                    async with asyncio.timeout(2):
                        _, stderr = await capture
                except TimeoutError:
                    diagnostic.add_note("Timed out draining stdio after SIGKILL")
                raise
            assert stdout == b"", stdout
            assert process.returncode == 0, f"stdio server exited {process.returncode}"
        except (Exception, asyncio.CancelledError) as cleanup:
            if failure is None:
                failure = cleanup
                raise
            failure.add_note(f"stdio teardown raised {cleanup!r}")
        finally:
            if failure is not None and stderr:
                failure.add_note(
                    "stdio stderr tail:\n" + stderr[-4096:].decode(errors="replace")
                )


@pytest.mark.asyncio
async def test_stdio_teardown_keeps_request_timeout_and_captures_stderr(monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "_STDIO_EOF_TIMEOUT", 0.05)
    request_error = TimeoutError("query timed out")
    child = (
        "import sys, time\n"
        "print('diagnostic before shutdown', file=sys.stderr, flush=True)\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    with pytest.raises(TimeoutError, match="query timed out") as raised:
        async with stdio_process("-c", child) as process:
            assert await asyncio.wait_for(process.stdout.readline(), 5) == b"ready\n"
            raise request_error
    assert raised.value is request_error
    assert process.returncode == -signal.SIGKILL
    assert any("diagnostic before shutdown" in note for note in request_error.__notes__)


async def send_stdio(process, message):
    process.stdin.write(json.dumps(message).encode() + b"\n")
    await process.stdin.drain()


async def recv_stdio(process, timeout=8):
    line = await asyncio.wait_for(process.stdout.readline(), timeout)
    assert line, "stdio server exited without a JSON-RPC frame"
    return json.loads(line)


async def initialize(process):
    await send_stdio(
        process,
        rpc(
            "initialize",
            1,
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "personal-tests", "version": "1"},
            },
        ),
    )
    response = await recv_stdio(process)
    assert (
        response["id"] == 1
        and response["result"]["serverInfo"]["name"] == "strata-personal"
    )
    await send_stdio(process, rpc("notifications/initialized"))


async def call_stdio(process, request_id, name, args, *, timeout=8):
    await send_stdio(process, rpc("tools/call", request_id, tool_call(name, args)))
    response = await recv_stdio(process, timeout)
    assert response["id"] == request_id
    result = response["result"]
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    return result["structuredContent"]


@pytest.mark.asyncio
async def test_cold_stdio_cli_does_not_import_heavy_providers(record_property):
    guard = """
import sys
class Guard:
    def find_spec(self, name, *args):
        if name in {"torch", "transformers", "huggingface_hub", "pymilvus", "psycopg"}:
            raise AssertionError(name + " was imported before any tool called")
sys.meta_path.insert(0, Guard())
from strata.cli import main
raise SystemExit(main(["serve", "--transport", "stdio"]))
"""
    started = monotonic()
    async with stdio_process("-c", guard) as process:
        await initialize(process)
        record_property(
            "personal_stdio_cold_handshake_seconds", round(monotonic() - started, 3)
        )
        await send_stdio(process, rpc("tools/list", 2))
        assert len((await recv_stdio(process))["result"]["tools"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["probe", "first-query", "retry", "cancel"])
async def test_real_stdio_tools_retry_cancel_and_eof(tmp_path, scenario):
    trace = tmp_path / "stdio.txt"
    options = _QUERY_ARGS | {"token_budget": 100, "include_alternatives": False}
    async with stdio_process(
        "-c",
        _CHILD,
        environ={
            "STRATA_TEST_STDIO_TRACE": str(trace),
            "STRATA_TEST_STDIO_SCENARIO": scenario,
        },
    ) as process:
        await initialize(process)
        assert not trace.exists()
        if scenario == "probe":
            result = await call_stdio(
                process, 2, "probe_design_constraints", _PROBE_ARGS
            )
            assert result["constraints"][0]["doc_id"] == "a"
            assert trace.read_text().splitlines() == ["pg+", "probe-pg"]
            assert await call_stdio(process, 3, "query_design_context", options) == {
                "status": "SERVICE_ERROR",
                "evidences": [],
            }
        elif scenario == "retry":
            assert await call_stdio(process, 2, "query_design_context", options) == {
                "status": "SERVICE_ERROR",
                "evidences": [],
            }
            assert trace.read_text().splitlines()[-3:] == ["bge-", "qwen-", "milvus-"]
        elif scenario == "cancel":
            await send_stdio(
                process,
                rpc("tools/call", 2, tool_call("query_design_context", options)),
            )
            async with asyncio.timeout(5):
                while not trace.exists() or "bge+" not in trace.read_text():
                    await asyncio.sleep(0.01)
                await send_stdio(
                    process, rpc("notifications/cancelled", params={"requestId": 2})
                )
                while "milvus-" not in trace.read_text().splitlines():
                    await asyncio.sleep(0.01)
            assert trace.read_text().splitlines()[-3:] == ["bge-", "qwen-", "milvus-"]
        if scenario != "first-query":
            assert (
                await call_stdio(process, 4, "probe_design_constraints", _PROBE_ARGS)
            )["status"] == "OK"
        if scenario != "probe":
            for request_id in (5, 6):
                await send_stdio(
                    process,
                    rpc(
                        "tools/call",
                        request_id,
                        tool_call("query_design_context", options),
                    ),
                )
            responses = [await recv_stdio(process), await recv_stdio(process)]
            assert {response["id"] for response in responses} == {5, 6}
            assert all(
                response["result"]["structuredContent"]["status"]
                == "INSUFFICIENT_EVIDENCE"
                for response in responses
            )
    events = trace.read_text().splitlines()
    assert events.count("pg+") == events.count("pg-") == 1
    if scenario != "probe":
        assert events[-4:] == ["bge-", "qwen-", "milvus-", "pg-"]
        assert (
            events.count("milvus+")
            == events.count("milvus-")
            == (1 if scenario == "first-query" else 2)
        )
    else:
        assert events[-1] == "pg-" and "qwen+" not in events
