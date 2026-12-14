import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock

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
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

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

from strata.pipeline import budget, retrieval, service
budget.load_tokenizers = lambda: object()
retrieval.PersonalSearch = lambda *args: object()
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
async def stdio_process(*arguments, environ=None):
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
    try:
        yield process
    finally:
        process.stdin.close()
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=8)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
        assert stdout == b"", stdout
        assert process.returncode == 0, stderr.decode(errors="replace")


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
