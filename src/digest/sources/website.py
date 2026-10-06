"""Plain web pages: prefer a declared feed, otherwise discover article links."""

from __future__ import annotations

import logging
import re
from urllib.parse import urljoin, urlsplit

from lxml import html as lxml_html

from ..config import FetchSettings, Source
from ..http import HttpFetcher
from ..models import FetchedItem
from .rss import fetch_feed_url

log = logging.getLogger(__name__)

FEED_TYPES = ("application/rss+xml", "application/atom+xml", "application/feed+json")

# Path segments that mean "index or boilerplate", not "article".
_SKIP_SEGMENTS = frozenset(
    {
        "about",
        "account",
        "advertise",
        "author",
        "authors",
        "careers",
        "cart",
        "category",
        "contact",
        "cookie",
        "cookies",
        "feed",
        "jobs",
        "legal",
        "login",
        "newsletter",
        "page",
        "privacy",
        "register",
        "rss",
        "search",
        "signin",
        "signup",
        "subscribe",
        "tag",
        "tags",
        "terms",
        "topic",
        "topics",
    }
)

_SKIP_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".svg", ".pdf", ".zip", ".mp3", ".mp4")

_DATE_IN_PATH = re.compile(r"/(19|20)\d{2}(/|-)")

MIN_TITLE_CHARS = 15


def discover_feed_url(page_html: str, page_url: str) -> str | None:
    """The first ``<link rel="alternate">`` feed declared by the page, if any."""
    try:
        tree = lxml_html.fromstring(page_html)
    except (ValueError, lxml_html.etree.ParserError):
        return None

    for link in tree.xpath("//link[@rel]"):
        rel = (link.get("rel") or "").lower()
        if "alternate" not in rel:
            continue
        link_type = (link.get("type") or "").lower()
        href = link.get("href")
        if href and link_type in FEED_TYPES:
            return urljoin(page_url, href)
    return None


def _same_site(candidate: str, page_url: str) -> bool:
    candidate_host = (urlsplit(candidate).hostname or "").removeprefix("www.")
    page_host = (urlsplit(page_url).hostname or "").removeprefix("www.")
    if not candidate_host or not page_host:
        return False
    return candidate_host == page_host or candidate_host.endswith("." + page_host)


def looks_like_article(url: str, page_url: str) -> bool:
    """Heuristic filter for links that plausibly point at an article."""
    if not url.startswith(("http://", "https://")):
        return False
    if not _same_site(url, page_url):
        return False

    parts = urlsplit(url)
    path = parts.path.lower()
    if path in ("", "/"):
        return False
    if path.endswith(_SKIP_EXTENSIONS):
        return False

    segments = [s for s in path.split("/") if s]
    if any(segment in _SKIP_SEGMENTS for segment in segments):
        return False

    # Articles usually sit below the root, carry a date, or end in a slug.
    if len(segments) >= 2 or _DATE_IN_PATH.search(path):
        return True
    return len(segments) == 1 and ("-" in segments[0] or segments[0].endswith(".html"))


def discover_article_links(
    page_html: str, page_url: str, limit: int
) -> list[tuple[str, str]]:
    """``(url, title)`` pairs for article-looking links, in page order."""
    try:
        tree = lxml_html.fromstring(page_html)
    except (ValueError, lxml_html.etree.ParserError):
        return []

    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for anchor in tree.xpath("//a[@href]"):
        href = (anchor.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "javascript:", "tel:")):
            continue
        absolute = urljoin(page_url, href).split("#", 1)[0]
        if absolute in seen or not looks_like_article(absolute, page_url):
            continue

        title = " ".join((anchor.text_content() or "").split())
        if len(title) < MIN_TITLE_CHARS:
            # Thumbnails and "read more" links; the slug is a poor title.
            continue

        seen.add(absolute)
        found.append((absolute, title))
        if len(found) >= limit:
            break
    return found


def fetch_website(
    source: Source, fetcher: HttpFetcher, settings: FetchSettings
) -> list[FetchedItem]:
    """Fetch a ``website`` source, delegating to the feed fetcher when one exists."""
    page_html = fetcher.get_text(source.url, user_agent=source.user_agent)

    feed_url = discover_feed_url(page_html, source.url)
    if feed_url:
        log.info("Source %r declares a feed at %s — using it", source.name, feed_url)
        return fetch_feed_url(
            feed_url, source.name, fetcher, user_agent=source.user_agent
        )

    links = discover_article_links(page_html, source.url, settings.max_links_per_website)
    log.info("Source %r: discovered %d article links by scraping", source.name, len(links))
    return [
        FetchedItem(source_name=source.name, title=title, url=url) for url, title in links
    ]
