"""GET /health: unauthenticated Odoo reachability probe (hard timeout, 10 s cache)."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastmcp import FastMCP
from fastmcp.server.auth import StaticTokenVerifier
from starlette.testclient import TestClient

from odoo_mcp import health as h

SECRET_DB = "qhome_prod_db"
SECRET_USER = "svc-mcp@example.invalid"
SECRET_KEY = "sk-very-secret-api-key"


class _FakeOdoo(BaseHTTPRequestHandler):
    version_calls = 0
    deep_calls = 0
    status = 200
    last_auth: str | None = None
    last_user_agent: str | None = None

    def do_GET(self):  # noqa: N802
        assert self.path == "/web/version"
        type(self).version_calls += 1
        type(self).last_user_agent = self.headers.get("User-Agent")
        self._reply({"server_version": "19.0", "version_info": [19, 0, 0, "final", 0, ""]})

    def do_POST(self):  # noqa: N802
        assert self.path == "/json/2/res.users/search_count"
        type(self).deep_calls += 1
        type(self).last_auth = self.headers.get("Authorization")
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self._reply(7)

    def _reply(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def _set_env(monkeypatch, url: str) -> None:
    monkeypatch.setenv("ODOO_URL", url)
    monkeypatch.setenv("ODOO_DB", SECRET_DB)
    monkeypatch.setenv("ODOO_USERNAME", SECRET_USER)
    monkeypatch.setenv("ODOO_API_KEY", SECRET_KEY)
    monkeypatch.delenv("ODOO_PASSWORD", raising=False)
    monkeypatch.delenv("ODOO_CONFIG_DIR", raising=False)


@pytest.fixture
def fake_odoo(monkeypatch):
    _FakeOdoo.version_calls = _FakeOdoo.deep_calls = 0
    _FakeOdoo.status = 200
    _FakeOdoo.last_auth = None
    _FakeOdoo.last_user_agent = None
    srv = HTTPServer(("127.0.0.1", 0), _FakeOdoo)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _set_env(monkeypatch, f"http://127.0.0.1:{srv.server_port}")
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def blackhole(monkeypatch):
    """Accepts TCP but never answers, like the egress hang seen in production."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    _set_env(monkeypatch, f"http://127.0.0.1:{sock.getsockname()[1]}")
    yield sock
    sock.close()


@pytest.fixture
def refused(monkeypatch):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    _set_env(monkeypatch, f"http://127.0.0.1:{port}")


def _client(checker: h.HealthChecker | None = None, auth=None) -> TestClient:
    server = FastMCP("health-test", auth=auth)
    h.register_health_route(server, checker or h.HealthChecker(ttl=10))
    return TestClient(server.http_app())


def _assert_no_secrets(text: str, *extra: str) -> None:
    for secret in (SECRET_DB, SECRET_USER, SECRET_KEY, "127.0.0.1", "http://", *extra):
        assert secret not in text


def test_ok(fake_odoo):
    r = _client().get("/health")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"status", "odoo", "latency_ms", "checked_at"}
    assert body["status"] == "ok" and body["odoo"] == "reachable"
    assert isinstance(body["latency_ms"], int)
    assert r.headers["cache-control"] == "no-store"
    _assert_no_secrets(r.text)


def test_version_probe_sends_its_own_user_agent(fake_odoo):
    """Cloudflare error 1010 bans urllib's default "Python-urllib/3.x" signature (403)."""
    assert _client().get("/health").status_code == 200
    ua = _FakeOdoo.last_user_agent or ""
    assert ua.startswith("odoo-mcp-19-health/")
    assert "Python-urllib" not in ua


def test_timeout_answers_503_within_4s(blackhole):
    start = time.monotonic()
    r = _client(h.HealthChecker(timeout=3)).get("/health")
    elapsed = time.monotonic() - start
    assert r.status_code == 503
    assert r.json()["error"] == "timeout"
    assert elapsed <= 4.0


def test_connect_refused(refused):
    r = _client().get("/health")
    assert r.status_code == 503
    body = r.json()
    assert set(body) == {"status", "odoo", "error", "checked_at"}
    assert body == {**body, "status": "degraded", "odoo": "unreachable", "error": "connect_refused"}
    _assert_no_secrets(r.text)


