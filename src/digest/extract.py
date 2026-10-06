"""Getting the article body: feed content when it is substantial, else the page."""

from __future__ import annotations

import logging

import trafilatura
from lxml import html as lxml_html

from .http import HttpFetcher
from .models import FetchedItem

log = logging.getLogger(__name__)

# Below this, feed content is a teaser rather than the article.
MIN_FEED_TEXT_CHARS = 1200

# Below this, extraction has effectively failed.
MIN_USABLE_CHARS = 200


def html_to_text(markup: str) -> str:
    """Strip tags from a fragment of HTML, collapsing whitespace."""
    if not markup:
        return ""
    if "<" not in markup:
        return " ".join(markup.split())
    try:
        tree = lxml_html.fromstring(markup)
    except (ValueError, lxml_html.etree.ParserError):
        return " ".join(markup.split())
    return " ".join(tree.text_content().split())


def truncate(text: str, max_chars: int) -> str:
    """Cut ``text`` to ``max_chars``, preferring the last word boundary."""
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    boundary = cut.rfind(" ")
    if boundary >= max_chars * 0.8:
        cut = cut[:boundary]
    return cut.rstrip() + " …"


def extract_from_page(url: str, fetcher: HttpFetcher) -> str | None:
    """Fetch ``url`` and pull the main text out of it with trafilatura."""
    page = fetcher.get_text(url)
    text = trafilatura.extract(
        page,
        include_comments=False,
        include_tables=False,
        favor_precision=True,
        url=url,
    )
    return text.strip() if text else None


def headline_text(item: FetchedItem) -> str:
    """All there is to judge when the page cannot be fetched.

    Google News search feeds, for instance, reduce to the headline plus the
    publisher name — enough to judge a corporate event, not enough to summarize.
    """
    snippet = html_to_text(item.feed_content or "")
    if snippet and snippet not in item.title:
        return f"{item.title}\n\n{snippet}"
    return item.title


def extract_text(
    item: FetchedItem,
    fetcher: HttpFetcher,
    max_chars: int,
    *,
    headline_only: bool = False,
) -> str | None:
    """Best available body text for ``item``, truncated for the model.

    With ``headline_only`` the page is never fetched and the headline stands on
    its own. Otherwise returns ``None`` when neither the feed nor the page
    yields usable text.
    """
    if headline_only:
        return truncate(headline_text(item), max_chars)

    feed_text = html_to_text(item.feed_content or "")
    if len(feed_text) >= MIN_FEED_TEXT_CHARS:
        log.debug("Using feed content for %s (%d chars)", item.url, len(feed_text))
        return truncate(feed_text, max_chars)

    try:
        page_text = extract_from_page(item.url, fetcher)
    except Exception as exc:  # noqa: BLE001 - one bad page must not end the run
        log.warning("Extraction failed for %s: %s", item.url, exc)
        page_text = None

    if page_text and len(page_text) >= MIN_USABLE_CHARS:
        log.debug("Using page extraction for %s (%d chars)", item.url, len(page_text))
        return truncate(page_text, max_chars)

    # Fall back to the teaser if the page gave us nothing better.
    if len(feed_text) >= MIN_USABLE_CHARS:
        log.debug("Falling back to short feed content for %s", item.url)
        return truncate(feed_text, max_chars)

    log.info("No usable text for %s — dropping", item.url)
    return None
