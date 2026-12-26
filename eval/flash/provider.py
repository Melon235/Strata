"""The trusted host transport for the official CNY Flash experiment."""

from __future__ import annotations

import http.client
import os
import re
import socket
import ssl
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from stat import S_IMODE, S_ISREG
from typing import Any

import httpx
import yaml  # type: ignore[import-untyped]

from eval.flash.budget import RESERVATION, UNIT

MODEL = "deepseek-flash"
EFFORT = "high"
HOST = "api.deepseek.com"
RESPONSE_PATH = "/responses"
RESPONSES = f"https://{HOST}{RESPONSE_PATH}"
BALANCE = f"https://{HOST}/user/balance"
TCP_TIMEOUT = 4
TLS_ATTEMPTS = 24
PROVIDER_REJECTION = frozenset({401, 402, 403})


def _official_key(credentials: Path) -> str:
    try:
        fd = os.open(credentials, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (
                not S_ISREG(info.st_mode)
                or S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.getuid()
            ):
                raise ValueError(
                    "the Harness credential source must be an owned 0600 file"
                )
            key = yaml.safe_load(handle)["refs"]["DEEPSEEK_API_KEY"]
        if (
            not isinstance(key, str)
            or re.fullmatch(r"sk-[A-Za-z0-9_-]{16,128}", key) is None
        ):
            raise ValueError(
                "the official DeepSeek key is missing from the Harness reference"
            )
    except (OSError, KeyError, TypeError, yaml.YAMLError):
        raise ValueError(
            "cannot read the official DeepSeek key from its Harness reference"
        ) from None
    return key


def _headers(key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Accept-Encoding": "identity",
        "Connection": "close",
        "User-Agent": "Strata-P2.2-Flash",
    }


def official_client(credentials: Path) -> httpx.Client:
    return httpx.Client(
        headers=_headers(_official_key(credentials)),
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(155, connect=15),
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
    )


class _DispatchConnection(http.client.HTTPSConnection):
    before_send: Callable[[], None] | None = None

    def send(self, data: Any) -> None:
        if self.before_send is not None:
            check = self.before_send
            self.before_send = None
            check()
        super().send(data)


class OfficialResponses:
    """Prepare an authenticated TLS channel before any billable HTTP dispatch."""

    def __init__(self, credentials: Path) -> None:
        self._headers = _headers(_official_key(credentials))
        self._context = ssl.create_default_context()
        self._context.set_alpn_protocols(["http/1.1"])

    def _connect(self, deadline: float) -> ssl.SSLSocket:
        # Use only addresses returned for the official hostname. IPv6 has no
        # route on this execution host. Each failed attempt ends before HTTP.
        addresses = list(
            dict.fromkeys(
                info[4]
                for info in socket.getaddrinfo(
                    HOST, 443, socket.AF_INET, socket.SOCK_STREAM
                )
            )
        )
        for address in (addresses * TLS_ATTEMPTS)[:TLS_ATTEMPTS]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            plain = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                plain.settimeout(min(TCP_TIMEOUT, remaining))
                plain.connect(address)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    plain.close()
                    break
                plain.settimeout(min(TCP_TIMEOUT, remaining))
                tls = self._context.wrap_socket(plain, server_hostname=HOST)
            except ssl.SSLCertVerificationError:
                plain.close()
                raise
            except OSError:
                plain.close()
                time.sleep(max(0, min(0.2, deadline - time.monotonic())))
                continue
            tls.settimeout(150)
            return tls
        raise ConnectionError("official IPv4 TLS preconnect unavailable")

    @contextmanager
    def connection(self, deadline: float) -> Iterator[_DispatchConnection]:
        with closing(
            _DispatchConnection(HOST, context=self._context, timeout=150)
        ) as connection:
            connection.sock = self._connect(min(deadline, time.monotonic() + 115))
            connection.auto_open = 0
            yield connection

    def send(
        self,
        connection: _DispatchConnection,
        body: bytes,
        *,
        before_send: Callable[[], None],
    ) -> http.client.HTTPResponse:
        connection.before_send = before_send
        connection.request("POST", RESPONSE_PATH, body=body, headers=self._headers)
        return connection.getresponse()


def query_balance(client: httpx.Client) -> dict[str, Any]:
    obs: dict[str, Any] = {
        "checked_utc": datetime.now(UTC).isoformat(),
        "sufficient_for_reservation": False,
    }
    try:
        response = client.get(BALANCE, headers={"Accept": "application/json"})
    except httpx.HTTPError as error:
        return {**obs, "transport_error": type(error).__name__}
    obs["http_status"] = response.status_code
    if response.status_code != 200:
        return obs
    try:
        data = response.json()
        cny = [
            Decimal(item["total_balance"])
            for item in data["balance_infos"]
            if item["currency"] == "CNY"
        ]
        if len(cny) == 1 and cny[0].is_finite():
            obs["cny_balance"] = str(cny[0])
            obs["sufficient_for_reservation"] = (
                data["is_available"] is True and cny[0] * UNIT >= RESERVATION
            )
    except (AttributeError, InvalidOperation, KeyError, TypeError, ValueError):
        obs["invalid_balance_response"] = True
    return obs
