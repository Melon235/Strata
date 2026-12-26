"""Trusted entry point inside the offline root, outside the solver sandbox."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

_CODEX = "/opt/codex/bin/codex"
_SOCKET = "/relay/gateway.sock"
_PORT = 8765
_MAX_BODY = 24 * 1024 * 1024
CONTROL_REQUEST = b'{"probe":"strata-loopback"}'
CONTROL_RESPONSE = b'{"reply":"strata-loopback"}\n'
CONTROL_BEFORE = "PILOT_LOOPBACK_CONTROL_BEFORE_OK"
CONTROL_AFTER = "PILOT_LOOPBACK_CONTROL_AFTER_OK"


class _GatewayConnection(http.client.HTTPConnection):
    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(_SOCKET)


class _Proxy(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        try:
            size = int(self.headers["Content-Length"])
        except (TypeError, ValueError):
            self.send_error(411)
            return
        if not 0 < size <= _MAX_BODY:
            self.send_error(413)
            return
        upstream = _GatewayConnection("private-gateway", timeout=180)
        started = False
        try:
            upstream.request("POST", self.path, self.rfile.read(size))
            with upstream.getresponse() as response:
                self.send_response(response.status)
                self.send_header(
                    "Content-Type", response.getheader("Content-Type", "text/plain")
                )
                self.end_headers()
                started = True
                while line := response.readline():
                    self.wfile.write(line)
                    self.wfile.flush()
        except (OSError, http.client.HTTPException):
            if not started:
                self.send_error(502)
        finally:
            upstream.close()


def _require_live_loopback_fixture() -> None:
    try:
        with closing(
            http.client.HTTPConnection("127.0.0.1", _PORT, timeout=3)
        ) as client:
            client.request("POST", "/v1/responses", CONTROL_REQUEST)
            with client.getresponse() as response:
                if (
                    response.status != 200
                    or response.read(len(CONTROL_RESPONSE) + 1) != CONTROL_RESPONSE
                ):
                    raise ValueError(
                        "loopback control did not receive the local fixture response"
                    )
    except (OSError, http.client.HTTPException) as exc:
        raise ValueError("loopback control could not reach the local fixture") from exc


def _checked_sandbox_shell() -> int:
    _require_live_loopback_fixture()
    print(CONTROL_BEFORE, flush=True)
    status = subprocess.call(
        [
            _CODEX,
            "sandbox",
            "--permission-profile",
            "pilot",
            "--",
            "/usr/bin/env",
            "-u",
            "CODEX_HOME",
            "-u",
            "XDG_RUNTIME_DIR",
            "/usr/local/bin/python3",
            "/workspace/probe.py",
        ]
    )
    _require_live_loopback_fixture()
    print(CONTROL_AFTER, flush=True)
    return status


def main() -> int:
    args = sys.argv[1:]
    if args not in ([], ["sandbox-check"]):
        raise ValueError("unknown pilot entry mode")
    os.umask(0o077)
    for setting in ("HOME", "CODEX_HOME", "XDG_RUNTIME_DIR"):
        Path(os.environ[setting]).mkdir(mode=0o700)
    shutil.copyfile(
        "/control/config.toml", Path(os.environ["CODEX_HOME"]) / "config.toml"
    )
    if not args:
        print(
            json.dumps({"network": sorted(os.listdir("/sys/class/net"))})
            if Path("/sys/class/net").exists()
            else "isolated sysfs",
            file=sys.stderr,
            flush=True,
        )
    with ThreadingHTTPServer(("127.0.0.1", _PORT), _Proxy) as proxy:
        thread = Thread(target=proxy.serve_forever, daemon=True)
        thread.start()
        try:
            if args:
                return _checked_sandbox_shell()
            return subprocess.call(
                [
                    _CODEX,
                    "exec",
                    "--strict-config",
                    "--ephemeral",
                    "--ignore-rules",
                    "--json",
                    "-C",
                    "/workspace",
                    "-",
                ],
            )
        finally:
            proxy.shutdown()
            thread.join()


if __name__ == "__main__":
    raise SystemExit(main())
