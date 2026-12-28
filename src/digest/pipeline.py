"""One digest run, start to finish."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

import numpy as np

from . import db, dedupe, render
from .config import Config
from .extract import extract_text
from .http import HttpFetcher
from .models import Article, DigestItem, FetchedItem, RunCounts
from .notify import Notifier
from .notify.base import NotifyError
from .ollama import OllamaClient
from .preferences import PreferenceStore, vector_to_blob
from .scoring import score_article
from .shortid import generate_short_id
from .summarize import summarize_article
from .timing import RunTimer

log = logging.getLogger(__name__)

# Titles this similar across sources are treated as the same story.
TITLE_DUP_THRESHOLD = 0.7

# How much of an article is embedded for the preference signal.
EMBED_CHARS = 2000


def embedding_payload(prefix: str, title: str, text: str) -> str:
    """What gets embedded for an article. Shared with the re-embed backfill."""
    return f"{prefix}{title}\n\n{text[:EMBED_CHARS]}"


@dataclass
class RunOutcome:
    run_id: int
    status: str
    counts: RunCounts
    items: list[DigestItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    # Articles stored by this run, for post-delivery enrichment.
    article_ids: list[int] = field(default_factory=list)


class DigestPipeline:
    """Wires the stages together. Everything it needs is injected."""

    def __init__(
        self,
        config: Config,
        conn,
        ollama: OllamaClient,
        fetcher: HttpFetcher,
        notifier: Notifier,
        *,
        sources: list | None = None,
        lookback_hours: int | None = None,
        stream: str = "digest",
    ) -> None:
        """``sources``, ``lookback_hours`` and ``stream`` let the cyber attack
        search reuse the collection stages with its own sources and window."""
        self._config = config
        self._conn = conn
        self._ollama = ollama
        self._fetcher = fetcher
        self._notifier = notifier
        self._settings = config.settings
        self._sources = sources if sources is not None else config.sources
        self._lookback_hours = lookback_hours or config.settings.selection.lookback_hours
        self._stream = stream
        self._sources_by_name = {source.name: source for source in self._sources}
        self._timer = RunTimer()
        self._sightings: dict[tuple[str, str], dict] = {}
        self._preferences = PreferenceStore(
            conn,
            embedding_model=self._settings.ollama.embedding_model,
            min_ratings=self._settings.selection.min_ratings_for_learning,
            top_k=self._settings.selection.top_k_similar,
        )

    # ------------------------------------------------------------------ #
    # stages
    # ------------------------------------------------------------------ #

    def _fetch(self, run_id: int, errors: list[str]) -> list[FetchedItem]:
        from .sources import fetch_source

        results = []
        for source in [s for s in self._sources if s.enabled]:
            with self._timer.time("fetch_source") as elapsed:
                result = fetch_source(source, self._fetcher, self._settings.fetch)
            log.info(
                "fetch[%s] %.2fs %d item(s)%s",
                source.name,
                elapsed.seconds,
                len(result.items),
                "" if result.ok else f" FAILED: {result.error}",
            )
            results.append(result)

        items: list[FetchedItem] = []
        for result in results:
            db.record_source_fetch(
                self._conn,
                run_id,
                result.source_name,
                status="ok" if result.ok else "failed",
                n_items=len(result.items),
                error=result.error,
            )
            if result.ok:
                items.extend(result.items)
            else:
                errors.append(f"{result.source_name}: {result.error}")
        return items

    def _within_lookback(self, item: FetchedItem) -> bool:
        """Items with no date are kept — scraped pages rarely carry one."""
        if item.published_at is None:
            return True
        cutoff = datetime.now(UTC) - timedelta(hours=self._lookback_hours)
        published = item.published_at
        if published.tzinfo is None:
            published = published.replace(tzinfo=UTC)
        return published >= cutoff

    def _dedupe(self, items: list[FetchedItem]) -> list[FetchedItem]:
        """Drop stale items, URLs already stored, and repeats of the same story."""
        cutoff_iso = (
            datetime.now().astimezone()
            - timedelta(hours=self._lookback_hours * 2)
        ).isoformat(timespec="seconds")

        seen_urls = db.known_urls(self._conn)
        seen_fingerprints = db.known_title_fingerprints(self._conn, since=cutoff_iso)
        recent_titles = db.recent_titles(self._conn, cutoff_iso)

        kept: list[FetchedItem] = []
        for item in items:
            normalized = dedupe.normalize_url(item.url)
            if not normalized:
                log.debug("Dropping item with unusable URL %r", item.url)
                continue

            if not self._within_lookback(item):
                log.debug("Dropping %s: outside the lookback window", item.url)
                self._sight(item, normalized, "stale", ("url", normalized))
                continue
            if normalized in seen_urls:
                log.debug("Dropping %s: already in the database", normalized)
                self._sight(item, normalized, "duplicate_url", ("url", normalized))
                continue

            fingerprint = dedupe.title_fingerprint(item.title)
            if fingerprint in seen_fingerprints:
                log.debug("Dropping %s: identical title already seen", item.title)
                self._sight(item, normalized, "duplicate_title", ("fingerprint", fingerprint))
                continue
            match = dedupe.near_duplicate_of(item.title, recent_titles, TITLE_DUP_THRESHOLD)
            if match is not None:
                log.debug("Dropping %s: near-duplicate title", item.title)
                self._sight(item, normalized, "near_duplicate", ("title", match))
                continue

            seen_urls.add(normalized)
            seen_fingerprints.add(fingerprint)
            recent_titles.append(item.title)
            kept.append(item)
            # Outcome is settled once extraction has been tried.
            self._sight(item, normalized, "no_text", ("url", normalized))

        return kept

    # ------------------------------------------------------------------ #
    # sightings
    # ------------------------------------------------------------------ #

    def _sight(
        self, item: FetchedItem, normalized: str, outcome: str, match: tuple[str, str]
    ) -> None:
        key = (normalized, item.source_name)
        if key in self._sightings:
            return  # listed twice in one fetch: the first decision stands
        self._sightings[key] = {
            "url_normalized": normalized,
            "source_name": item.source_name,
            "url_original": item.url,
            "title": item.title,
            "published_at": item.published_at.isoformat() if item.published_at else None,
            "outcome": outcome,
            "match": match,
        }

    def _settle_sighting(self, item: FetchedItem, outcome: str) -> None:
        entry = self._sightings.get((dedupe.normalize_url(item.url), item.source_name))
        if entry is not None:
            entry["outcome"] = outcome

    def _record_sightings(self, run_id: int) -> None:
        """Log every fetched item. Never fails the run: it is bookkeeping."""
        if not self._sightings:
            return
        try:
            rows = list(self._sightings.values())
            by_url, by_fingerprint, by_title = db.article_ids_by(
                self._conn,
                urls={r["match"][1] for r in rows if r["match"][0] == "url"},
                fingerprints={r["match"][1] for r in rows if r["match"][0] == "fingerprint"},
                titles={r["match"][1] for r in rows if r["match"][0] == "title"},
            )
            lookup = {"url": by_url, "fingerprint": by_fingerprint, "title": by_title}
            for row in rows:
                kind, key = row.pop("match")
                row["article_id"] = lookup[kind].get(key)
            db.record_sightings(self._conn, run_id, rows)
            log.info("Recorded %d sighting(s)", len(rows))
        except Exception:
            log.exception("Recording sightings failed")
        finally:
            self._sightings = {}

    def _store_new_articles(
        self, items: list[FetchedItem], errors: list[str]
    ) -> list[Article]:
        """Extract text for each item, persist it, and embed it."""
        articles: list[Article] = []
        for index, item in enumerate(items, start=1):
            source = self._sources_by_name.get(item.source_name)
            headline_only = bool(source and source.headline_only)
            try:
                with self._timer.time("extract") as elapsed:
                    text = extract_text(
                        item,
                        self._fetcher,
                        self._settings.summary.max_input_chars,
                        headline_only=headline_only,
                    )
                log.info(
                    "extract[%d/%d] %.2fs %s %s",
                    index,
                    len(items),
                    elapsed.seconds,
                    "ok" if text else "no-text",
                    item.title[:60],
                )
            except Exception as exc:
                log.exception("Extraction failed for %s", item.url)
                errors.append(f"extract {item.url}: {exc}")
                self._settle_sighting(item, "extract_error")
                continue
            if not text:
                continue

            normalized = dedupe.normalize_url(item.url)
            article_id = db.insert_article(
                self._conn,
                url_normalized=normalized,
                url_original=item.url,
                title=item.title,
                title_fingerprint=dedupe.title_fingerprint(item.title),
                source_name=item.source_name,
                author=item.author,
                published_at=item.published_at,
                extracted_text=text,
                content_hash=dedupe.content_hash(text),
                stream=self._stream,
            )
            self._settle_sighting(item, "stored")
            articles.append(
                Article(
                    id=article_id,
                    source_name=item.source_name,
                    title=item.title,
                    url_normalized=normalized,
                    url_original=item.url,
                    text=text,
                    published_at=item.published_at,
                    author=item.author,
                    headline_only=headline_only,
                )
            )
        return articles

    def _embed(self, article: Article) -> np.ndarray | None:
        """Embed and store one article; ``None`` if the embedding call fails."""
        payload = embedding_payload(
            self._settings.ollama.embedding_document_prefix, article.title, article.text
        )
        try:
            with self._timer.time("embed"):
                vector = self._ollama.embed(self._settings.ollama.embedding_model, payload)
        except Exception as exc:  # noqa: BLE001 - the learned signal is optional
            log.warning("Embedding failed for %r: %s", article.title, exc)
            return None

        array = np.asarray(vector, dtype=np.float32)
        db.store_embedding(
            self._conn,
            article.id,
            self._settings.ollama.embedding_model,
            vector_to_blob(array),
            array.size,
            prefix=self._settings.ollama.embedding_document_prefix,
        )
        return array

    def _score(self, articles: list[Article], errors: list[str]) -> list:
        from .models import ScoredArticle

        selection = self._settings.selection
        tags_by_source: dict[str, list[str]] = {
            name: source.tags for name, source in self._sources_by_name.items()
        }
        examples = self._preferences.few_shot_examples(selection.few_shot_examples)
        learning_active = self._preferences.is_active()
        log.info(
            "Learned signal %s (%d ratings, threshold %d)",
            "active" if learning_active else "inactive",
            self._preferences.n_ratings,
            selection.min_ratings_for_learning,
        )

        scored: list[ScoredArticle] = []
        for index, article in enumerate(articles, start=1):
            vector = self._embed(article)
            learned = self._preferences.score(vector)
            try:
                with self._timer.time("score") as elapsed:
                    score = score_article(
                        self._ollama,
                        self._settings.ollama.scoring_model,
                        self._config.criteria,
                        article,
                        learned,
                        selection,
                        tags=tags_by_source.get(article.source_name),
                        examples=examples,
                    )
                log.info(
                    "score[%d/%d] %.2fs %.2f %s",
                    index,
                    len(articles),
                    elapsed.seconds,
                    score.final_score,
                    article.title[:60],
                )
            except Exception as exc:
                log.exception("Scoring failed for %r", article.title)
                errors.append(f"score {article.title[:60]}: {exc}")
                continue

            log.debug(
                "Scored %r: llm=%.2f learned=%s final=%.2f — %s",
                article.title,
                score.llm_score,
                f"{score.learned_score:.2f}" if score.learned_score is not None else "n/a",
                score.final_score,
                score.llm_reason,
            )
            scored.append(ScoredArticle(article=article, score=score))
        return scored

    def _select(self, run_id: int, scored: list) -> list:
        """Keep everything above the threshold, best first, capped."""
        selection = self._settings.selection
        ranked = sorted(scored, key=lambda s: s.score.final_score, reverse=True)
        kept_count = 0

        for entry in ranked:
            if entry.score.final_score < selection.min_score:
                entry.drop_reason = f"below threshold {selection.min_score:.2f}"
            elif kept_count >= selection.max_articles:
                entry.drop_reason = f"over the cap of {selection.max_articles}"
            else:
                entry.kept = True
                kept_count += 1

            db.insert_score(
                self._conn,
                run_id,
                entry.article.id,
                llm_score=entry.score.llm_score,
                llm_reason=entry.score.llm_reason,
                learned_score=entry.score.learned_score,
                final_score=entry.score.final_score,
                kept=entry.kept,
                drop_reason=entry.drop_reason,
            )
            log.debug(
                "%s %r (%.2f)%s",
                "KEPT" if entry.kept else "DROPPED",
                entry.article.title,
                entry.score.final_score,
                "" if entry.kept else f" — {entry.drop_reason}",
            )

        return [entry for entry in ranked if entry.kept]

    def _summarize(self, run_id: int, selected: list, errors: list[str]) -> list[DigestItem]:
        short_ids = db.existing_short_ids(self._conn)
        items: list[DigestItem] = []

        for position, entry in enumerate(selected, start=1):
            try:
                with self._timer.time("summarize") as elapsed:
                    summary = summarize_article(
                        self._ollama,
                        self._settings.ollama.summary_model,
                        entry.article,
                        self._settings.summary,
                    )
                log.info(
                    "summarize[%d/%d] %.2fs %d chars in %s",
                    position,
                    len(selected),
                    elapsed.seconds,
                    len(entry.article.text),
                    entry.article.title[:50],
                )
            except Exception as exc:
                log.exception("Summarization failed for %r", entry.article.title)
                errors.append(f"summarize {entry.article.title[:60]}: {exc}")
                continue

            short_id = generate_short_id(short_ids)
            short_ids.add(short_id)
            db.insert_summary(
                self._conn,
                run_id,
                entry.article.id,
                summary,
                self._settings.ollama.summary_model,
            )
            db.insert_digest_item(self._conn, short_id, run_id, entry.article.id, position)
            items.append(
                DigestItem(
                    short_id=short_id,
                    position=position,
                    article=entry.article,
                    summary=summary,
                    score=entry.score,
                )
            )
        return items

    # ------------------------------------------------------------------ #
    # orchestration
    # ------------------------------------------------------------------ #

    def collect(self, run_id: int, counts: RunCounts, errors: list[str]) -> list[Article]:
        """Fetch, dedupe, extract and store: everything before scoring."""
        with self._timer.time("phase:fetch") as phase:
            fetched = self._fetch(run_id, errors)
        counts.fetched = len(fetched)
        log.info("PHASE fetch: %d items from %d sources in %.1fs",
                 counts.fetched, len([s for s in self._sources if s.enabled]), phase.seconds)

        with self._timer.time("phase:dedupe") as phase:
            fresh = self._dedupe(fetched)
        log.info("PHASE dedupe: %d items remain after lookback in %.1fs",
                 len(fresh), phase.seconds)

        with self._timer.time("phase:extract") as phase:
            articles = self._store_new_articles(fresh, errors)
        counts.new = len(articles)
        self._record_sightings(run_id)
        log.info("PHASE extract: %d new articles with usable text in %.1fs",
                 counts.new, phase.seconds)
        return articles

    @property
    def timer(self) -> RunTimer:
        return self._timer

    def run(self, *, when: date | None = None) -> RunOutcome:
        """Execute one full run and deliver the digest."""
        when = when or date.today()  # noqa: DTZ011 - the digest is dated in local time
        counts = RunCounts()
        errors: list[str] = []

        db.upsert_sources(self._conn, self._config.sources)
        run_id = db.start_run(self._conn)
        log.info("=== Digest run %d started (%s) ===", run_id, when.isoformat())

        try:
            articles = self.collect(run_id, counts, errors)

            with self._timer.time("phase:score") as phase:
                scored = self._score(articles, errors)
            log.info("PHASE score: %d articles scored in %.1fs", len(scored), phase.seconds)

            selected = self._select(run_id, scored)
            counts.selected = len(selected)
            log.info("Selected %d of %d scored articles", counts.selected, len(scored))

            with self._timer.time("phase:summarize") as phase:
                items = self._summarize(run_id, selected, errors)
            counts.summarized = len(items)
            log.info("PHASE summarize: %d summaries in %.1fs", counts.summarized, phase.seconds)

            messages = render.build_messages(
                items, when, self._settings.notifications.max_chars_per_message
            )
            with self._timer.time("phase:deliver") as phase:
                self._deliver(messages, errors)
            log.info("PHASE deliver: %d message(s) in %.1fs", len(messages), phase.seconds)

            self._log_timings()

        except Exception as exc:
            log.exception("Run %d failed", run_id)
            errors.append(f"{type(exc).__name__}: {exc}")
            self._log_timings()
            db.finish_run(
                self._conn,
                run_id,
                status="failed",
                counts=counts,
                error_summary="; ".join(errors)[:2000],
                timings=self._timer.as_json(),
            )
            return RunOutcome(run_id=run_id, status="failed", counts=counts, errors=errors)

        status = "partial" if errors else "success"
        db.finish_run(
            self._conn,
            run_id,
            status=status,
            counts=counts,
            error_summary="; ".join(errors)[:2000] or None,
            timings=self._timer.as_json(),
        )
        log.info(
            "=== Digest run %d %s: fetched=%d new=%d selected=%d summarized=%d ===",
            run_id,
            status,
            counts.fetched,
            counts.new,
            counts.selected,
            counts.summarized,
        )
        return RunOutcome(
            run_id=run_id,
            status=status,
            counts=counts,
            items=items,
            errors=errors,
            messages=messages,
            article_ids=[article.id for article in articles],
        )

    def _log_timings(self) -> None:
        """Log the per-stage table. `drift` above ~1.5x means the stage slowed
        as the run progressed, which points at the machine, not the workload."""
        for line in self._timer.summary_lines():
            log.info("TIMING %s", line)

    def _deliver(self, messages: list[str], errors: list[str]) -> None:
        try:
            self._notifier.send(messages)
            log.info("Delivered %d message(s) via %s", len(messages), self._notifier.name)
        except NotifyError as exc:
            log.error("Delivery failed: %s", exc)
            errors.append(f"delivery: {exc}")


def send_failure_alert(
    notifier: Notifier, config: Config, status: str, errors: list[str]
) -> None:
    """Alert on a partial or failed run, if alerting is configured."""
    if not config.settings.notifications.alert_on_failure:
        return
    text = render.format_alert(status, errors, str(config.settings.logging.file))
    notifier.send_alert(text)
