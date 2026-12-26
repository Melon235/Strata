"""One-run relay to the existing authorized Responses endpoint."""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingUnixStreamServer, UnixStreamServer
from threading import Lock, Thread
from typing import Any, cast

import httpx

from eval.pilot.entry import CONTROL_REQUEST, CONTROL_RESPONSE

ENDPOINT = "https://chatgpt.com/backend-api/codex/responses"
MAX_BODY = 24 * 1024 * 1024
MAX_TOTAL_BODY = 192 * 1024 * 1024
_ALLOWED_TOOLS = frozenset(
    {"exec_command", "write_stdin", "apply_patch", "update_plan", "view_image"}
)


def authorized_headers(auth_file: Path) -> dict[str, str]:
    """Read existing client authorization into the trusted process only."""
    if auth_file.stat().st_mode & 0o077:
        raise ValueError("client authorization file must be private")
    auth = json.loads(auth_file.read_bytes())
    if auth.get("auth_mode") != "chatgpt":
        raise ValueError("the existing ChatGPT Codex authorization is required")
    tokens = auth["tokens"]
    return {
        "Authorization": "Bearer " + tokens["access_token"],
        "ChatGPT-Account-ID": tokens["account_id"],
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Connection": "close",
        "User-Agent": "Strata-P2.2-Relay",
    }


def validate_request(
    body: bytes, model: str, effort: str
) -> tuple[dict[str, Any], list[str]]:
    data = json.loads(body)
    if not isinstance(data, dict):
        raise TypeError("expected a Responses object")
    if (
        data.get("model") != model
        or data.get("reasoning", {}).get("effort") != effort
        or data.get("stream") is not True
        or data.get("store") is not False
        or "previous_response_id" in data
        or "conversation" in data
        or "background" in data
    ):
        raise ValueError("request differs from the frozen model or session contract")
    names = []
    for tool in data.get("tools", []):
        name = tool.get("name")
        if tool.get("type") not in {"function", "custom"} or name not in _ALLOWED_TOOLS:
            inventory = [
                (spec.get("type"), spec.get("name")) for spec in data.get("tools", [])
            ]
            raise ValueError("unexpected tool in inventory: " + json.dumps(inventory))
        names.append(name)
    if "exec_command" not in names or len(set(names)) != len(names):
        raise ValueError(
            f"expected the native shell and unique tool names, received {names}"
        )
    return data, sorted(names)


def strip_interactive_namespace(body: bytes) -> bytes:
    data = json.loads(body)
    original = data.get("tools", [])
    local_tools = [
        tool
        for tool in original
        if (tool.get("type"), tool.get("name")) != ("namespace", "message_user")
    ]
    if len(original) != len(local_tools):
        data["tools"] = local_tools
        return json.dumps(data, separators=(",", ":")).encode()
    return body


def prompt_messages(request: dict[str, Any]) -> list[str]:
    return [
        part["text"]
        for item in request.get("input", [])
        if item.get("role") == "user"
        for part in item.get("content", [])
        if part.get("type") == "input_text"
    ]


def exact_first_prompt(request: dict[str, Any], prompt: str) -> bool:
    messages = prompt_messages(request)
    return messages.count(prompt) == 1 and all(
        message == prompt or message.startswith("<environment_context>")
        for message in messages
    )


class _Relay(ThreadingUnixStreamServer):
    daemon_threads = True
    request_queue_size = 1

    def __init__(
        self,
        socket_path: Path,
        output: Path,
        client: httpx.Client,
        model: str,
        effort: str,
        prompt: str,
        limit: int,
        tools: tuple[str, ...] | None,
    ) -> None:
        self.output = output
        self.client = client
        self.model = model
        self.effort = effort
        self.prompt = prompt
        self.limit = limit
        self.tools = tools
        self.count = 0
        self.bytes = 0
        self.lock = Lock()
        self.admission = Lock()
        super().__init__(str(socket_path), _Handler)

    def note(self, **record: object) -> None:
        with (
            self.lock,
            (self.output / "gateway.jsonl").open("a", encoding="utf-8") as handle,
        ):
            handle.write(
                json.dumps({"unix_ns": time.time_ns(), **record}, sort_keys=True) + "\n"
            )
            handle.flush()
            os.fsync(handle.fileno())

    def admit(self, body: bytes) -> int:
        try:
            data, names = validate_request(body, self.model, self.effort)
            if self.tools is not None and tuple(names) != self.tools:
                raise ValueError(
                    "native tool inventory differs from the sealed preflight"
                )
            if self.count == 0 and not exact_first_prompt(data, self.prompt):
                raise ValueError(
                    "first request does not contain the exact frozen prompt"
                )
            if self.count >= self.limit or self.bytes + len(body) > MAX_TOTAL_BODY:
                raise ValueError("frozen request budget exhausted")
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            self.note(event="rejected", reason=str(error)[:256])
            raise ValueError("relay rejected client request") from None
        self.count += 1
        self.bytes += len(body)
        index = self.count
        if index == 1:
            (self.output / "first-request.json").write_bytes(body)
        self.note(
            event="dispatch",
            request=index,
            bytes=len(body),
            tools=names,
            sha256=hashlib.sha256(body).hexdigest(),
            model=self.model,
            effort=self.effort,
        )
        return index


