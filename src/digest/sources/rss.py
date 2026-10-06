"""RSS and Atom feeds, via feedparser."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from time import struct_time

import feedparser

from ..config import Source
from ..http import HttpFetcher
from ..models import FetchedItem

log = logging.getLogger(__name__)


def _to_datetime(parsed: struct_time | None) -> datetime | None:
    if not parsed:
        return None
    try:
        return datetime(*parsed[:6], tzinfo=UTC)
    except (TypeError, ValueError):
        return None


def _entry_content(entry) -> str | None:
    """The richest body the feed offers, if any."""
    contents = entry.get("content") or []
    if contents:
        best = max(contents, key=lambda c: len(c.get("value") or ""))
        if best.get("value"):
            return str(best["value"])
    for key in ("summary", "description"):
        value = entry.get(key)
        if value:
            return str(value)
    return None


def parse_feed(raw: bytes, source_name: str) -> list[FetchedItem]:
    """Turn raw feed bytes into items. Malformed-but-parseable feeds are accepted."""
    feed = feedparser.parse(raw)
    if feed.bozo and not feed.entries:
        raise ValueError(f"unparseable feed: {feed.get('bozo_exception', 'unknown error')}")

    items: list[FetchedItem] = []
    for entry in feed.entries:
        link = entry.get("link")
        title = (entry.get("title") or "").strip()
        if not link or not title:
            log.debug("Skipping feed entry with no link or title in %r", source_name)
            continue
        items.append(
            FetchedItem(
                source_name=source_name,
                title=title,
                url=link,
                published_at=_to_datetime(
                    entry.get("published_parsed") or entry.get("updated_parsed")
                ),
                author=(entry.get("author") or None),
                feed_content=_entry_content(entry),
            )
        )
    return items


def fetch_rss(source: Source, fetcher: HttpFetcher) -> list[FetchedItem]:
    response = fetcher.get(source.url, user_agent=source.user_agent)
    return parse_feed(response.content, source.name)


def fetch_feed_url(
    feed_url: str, source_name: str, fetcher: HttpFetcher, *, user_agent: str | None = None
) -> list[FetchedItem]:
    """Fetch an arbitrary feed URL discovered elsewhere (e.g. on a website page)."""
    response = fetcher.get(feed_url, user_agent=user_agent)
    return parse_feed(response.content, source_name)
