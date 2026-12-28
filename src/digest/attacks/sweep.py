"""The cyber attack sweep: a separate search, then incident extraction.

1. **Search.** Every enabled source in ``config/attacks.yaml`` is fetched,
   deduplicated against everything already stored (either stream) and stored
   with ``stream = 'attacks'``. Nothing from this search is scored or sent.
2. **Enrich.** The new articles are embedded and, with ``attacks.classify``,
   classified into the taxonomy, so they count in the dashboard's existing
   statistics too.
3. **Extract.** The new articles, plus a slice of the backlog (older attack
   articles and incident-shaped digest articles not yet read), are read for
   incidents: victim, country, dates, attack type, actor, impact and AI
   involvement. Reports of the same victim merge into one incident.

Each step is independent; a failure is logged and recorded on the run.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from .. import db
from ..config import Config
from ..http import HttpFetcher
from ..models import RunCounts
from ..notify.disabled import DisabledNotifier
from ..ollama import OllamaClient
from ..timing import RunTimer
from . import schema
from .store import articles_to_extract, pending_count, record_failure, store_reports

log = logging.getLogger(__name__)

MAX_CONSECUTIVE_FAILURES = 3


@dataclass
class SweepOutcome:
    run_id: int | None = None
    status: str = "success"
    fetched: int = 0
    new: int = 0
    classified: int = 0
    read: int = 0
    with_incidents: int = 0
    reports: int = 0
    incidents_touched: int = 0
    ai_reports: int = 0
    failed: int = 0
    remaining: int = 0
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return json.dumps({k: v for k, v in self.__dict__.items() if k not in ("run_id",)}
                          | {"errors": self.errors[:20]})


class AttackSweep:
    def __init__(self, config: Config, conn: sqlite3.Connection, ollama: OllamaClient,
                 fetcher: HttpFetcher | None) -> None:
        self._config = config
        self._conn = conn
        self._ollama = ollama
        self._fetcher = fetcher
        self._settings = config.settings
        self._timer = RunTimer()
        self._headline_only = {s.name for s in [*config.sources, *config.attack_sources]
                               if s.headline_only}

    # ------------------------------------------------------------------ #

    def search(self, run_id: int, outcome: SweepOutcome) -> list[int]:
        """Fetch and store the attack search's articles; returns the new ids."""
        from ..pipeline import DigestPipeline

        if self._fetcher is None or not self._config.enabled_attack_sources:
            return []
        db.upsert_sources(self._conn, self._config.attack_sources)
        collector = DigestPipeline(
            self._config, self._conn, self._ollama, self._fetcher, DisabledNotifier(),
            sources=self._config.attack_sources,
            lookback_hours=self._settings.attacks.lookback_hours,
            stream="attacks",
        )
        counts = RunCounts()
        errors: list[str] = []
        articles = collector.collect(run_id, counts, errors)
        outcome.fetched, outcome.new = counts.fetched, counts.new
        outcome.errors.extend(errors)
        return [a.id for a in articles]

    def enrich(self, new_ids: list[int], outcome: SweepOutcome) -> None:
        """Embed and classify this sweep's articles; cluster them into stories."""
        from ..analytics.enrich import Enricher

        if not new_ids or not self._settings.analytics.enabled:
            return
        result = Enricher(self._config, self._conn, self._ollama, None).run(
            article_ids=new_ids,
            backlog=0,
            classify=self._settings.attacks.classify,
        )
        outcome.classified = result.classified
        outcome.errors.extend(f"enrich {e}" for e in result.errors)

    def extract(self, outcome: SweepOutcome, *, article_ids: list[int] | None = None,
                backlog: int | None = None, reextract: bool = False) -> None:
        settings = self._settings.attacks
        rows = articles_to_extract(
            self._conn,
            article_ids=article_ids,
            backlog=backlog,
            include_digest=settings.include_digest_articles,
            reextract=reextract,
        )
        model = self._settings.extract_model
        head = schema.build_prompt_head()
        json_schema = schema.build_schema()
        failures = 0
        log.info("Reading %d article(s) for incidents with %s", len(rows), model)
        for index, row in enumerate(rows, start=1):
            headline_only = row["source_name"] in self._headline_only
            text = row["extracted_text"] or ""
            published = (row["event_at"] or "")[:10] or None
            try:
                with self._timer.time("extract_incidents") as elapsed:
                    payload = self._ollama.generate_structured(
                        model,
                        schema.build_prompt(head, source=row["source_name"], title=row["title"],
                                            published=published, text=text,
                                            headline_only=headline_only,
                                            max_chars=settings.extract_text_chars),
                        json_schema,
                        num_predict=schema.NUM_PREDICT,
                    )
                latest = _latest_date(row["event_at"])
                reports = schema.validate(payload, article_text=f"{row['title']}\n{text}",
                                          latest=latest, publisher=row["source_name"])
                touched = store_reports(self._conn, row["id"], reports, self._config.taxonomy,
                                        model=model,
                                        merge_window_days=settings.merge_window_days)
            except Exception as exc:  # noqa: BLE001 - one bad article must not stop the rest
                failures += 1
                outcome.failed += 1
                log.warning("incidents[%d/%d] failed for %r: %s", index, len(rows),
                            row["title"][:60], exc)
                try:
                    record_failure(self._conn, row["id"], model, str(exc))
                except sqlite3.Error:
                    log.exception("Could not record the failure")
                if failures >= MAX_CONSECUTIVE_FAILURES:
                    outcome.errors.append(
                        f"extract: stopped after {failures} consecutive failures: {exc}")
                    log.warning("Incident extraction stopped; the next sweep resumes it")
                    break
                continue
            failures = 0
            outcome.read += 1
            outcome.reports += len(reports)
            outcome.incidents_touched += len(touched)
            outcome.ai_reports += sum(r.ai_involvement != "none" for r in reports)
            if reports:
                outcome.with_incidents += 1
            log.info(
                "incidents[%d/%d] %.2fs %d found%s %s",
                index, len(rows), elapsed.seconds, len(reports),
                " (AI)" if any(r.ai_involvement != "none" for r in reports) else "",
                row["title"][:60],
            )
        outcome.remaining = pending_count(self._conn,
                                          include_digest=settings.include_digest_articles)

    # ------------------------------------------------------------------ #

    def run(self, *, fetch: bool = True, limit: int | None = None,
            reextract: bool = False) -> SweepOutcome:
        """Search, enrich and extract, recorded as one run of kind ``attacks``.

        ``limit`` caps how many articles are read for incidents (new ones
        first); ``None`` uses ``attacks.max_per_run``, and a negative number
        means the whole backlog.
        """
        outcome = SweepOutcome()
        run_id = db.start_run(self._conn, kind="attacks")
        outcome.run_id = run_id
        log.info("=== Attack sweep %d started ===", run_id)
        budget = self._settings.attacks.max_per_run if limit is None else limit
        new_ids: list[int] = []

        steps = []
        if fetch:
            steps.append(("search", lambda: new_ids.extend(self.search(run_id, outcome))))
            steps.append(("enrich", lambda: self.enrich(new_ids, outcome)))
        steps.append(("extract", lambda: self.extract(
            outcome,
            article_ids=new_ids[:budget] if budget >= 0 else new_ids,
            backlog=None if budget < 0 else max(budget - len(new_ids), 0),
            reextract=reextract,
        )))
        for name, step in steps:
            try:
                with self._timer.time(f"phase:{name}"):
                    step()
            except Exception as exc:
                log.exception("Attack sweep step %s failed", name)
                outcome.errors.append(f"{name}: {type(exc).__name__}: {exc}")

        outcome.status = "partial" if outcome.errors else "success"
        counts = RunCounts(fetched=outcome.fetched, new=outcome.new,
                           selected=outcome.reports, summarized=0)
        db.finish_run(self._conn, run_id, status=outcome.status, counts=counts,
                      error_summary="; ".join(outcome.errors)[:2000] or None,
                      timings=self._timer.as_json())
        with db.transaction(self._conn):
            self._conn.execute(
                "UPDATE runs SET enrich_status = ?, enrich_summary = ? WHERE id = ?",
                (outcome.status, outcome.summary(), run_id),
            )
        for line in self._timer.summary_lines():
            log.info("ATTACKS %s", line)
        log.info(
            "=== Attack sweep %d %s: fetched=%d new=%d read=%d incidents=%d ai=%d"
            " failed=%d remaining=%d ===",
            run_id, outcome.status, outcome.fetched, outcome.new, outcome.read,
            outcome.reports, outcome.ai_reports, outcome.failed, outcome.remaining,
        )
        return outcome


def _latest_date(event_at: str | None) -> date:
    """Dates after the article was published (plus a day of slack) are not believed."""
    try:
        moment = datetime.fromisoformat(event_at or "")
    except ValueError:
        moment = datetime.now(UTC)
    return (moment + timedelta(days=1)).date()