def test_dns(monkeypatch):
    _set_env(monkeypatch, "http://odoo.does-not-exist.invalid")
    r = _client().get("/health")
    assert r.status_code == 503
    assert r.json()["error"] in ("dns", "timeout")  # sandboxed resolvers may hang
    _assert_no_secrets(r.text, "does-not-exist")


def test_http_error_status(fake_odoo):
    _FakeOdoo.status = 502
    r = _client().get("/health")
    assert r.status_code == 503
    assert r.json()["error"] == "http_502"


def test_bad_response(monkeypatch):
    class NotOdoo(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<html>captive portal</html>")

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), NotOdoo)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        _set_env(monkeypatch, f"http://127.0.0.1:{srv.server_port}")
        r = _client().get("/health")
        assert r.status_code == 503 and r.json()["error"] == "bad_response"
    finally:
        srv.shutdown()
        srv.server_close()


def test_cache_holds_for_ttl(fake_odoo):
    now = [1000.0]
    client = _client(h.HealthChecker(ttl=10, clock=lambda: now[0]))
    for _ in range(5):
        assert client.get("/health").status_code == 200
    assert _FakeOdoo.version_calls == 1
    now[0] += 9.9
    client.get("/health")
    assert _FakeOdoo.version_calls == 1
    now[0] += 0.2
    client.get("/health")
    assert _FakeOdoo.version_calls == 2


def test_concurrent_requests_share_one_probe():
    calls = 0

    def slow_probe(timeout):
        nonlocal calls
        calls += 1
        time.sleep(0.2)

    checker = h.HealthChecker(probe=slow_probe, ttl=10)

    async def run():
        return await asyncio.gather(*(checker.check() for _ in range(20)))

    results = asyncio.run(run())
    assert calls == 1
    assert all(code == 200 for code, _ in results)


def test_unauthenticated_while_mcp_requires_token(fake_odoo):
    auth = StaticTokenVerifier(tokens={"tok": {"client_id": "c", "scopes": ["read"]}})
    client = _client(auth=auth)
    assert client.get("/health").status_code == 200
    assert client.post("/mcp", json={}).status_code == 401


def test_get_only(fake_odoo):
    assert _client().post("/health").status_code == 405


def test_deep_uses_json2_with_service_key(fake_odoo):
    r = _client().get("/health?deep=1")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert _FakeOdoo.deep_calls == 1 and _FakeOdoo.version_calls == 0
    assert _FakeOdoo.last_auth == f"Bearer {SECRET_KEY}"
    _assert_no_secrets(r.text)


def test_deep_and_shallow_cached_separately(fake_odoo):
    client = _client()
    client.get("/health")
    client.get("/health?deep=1")
    client.get("/health")
    client.get("/health?deep=1")
    assert (_FakeOdoo.version_calls, _FakeOdoo.deep_calls) == (1, 1)


def test_deep_http_error(fake_odoo):
    _FakeOdoo.status = 401
    r = _client().get("/health?deep=1")
    assert r.status_code == 503 and r.json()["error"] == "http_401"
    _assert_no_secrets(r.text)


def test_deep_without_env_credentials(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ODOO_URL", "http://127.0.0.1:9")
    for var in ("ODOO_DB", "ODOO_USERNAME", "ODOO_API_KEY", "ODOO_PASSWORD", "ODOO_CONFIG_DIR"):
        monkeypatch.delenv(var, raising=False)
    r = _client().get("/health?deep=1")
    assert r.status_code == 503 and r.json()["error"] == "no_credentials"


def test_route_registered_on_the_real_server():
    from odoo_mcp.server import mcp

    paths = [getattr(route, "path", None) for route in mcp._get_additional_http_routes()]
    assert "/health" in paths


@pytest.mark.parametrize(
    "exc,kind",
    [
        (TimeoutError(), "timeout"),
        (asyncio.TimeoutError(), "timeout"),
        (socket.gaierror(-2, "Name or service not known"), "dns"),
        (ConnectionRefusedError(), "connect_refused"),
        (h.ProbeError("bad_response"), "bad_response"),
        (RuntimeError("boom"), "error"),
    ],
)
def test_classify_error(exc, kind):
    assert h.classify_error(exc) == kind
