"""A small, polite HTTP client shared by every fetcher.

One user agent, one timeout policy, bounded retries with backoff, and a minimum
gap between requests to the same host.
"""

from __future__ import annotations

import logging
import time
from types import TracebackType
from typing import Self
from urllib.parse import urlsplit

import httpx

from .config import FetchSettings

log = logging.getLogger(__name__)

# Status codes worth trying again: transient server-side or rate limiting.
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})


class FetchError(Exception):
    """A request failed after exhausting its retries."""


class HttpFetcher:
    """Blocking HTTP client with per-host throttling and retries."""

    def __init__(self, settings: FetchSettings, *, client: httpx.Client | None = None) -> None:
        self._settings = settings
        self._last_request: dict[str, float] = {}
        self._client = client or httpx.Client(
            headers={
                "User-Agent": settings.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml,"
                "application/rss+xml;q=0.9,*/*;q=0.8",
            },
            timeout=settings.timeout_seconds,
            follow_redirects=True,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _throttle(self, url: str) -> None:
        delay = self._settings.per_host_delay_seconds
        if delay <= 0:
            return
        host = urlsplit(url).netloc
        last = self._last_request.get(host)
        if last is not None:
            wait = delay - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
        self._last_request[host] = time.monotonic()

    def get(self, url: str, *, user_agent: str | None = None) -> httpx.Response:
        """GET ``url``, retrying transient failures.

        ``user_agent`` overrides the configured agent for this request only,
        for hosts that reject the default one.

        Raises :class:`FetchError` if every attempt fails.
        """
        headers = {"User-Agent": user_agent} if user_agent else None
        attempts = self._settings.max_retries + 1
        last_error: str = "no attempt made"

        for attempt in range(1, attempts + 1):
            self._throttle(url)
            try:
                response = self._client.get(url, headers=headers)
            except httpx.HTTPError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                log.debug("GET %s failed (attempt %d/%d): %s", url, attempt, attempts, last_error)
            else:
                if response.status_code in RETRY_STATUS:
                    last_error = f"HTTP {response.status_code}"
                    log.debug(
                        "GET %s returned %d (attempt %d/%d)",
                        url,
                        response.status_code,
                        attempt,
                        attempts,
                    )
                elif response.is_error:
                    # 4xx other than 429 will not improve on a retry.
                    raise FetchError(f"GET {url} failed: HTTP {response.status_code}")
                else:
                    return response

            if attempt < attempts:
                time.sleep(backoff_delay(attempt))

        raise FetchError(f"GET {url} failed after {attempts} attempts: {last_error}")

    def get_text(self, url: str, *, user_agent: str | None = None) -> str:
        return self.get(url, user_agent=user_agent).text


def backoff_delay(attempt: int, *, base: float = 1.0, cap: float = 30.0) -> float:
    """Exponential backoff for ``attempt`` (1-based), capped."""
    return min(base * (2 ** (attempt - 1)), cap)
