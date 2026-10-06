"""Plain data carried between pipeline stages."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class FetchedItem:
    """One item as it came off a source, before dedupe or extraction."""

    source_name: str
    title: str
    url: str
    published_at: datetime | None = None
    author: str | None = None
    feed_content: str | None = None


@dataclass
class FetchResult:
    """Outcome of fetching a single source. Failures are values, not exceptions."""

    source_name: str
    items: list[FetchedItem] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass
class Article:
    """A new, deduped item with its text extracted and stored."""

    id: int
    source_name: str
    title: str
    url_normalized: str
    url_original: str
    text: str
    published_at: datetime | None = None
    author: str | None = None
    # True when only the headline was available, so no summary is generated.
    headline_only: bool = False


@dataclass
class Score:
    """The relevance verdict for one article."""

    llm_score: float
    llm_reason: str
    learned_score: float | None
    final_score: float


@dataclass
class ScoredArticle:
    article: Article
    score: Score
    kept: bool = False
    drop_reason: str | None = None


@dataclass
class DigestItem:
    """A selected, summarized article as it appears in the delivered digest."""

    short_id: str
    position: int
    article: Article
    summary: str
    score: Score


@dataclass
class RunCounts:
    fetched: int = 0
    new: int = 0
    selected: int = 0
    summarized: int = 0
