"""Source fetchers. A source failure is returned as a value, never raised."""

from __future__ import annotations

import logging

from ..config import FetchSettings, Source
from ..http import HttpFetcher
from ..models import FetchResult
from .rss import fetch_rss
from .website import fetch_website

log = logging.getLogger(__name__)

__all__ = ["fetch_all", "fetch_rss", "fetch_source", "fetch_website"]


def fetch_source(source: Source, fetcher: HttpFetcher, settings: FetchSettings) -> FetchResult:
    """Fetch one source, converting any failure into a :class:`FetchResult` error."""
    try:
        if source.type == "rss":
            items = fetch_rss(source, fetcher)
        else:
            items = fetch_website(source, fetcher, settings)
    except Exception as exc:  # a bad source must not end the run
        log.exception("Source %r failed", source.name)
        return FetchResult(source_name=source.name, error=f"{type(exc).__name__}: {exc}")

    if source.max_items is not None:
        items = items[: source.max_items]
    log.info("Source %r: %d items", source.name, len(items))
    return FetchResult(source_name=source.name, items=items)


def fetch_all(
    sources: list[Source], fetcher: HttpFetcher, settings: FetchSettings
) -> list[FetchResult]:
    """Fetch every source in order, continuing past failures."""
    return [fetch_source(source, fetcher, settings) for source in sources]
