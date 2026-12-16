"""Shared outbound HTTP client with a retrying transport.

The search proxies in api/frontend.py call the external Gegenstellen
(FactGrid, Wikidata, lobid.org). Inside Docker the embedded DNS resolver
occasionally answers EAI_AGAIN ("[Errno -3] Try again"), which httpx
surfaces as ConnectError and which used to bubble up as a 500. Creating a
fresh AsyncClient per request also meant a new connection pool — and a new
DNS lookup — for every keystroke.

This module provides one process-wide AsyncClient whose transport retries
idempotent requests (GET/HEAD/...) on connection/timeout errors and on
429/5xx responses, with exponential backoff and jitter.

For the synchronous, requests-based path (GND import via gnd2wikibase's
LobidClient) it also offers new_retrying_session(), a requests.Session with
an HTTPAdapter whose urllib3 Retry policy mirrors the async one.
"""

import asyncio
import logging
import random
from contextlib import suppress

import httpx
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

# Retry policy for calls to the Gegenstellen: 1 initial attempt + 3 retries.
RETRY_MAX_ATTEMPTS = 4
RETRY_BASE_DELAY = 0.3  # seconds; doubled per attempt
RETRY_MAX_DELAY = 3.0  # cap for the backoff
RETRY_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

# DNS hiccups (EAI_AGAIN -> ConnectError), resets and timeouts are all
# transient and worth another attempt.
_RETRYABLE_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.ReadError,
    httpx.WriteError,
    httpx.PoolTimeout,
    httpx.RemoteProtocolError,
)

_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})


class RetryTransport(httpx.AsyncBaseTransport):
    """Transport wrapper that retries idempotent requests with backoff."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport | None = None,
        *,
        max_attempts: int = RETRY_MAX_ATTEMPTS,
        base_delay: float = RETRY_BASE_DELAY,
        max_delay: float = RETRY_MAX_DELAY,
        status_codes: frozenset[int] = RETRY_STATUS_CODES,
    ) -> None:
        self._inner = inner if inner is not None else httpx.AsyncHTTPTransport()
        self._max_attempts = max(1, max_attempts)
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._status_codes = status_codes

    def _backoff(self, attempt: int, response: httpx.Response | None) -> float:
        delay = min(self._max_delay, self._base_delay * 2 ** (attempt - 1))
        if response is not None:
            retry_after = response.headers.get("Retry-After")
            if retry_after is not None:
                with suppress(ValueError):
                    delay = min(max(delay, float(retry_after)), 10.0)
        # full jitter: spread retries so parallel searches don't sync up
        return random.uniform(0, delay)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        retryable = request.method.upper() in _IDEMPOTENT_METHODS
        for attempt in range(1, self._max_attempts + 1):
            try:
                response = await self._inner.handle_async_request(request)
            except _RETRYABLE_ERRORS as exc:
                if not retryable or attempt == self._max_attempts:
                    raise
                delay = self._backoff(attempt, None)
                logger.warning(
                    "Retrying %s %s after %s (attempt %d/%d) in %.2fs",
                    request.method,
                    request.url,
                    exc.__class__.__name__,
                    attempt,
                    self._max_attempts,
                    delay,
                )
                await asyncio.sleep(delay)
                continue
            if retryable and response.status_code in self._status_codes and attempt < self._max_attempts:
                delay = self._backoff(attempt, response)
                logger.warning(
                    "Retrying %s %s after HTTP %d (attempt %d/%d) in %.2fs",
                    request.method,
                    request.url,
                    response.status_code,
                    attempt,
                    self._max_attempts,
                    delay,
                )
                await response.aclose()
                await asyncio.sleep(delay)
                continue
            return response
        raise RuntimeError("unreachable: retry loop must return or raise")


_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    """Return the process-wide shared client (pooling + retry transport)."""
    global _client
    if _client is None or _client.is_closed:
        transport = RetryTransport(
            httpx.AsyncHTTPTransport(
                limits=httpx.Limits(
                    max_connections=20,
                    max_keepalive_connections=10,
                    keepalive_expiry=30.0,
                )
            )
        )
        _client = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(connect=5.0, read=20.0, write=20.0, pool=5.0),
        )
    return _client


async def aclose_http_client() -> None:
    """Close the shared client (called from the FastAPI lifespan)."""
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def new_retrying_session() -> requests.Session:
    """Fresh requests.Session with connect/read/status retries on GET/HEAD.

    Used for the lobid.org record fetch in the GND import (gnd2wikibase's
    LobidClient takes a session). A fresh session per call avoids leaking
    the lobid User-Agent into other users of a shared session. DNS failures
    (EAI_AGAIN -> NameResolutionError/ConnectError) are retried like in the
    async transport above.
    """
    session = requests.Session()
    adapter = HTTPAdapter(
        max_retries=Retry(
            total=RETRY_MAX_ATTEMPTS - 1,
            connect=RETRY_MAX_ATTEMPTS - 1,
            read=RETRY_MAX_ATTEMPTS - 1,
            status=RETRY_MAX_ATTEMPTS - 1,
            backoff_factor=RETRY_BASE_DELAY,
            status_forcelist=tuple(sorted(RETRY_STATUS_CODES)),
            respect_retry_after_header=True,
            allowed_methods=frozenset({"GET", "HEAD", "OPTIONS"}),
        ),
        pool_connections=10,
        pool_maxsize=20,
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session
