"""Tests for the retrying shared HTTP client (wbforms/http.py).

The scripted inner transport plays back a sequence of outcomes — either an
exception to raise or a (status, payload) to respond with — so the retry
behavior can be tested without any network access. Async bodies are driven
via asyncio.run() because pytest-asyncio is not installed (see
tests/api/test_gnd_search.py for the same pattern).
"""

import asyncio

import httpx
import pytest

from wbforms import http as http_module
from wbforms.http import (
    RetryTransport,
    aclose_http_client,
    get_http_client,
    new_retrying_session,
)


class ScriptTransport(httpx.AsyncBaseTransport):
    """Plays back a scripted sequence of exceptions / responses."""

    def __init__(self, script):
        self.script = list(script)
        self.requests = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        outcome = self.script.pop(0) if self.script else (200, {"ok": True})
        if isinstance(outcome, Exception):
            raise outcome
        status, payload = outcome
        return httpx.Response(status, json=payload, request=request)


class HeaderScriptTransport(httpx.AsyncBaseTransport):
    """Like ScriptTransport, but each entry also carries response headers."""

    def __init__(self, script):
        self.script = list(script)
        self.requests = 0

    async def handle_async_request(self, request):
        self.requests += 1
        status, payload, headers = self.script.pop(0)
        return httpx.Response(status, json=payload, headers=headers, request=request)


def _client(inner, **kwargs) -> httpx.AsyncClient:
    kwargs.setdefault("base_delay", 0.0)
    kwargs.setdefault("max_delay", 0.0)
    return httpx.AsyncClient(transport=RetryTransport(inner, **kwargs))


def test_connect_error_is_retried():
    # the Docker DNS hiccup from the logs: EAI_AGAIN -> httpx.ConnectError
    async def run():
        inner = ScriptTransport([httpx.ConnectError("[Errno -3] Try again"), (200, {})])
        async with _client(inner) as client:
            resp = await client.get("https://example.org/api")
        assert resp.status_code == 200
        assert inner.requests == 2

    asyncio.run(run())


def test_retries_exhausted_reraise():
    async def run():
        inner = ScriptTransport([httpx.ConnectError("dns down")] * 5)
        with pytest.raises(httpx.ConnectError):
            async with _client(inner, max_attempts=3) as client:
                await client.get("https://example.org/api")
        assert inner.requests == 3

    asyncio.run(run())


def test_server_error_status_is_retried():
    async def run():
        inner = ScriptTransport([(503, {}), (500, {}), (200, {"ok": True})])
        async with _client(inner) as client:
            resp = await client.get("https://example.org/api")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
        assert inner.requests == 3

    asyncio.run(run())


def test_client_error_status_is_not_retried():
    async def run():
        inner = ScriptTransport([(404, {})])
        async with _client(inner) as client:
            resp = await client.get("https://example.org/api")
        assert resp.status_code == 404
        assert inner.requests == 1

    asyncio.run(run())


def test_non_idempotent_post_is_not_retried():
    async def run():
        inner = ScriptTransport([httpx.ConnectError("boom"), (200, {})])
        with pytest.raises(httpx.ConnectError):
            async with _client(inner) as client:
                await client.post("https://example.org/api", data={"a": "b"})
        assert inner.requests == 1

    asyncio.run(run())


def test_retry_after_header_extends_backoff(monkeypatch):
    delays = []

    async def fake_sleep(d):
        delays.append(d)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(http_module.random, "uniform", lambda a, b: b)

    async def run():
        inner = HeaderScriptTransport([(429, {}, {"Retry-After": "5"}), (200, {}, {})])
        async with _client(inner) as client:
            resp = await client.get("https://example.org/api")
        assert resp.status_code == 200
        assert delays == [5.0]

    asyncio.run(run())


def test_backoff_grows_and_is_capped(monkeypatch):
    delays = []

    async def fake_sleep(d):
        delays.append(d)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(http_module.random, "uniform", lambda a, b: b)

    async def run():
        inner = ScriptTransport([httpx.ConnectError("x")] * 3 + [(200, {})])
        transport = RetryTransport(inner, base_delay=1.0, max_delay=3.0)
        async with httpx.AsyncClient(transport=transport) as client:
            await client.get("https://example.org/api")
        # doubled per attempt, capped at max_delay
        assert delays == [1.0, 2.0, 3.0]

    asyncio.run(run())


def test_shared_client_is_singleton_and_closable():
    async def run():
        c1 = get_http_client()
        c2 = get_http_client()
        assert c1 is c2
        await aclose_http_client()
        assert c1.is_closed
        c3 = get_http_client()
        assert c3 is not c1 and not c3.is_closed
        await aclose_http_client()

    asyncio.run(run())


def test_requests_session_retry_policy():
    session = new_retrying_session()
    adapter = session.get_adapter("https://lobid.org/gnd/140912339.json")
    retry = adapter.max_retries
    assert retry.total == 3 and retry.connect == 3
    assert {429, 500, 502, 503, 504} <= set(retry.status_forcelist)
    assert retry.respect_retry_after_header is True
    assert retry.backoff_factor > 0
    # only idempotent methods are retried
    assert "POST" not in retry.allowed_methods
    assert "GET" in retry.allowed_methods


def test_requests_session_retries_503_until_success():
    """End-to-end against a local server: 503, 503, then 200 (like a
    rate-limiting or overloaded lobid.org)."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    calls = {"n": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls["n"] += 1
            if calls["n"] < 3:
                self.send_response(503)
                self.send_header("Retry-After", "0")
                self.end_headers()
                return
            body = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        session = new_retrying_session()
        resp = session.get(f"http://127.0.0.1:{server.server_port}/gnd/140912339.json", timeout=5)
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
        assert calls["n"] == 3
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_frontend_entity_search_uses_shared_client_with_retry(monkeypatch):
    """entity_search must go through get_http_client() and survive a
    transient ConnectError on the first attempt."""
    from wbforms.api import frontend

    payload = {
        "query": {
            "search": [{"title": "Item:Q123", "titlesnippet": "Grimm", "snippet": "deutscher Philologe"}],
            "searchinfo": {"totalhits": 1},
        },
        "continue": {"sroffset": 20},
    }

    async def run():
        inner = ScriptTransport([httpx.ConnectError("[Errno -3] Try again"), (200, payload)])
        mock = httpx.AsyncClient(transport=RetryTransport(inner, base_delay=0.0, max_delay=0.0))
        monkeypatch.setattr(http_module, "_client", mock)
        try:
            result = await frontend.entity_search(q="Grimm", limit=20, language="de", sroffset=0)
        finally:
            await mock.aclose()
        assert inner.requests == 2
        assert result["results"][0]["id"] == "Q123"
        assert result["continue"] == 20
        assert result["totalhits"] == 1

    asyncio.run(run())
