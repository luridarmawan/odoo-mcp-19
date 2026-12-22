"""Unauthenticated ``GET /health`` route that pings Odoo.

The MCP front-end can stay up (``/mcp`` answers 401 in ~10 ms) while the
container has lost egress to Odoo, so every tool call times out. This route
checks that Odoo itself answers, with a hard timeout and a short cache so it
cannot be used to put load on Odoo.

- Default: ``GET {ODOO_URL}/web/version`` (rpc addon, ``auth='none'``; the same
  endpoint ``OdooClient.server_version`` reads). No login, no business data.
- ``?deep=1``: ``res.users.search_count`` over JSON-2 with the env service
  credentials, i.e. the path every tool call takes.

Response bodies never contain the Odoo URL, database name, username or
credentials: only ``status``, ``odoo``, ``latency_ms``/``error`` and ``checked_at``.
FastMCP custom routes sit outside the MCP auth middleware, so no token is needed.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

import requests
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import __version__

HEALTH_TIMEOUT_S = float(os.environ.get("MCP_HEALTH_TIMEOUT", "3"))
HEALTH_CACHE_TTL_S = float(os.environ.get("MCP_HEALTH_CACHE_TTL", "10"))

HEALTH_USER_AGENT = f"odoo-mcp-19-health/{__version__}"

Probe = Callable[[float], None]


class ProbeError(Exception):
    """Probe failure with a coarse, non-secret ``kind``."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def classify_error(exc: BaseException) -> str:
    """Map an exception to timeout|connect_refused|dns|http_xxx|tls|bad_response|error."""
    if isinstance(exc, ProbeError):
        return exc.kind
    if isinstance(exc, urllib.error.HTTPError):
        return f"http_{exc.code}"
    if isinstance(exc, requests.exceptions.HTTPError) and exc.response is not None:
        return f"http_{exc.response.status_code}"
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
        return classify_error(exc.reason)
    if isinstance(exc, requests.exceptions.Timeout):
        return "timeout"
    if isinstance(exc, requests.exceptions.SSLError):
        return "tls"
    if isinstance(exc, requests.exceptions.ConnectionError):
        # requests/urllib3 wrap the socket error several levels deep; the
        # message is the only stable place the cause shows up.
        text = str(exc)
        if "Failed to resolve" in text or "Name or service not known" in text or "getaddrinfo" in text:
            return "dns"
        if "Connection refused" in text:
            return "connect_refused"
        if "timed out" in text:
            return "timeout"
        return "error"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(exc, socket.gaierror):
        return "dns"
    if isinstance(exc, ConnectionRefusedError):
        return "connect_refused"
    if isinstance(exc, ssl.SSLError):
        return "tls"
    if isinstance(exc, OSError):
        if exc.errno == errno.ECONNREFUSED:
            return "connect_refused"
        if exc.errno in (errno.ETIMEDOUT, errno.EHOSTUNREACH, errno.ENETUNREACH):
            return "timeout"
    return "error"


def _odoo_url() -> str:
    url = os.environ.get("ODOO_URL")
    if not url:
        from .odoo_client import load_config

        url = load_config()["url"]
    if not re.match(r"^https?://", url):
        url = f"https://{url}"
    return url.rstrip("/")


def _verify_ssl() -> bool:
    return os.environ.get("ODOO_VERIFY_SSL", "1").lower() in ("1", "true", "yes")


def version_probe(timeout: float) -> None:
    """``GET /web/version``: unauthenticated, no business data."""
    url = _odoo_url() + "/web/version"
    ctx = None
    if url.startswith("https://") and not _verify_ssl():
        ctx = ssl._create_unverified_context()  # noqa: S323 - mirrors ODOO_VERIFY_SSL
    # An explicit User-Agent: Cloudflare (error 1010) bans urllib's default
    # "Python-urllib/3.x" signature, which made /health report http_403 while
    # Odoo was up. The deep probe goes through requests and was not affected.
    headers = {"Accept": "application/json", "User-Agent": HEALTH_USER_AGENT}
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        raw = resp.read(65536)
    try:
        payload = json.loads(raw or b"{}")
    except ValueError as e:
        raise ProbeError("bad_response") from e
    if not isinstance(payload, dict) or "version_info" not in payload:
        raise ProbeError("bad_response")