class _Handler(BaseHTTPRequestHandler):
    def setup(self) -> None:
        self.connection = self.request
        self.connection.settimeout(180)
        self.rfile = self.connection.makefile("rb", self.rbufsize)
        self.wfile = cast(Any, self.connection.makefile("wb", 0))

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        relay = cast(_Relay, self.server)
        if self.path != "/v1/responses":
            relay.note(event="rejected_path")
            self.send_error(404)
            return
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= MAX_BODY:
                raise ValueError("request size outside the relay contract")
            body = strip_interactive_namespace(self.rfile.read(size))
            with relay.admission:
                index = relay.admit(body)
        except (AttributeError, TypeError, ValueError):
            self.send_error(400, "Relay rejected request")
            return

        started = False
        try:
            with relay.client.stream("POST", ENDPOINT, content=body) as upstream:
                relay.note(event="http", request=index, status=upstream.status_code)
                if upstream.status_code != 200:
                    # The error body can contain provider internals. Return only the status.
                    self.send_error(
                        upstream.status_code, "Model endpoint rejected request"
                    )
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                started = True
                for line in upstream.iter_lines():
                    if line.startswith("data: {"):
                        record = json.loads(line.removeprefix("data: "))
                        item = record.get("item", {})
                        if item.get("type") in (
                            "function_call",
                            "custom_tool_call",
                        ) and (
                            item.get("name") not in (relay.tools or _ALLOWED_TOOLS)
                            or item.get("namespace")
                        ):
                            raise ValueError(
                                "model response requested a tool outside the frozen surface"
                            )
                        response = record.get("response", {})
                        returned_model = response.get("model")
                        if returned_model is not None and returned_model != relay.model:
                            relay.note(event="model_mismatch", request=index)
                            raise ValueError("model response differs from frozen model")
                        if record.get("type") in (
                            "response.completed",
                            "response.failed",
                            "response.incomplete",
                            "error",
                        ):
                            relay.note(
                                event=record["type"],
                                request=index,
                                model=returned_model,
                            )
                            self.wfile.write((line + "\n\n").encode())
                            self.wfile.flush()
                            break
                    self.wfile.write((line + "\n").encode())
                    self.wfile.flush()
        except (httpx.HTTPError, OSError, ValueError) as error:
            relay.note(event="stream_error", request=index, kind=type(error).__name__)
            if not started:
                self.send_error(502, "Model endpoint unavailable")


@contextmanager
def relay_gateway(
    socket_path: Path,
    output: Path,
    auth_file: Path,
    model: str,
    effort: str,
    prompt: str,
    limit: int,
    tools: tuple[str, ...] | None = None,
) -> Iterator[None]:
    headers = authorized_headers(auth_file)
    # Honor the existing transport configuration only in the trusted process.
    with (
        httpx.Client(
            headers=headers,
            timeout=httpx.Timeout(150, connect=15),
            follow_redirects=False,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
        ) as client,
        _Relay(
            socket_path, output, client, model, effort, prompt, limit, tools
        ) as relay,
    ):
        socket_path.chmod(0o600)
        thread = Thread(target=relay.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            relay.shutdown()
            thread.join()
            socket_path.unlink(missing_ok=True)


class _LocalControlHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        if self.path != "/v1/responses" or self.headers["Content-Length"] != str(
            len(CONTROL_REQUEST)
        ):
            self.send_error(400)
            return
        if self.rfile.read(len(CONTROL_REQUEST)) != CONTROL_REQUEST:
            self.send_error(400)
            return
        with cast(_LocalControlServer, self.server).trace.open("ab") as log:
            log.write(b"served synthetic control\n")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(CONTROL_RESPONSE)))
        self.end_headers()
        self.wfile.write(CONTROL_RESPONSE)


class _LocalControlServer(UnixStreamServer):
    def __init__(self, socket_path: Path, trace: Path) -> None:
        self.trace = trace
        super().__init__(str(socket_path), _LocalControlHandler)


@contextmanager
def local_control_gateway(socket_path: Path, output: Path) -> Iterator[None]:
    """Serve only the synthetic loopback control over the run's private Unix socket."""
    with _LocalControlServer(socket_path, output / "local-control.log") as server:
        socket_path.chmod(0o600)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()
            socket_path.unlink(missing_ok=True)
