"""URL normalization and duplicate detection.

Pure functions only, so the interesting edge cases are cheap to unit-test.
"""

from __future__ import annotations

import hashlib
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Query parameters that identify a campaign or referrer rather than content.
TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "igshid",
        "mc_cid",
        "mc_eid",
        "ref",
        "ref_src",
        "referrer",
        "source",
        "spm",
        "_hsenc",
        "_hsmi",
        "vero_id",
        "yclid",
        "at_medium",
        "at_campaign",
        "cmpid",
        "ncid",
        "sh",
        "s",
    }
)

TRACKING_PREFIXES = ("utm_", "pk_", "ga_", "hsa_", "mtm_", "piwik_")

_WORD_RE = re.compile(r"[a-z0-9]+")

# Words that carry no signal when comparing two headlines.
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "for",
        "from",
        "has",
        "have",
        "how",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "were",
        "will",
        "with",
    }
)


def _is_tracking_param(key: str) -> bool:
    lowered = key.lower()
    return lowered in TRACKING_PARAMS or lowered.startswith(TRACKING_PREFIXES)


def normalize_url(url: str) -> str:
    """Canonicalise a URL so the same article from two sources collides.

    Lowercases the scheme and host, drops ``www.``, removes the fragment and
    tracking parameters, sorts the surviving query parameters, and strips a
    trailing slash from the path.
    """
    url = url.strip()
    if not url:
        return ""

    parts = urlsplit(url)
    scheme = parts.scheme.lower() or "https"
    host = parts.hostname or ""
    host = host.lower()
    host = host.removeprefix("www.")

    netloc = host
    if parts.port and parts.port not in (80, 443):
        netloc = f"{host}:{parts.port}"

    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    kept = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(key)
    ]
    query = urlencode(sorted(kept))

    return urlunsplit((scheme, netloc, path, query, ""))


def title_tokens(title: str) -> frozenset[str]:
    """Significant lowercase words in a title."""
    words = _WORD_RE.findall(title.lower())
    return frozenset(w for w in words if w not in _STOPWORDS)


def title_fingerprint(title: str) -> str:
    """A stable hash of a title's significant words, order-independent.

    Catches the same headline syndicated verbatim across sources; near-duplicate
    rewordings are handled by :func:`is_near_duplicate`.
    """
    tokens = sorted(title_tokens(title))
    if not tokens:
        tokens = [title.strip().lower()]
    return hashlib.sha1(" ".join(tokens).encode("utf-8")).hexdigest()


def title_similarity(left: str, right: str) -> float:
    """Jaccard overlap of two titles' significant words, in ``[0, 1]``."""
    a, b = title_tokens(left), title_tokens(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def is_near_duplicate(title: str, others: list[str], threshold: float = 0.7) -> bool:
    """True if ``title`` overlaps any of ``others`` at or above ``threshold``."""
    return near_duplicate_of(title, others, threshold) is not None


def near_duplicate_of(title: str, others: list[str], threshold: float = 0.7) -> str | None:
    """The first of ``others`` that ``title`` overlaps at or above ``threshold``."""
    for other in others:
        if title_similarity(title, other) >= threshold:
            return other
    return None


def content_hash(text: str) -> str:
    """Hash of the extracted text, for spotting identical bodies behind different URLs."""
    collapsed = " ".join(text.split())
    return hashlib.sha256(collapsed.encode("utf-8")).hexdigest()