def deep_probe(timeout: float) -> None:
    """``res.users.search_count([])`` over JSON-2 with the env service credentials."""
    from .odoo_client import OdooClient, load_config

    try:
        config = load_config()
    except (FileNotFoundError, KeyError) as e:
        raise ProbeError("no_credentials") from e
    client = OdooClient(
        url=config["url"],
        db=config["db"],
        username=config["username"],
        password=os.environ.get("ODOO_PASSWORD") or config.get("password"),
        api_key=os.environ.get("ODOO_API_KEY"),
        timeout=max(1, int(timeout)),
        verify_ssl=_verify_ssl(),
    )
    try:
        response = client.session.post(
            f"{client.url}/json/2/res.users/search_count",
            json={"domain": []},
            timeout=timeout,
        )
        response.raise_for_status()
        if not isinstance(response.json(), int):
            raise ProbeError("bad_response")
    except ValueError as e:  # JSON decode
        if isinstance(e, ProbeError):
            raise
        raise ProbeError("bad_response") from e
    finally:
        client.session.close()


@dataclass
class _Result:
    status_code: int
    body: dict[str, Any]
    at: float


class HealthChecker:
    """Runs a probe with a hard timeout and caches the result per mode."""

    def __init__(
        self,
        probe: Probe = version_probe,
        deep: Probe = deep_probe,
        timeout: float = HEALTH_TIMEOUT_S,
        ttl: float = HEALTH_CACHE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._probes = {False: probe, True: deep}
        self.timeout = timeout
        self.ttl = ttl
        self._clock = clock
        self._cache: dict[bool, _Result] = {}
        self._locks: dict[bool, asyncio.Lock] = {}

    async def check(self, deep: bool = False) -> tuple[int, dict[str, Any]]:
        cached = self._fresh(deep)
        if cached:
            return cached.status_code, cached.body
        lock = self._locks.setdefault(deep, asyncio.Lock())
        async with lock:  # concurrent requests share one probe
            cached = self._fresh(deep)
            if cached:
                return cached.status_code, cached.body
            result = await self._run(self._probes[deep])
            self._cache[deep] = result
            return result.status_code, result.body

    def _fresh(self, deep: bool) -> Optional[_Result]:
        r = self._cache.get(deep)
        if r and self._clock() - r.at < self.ttl:
            return r
        return None

    async def _run(self, probe: Probe) -> _Result:
        start = time.perf_counter()
        try:
            # The worker thread is bounded by the socket timeout; wait_for
            # guarantees the HTTP answer goes out within ``timeout`` regardless.
            await asyncio.wait_for(asyncio.to_thread(probe, self.timeout), timeout=self.timeout)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 - classify everything
            body: dict[str, Any] = {
                "status": "degraded",
                "odoo": "unreachable",
                "error": classify_error(exc),
                "checked_at": _now_iso(),
            }
            return _Result(503, body, self._clock())
        body = {
            "status": "ok",
            "odoo": "reachable",
            "latency_ms": int((time.perf_counter() - start) * 1000),
            "checked_at": _now_iso(),
        }
        return _Result(200, body, self._clock())


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def make_health_endpoint(checker: HealthChecker) -> Callable[[Request], Awaitable[JSONResponse]]:
    async def health(request: Request) -> JSONResponse:
        deep = request.query_params.get("deep") in ("1", "true", "yes")
        status_code, body = await checker.check(deep=deep)
        return JSONResponse(body, status_code=status_code, headers={"Cache-Control": "no-store"})

    return health


def register_health_route(server: Any, checker: Optional[HealthChecker] = None) -> None:
    """Attach ``GET /health`` to the FastMCP server (custom routes skip MCP auth)."""
    endpoint = make_health_endpoint(checker or HealthChecker())
    server.custom_route("/health", methods=["GET"], include_in_schema=False)(endpoint)
