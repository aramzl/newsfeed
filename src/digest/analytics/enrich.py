"""Everything that happens after the digest is delivered.

Order: refresh the CISA KEV catalog, embed anything missing or legacy-embedded,
classify new articles (plus a slice of the backlog), then cluster stories. Each
step is independent: a failure is logged, recorded on the run, and the next
step still runs on whatever data is there.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field

import numpy as np

from .. import db
from ..classify import build_prompt_head, build_schema, classify_article
from ..config import Config
from ..http import HttpFetcher
from ..ollama import OllamaClient
from ..pipeline import embedding_payload
from ..preferences import vector_to_blob
from ..timing import RunTimer
from . import kev, vectors
from .store import articles_to_classify, store_classification

log = logging.getLogger(__name__)

# Consecutive classification failures that end the step for this run: past
# this, Ollama is down or the model is broken, and retrying 100 more times
# only delays the run. The next run picks up where this one stopped.
MAX_CONSECUTIVE_FAILURES = 3


@dataclass
class EnrichOutcome:
    status: str = "success"
    kev_ok: bool | None = None
    kev_entries: int = 0
    embedded: int = 0
    classified: int = 0
    classify_failed: int = 0
    classify_remaining: int = 0
    clustered: int = 0
    errors: list[str] = field(default_factory=list)
    timings: dict = field(default_factory=dict)

    def summary(self) -> str:
        return json.dumps(
            {
                "kev_ok": self.kev_ok,
                "kev_entries": self.kev_entries,
                "embedded": self.embedded,
                "classified": self.classified,
                "classify_failed": self.classify_failed,
                "classify_remaining": self.classify_remaining,
                "clustered": self.clustered,
                "errors": self.errors[:20],
                "timings": self.timings,
            }
        )


class Enricher:
    def __init__(
        self,
        config: Config,
        conn: sqlite3.Connection,
        ollama: OllamaClient,
        fetcher: HttpFetcher | None,
    ) -> None:
        self._config = config
        self._conn = conn
        self._ollama = ollama
        self._fetcher = fetcher
        self._settings = config.settings
        self._timer = RunTimer()
        self._headline_only = {s.name for s in config.sources if s.headline_only}

    # ------------------------------------------------------------------ #

    def refresh_kev(self, run_id: int | None, outcome: EnrichOutcome) -> None:
        settings = self._settings.analytics.kev
        if not settings.enabled or self._fetcher is None:
            return
        with self._timer.time("kev"):
            result = kev.refresh(self._conn, self._fetcher, settings, run_id=run_id)
        outcome.kev_ok = result.ok
        outcome.kev_entries = result.n_entries
        if not result.ok:
            outcome.errors.append(f"kev: {result.error}")

    def embed_missing(self, outcome: EnrichOutcome, *, limit: int | None = None) -> None:
        """Embed articles with no vector, or one made without the current prefix."""
        ollama = self._settings.ollama
        prefix = ollama.embedding_document_prefix
        rows = self._conn.execute(
            "SELECT a.id, a.title, a.extracted_text FROM articles a"
            " LEFT JOIN embeddings e ON e.article_id = a.id"
            " WHERE e.article_id IS NULL OR e.model != ? OR COALESCE(e.prefix, '') != ?"
            " ORDER BY a.id DESC LIMIT ?",
            (ollama.embedding_model, prefix, -1 if limit is None else limit),
        ).fetchall()
        if not rows:
            return
        log.info("Embedding %d article(s) with prefix %r", len(rows), prefix)
        failures = 0
        for index, row in enumerate(rows, start=1):
            payload = embedding_payload(prefix, row["title"], row["extracted_text"] or "")
            try:
                with self._timer.time("embed"):
                    vector = self._ollama.embed(ollama.embedding_model, payload)
            except Exception as exc:  # noqa: BLE001
                failures += 1
                if failures >= MAX_CONSECUTIVE_FAILURES:
                    outcome.errors.append(f"embed: stopped after {failures} failures: {exc}")
                    log.warning("Embedding stopped after %d failures: %s", failures, exc)
                    return
                continue
            failures = 0
            array = np.asarray(vector, dtype=np.float32)
            db.store_embedding(self._conn, row["id"], ollama.embedding_model,
                               vector_to_blob(array), array.size, prefix=prefix)
            outcome.embedded += 1
            if index % 500 == 0:
                log.info("embed %d/%d", index, len(rows))

    def classify(
        self,
        outcome: EnrichOutcome,
        *,
        article_ids: list[int] | None,
        backlog: int | None,
        reclassify: bool = False,
    ) -> None:
        taxonomy = self._config.taxonomy
        if taxonomy is None:
            log.info("No config/taxonomy.yaml; classification skipped")
            return
        rows = articles_to_classify(
            self._conn,
            taxonomy_version=taxonomy.version,
            article_ids=article_ids,
            backlog=backlog,
            reclassify=reclassify,
        )
        model = self._settings.classify_model
        head = build_prompt_head(taxonomy)
        schema = build_schema(taxonomy)
        max_chars = self._settings.analytics.classify_text_chars
        failures = 0

        log.info("Classifying %d article(s) with %s", len(rows), model)
        for index, row in enumerate(rows, start=1):
            headline_only = row["source_name"] in self._headline_only
            try:
                with self._timer.time("classify") as elapsed:
                    result = classify_article(
                        self._ollama,
                        model,
                        taxonomy,
                        prompt_head=head,
                        schema=schema,
                        source=row["source_name"],
                        title=row["title"],
                        text=row["extracted_text"] or "",
                        headline_only=headline_only,
                        max_chars=max_chars,
                    )
                store_classification(self._conn, row["id"], result, taxonomy,
                                     model=model, headline_only=headline_only)
            except Exception as exc:  # noqa: BLE001 - one bad article must not stop the rest
                failures += 1
                outcome.classify_failed += 1
                log.warning("classify[%d/%d] failed for %r: %s", index, len(rows),
                            row["title"][:60], exc)
                if failures >= MAX_CONSECUTIVE_FAILURES:
                    outcome.errors.append(
                        f"classify: stopped after {failures} consecutive failures: {exc}"
                    )
                    log.warning("Classification stopped; the next run resumes it")
                    break
                continue
            failures = 0
            outcome.classified += 1
            log.info(
                "classify[%d/%d] %.2fs %s/%s/%s %s",
                index,
                len(rows),
                elapsed.seconds,
                result.single["domain"],
                result.single["article_type"],
                result.single["severity"],
                row["title"][:60],
            )

        outcome.classify_remaining = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM articles a LEFT JOIN classifications c"
                " ON c.article_id = a.id WHERE c.article_id IS NULL"
            ).fetchone()[0]
        )

    def cluster(self, outcome: EnrichOutcome, *, rebuild: bool = False) -> None:
        analytics = self._settings.analytics
        with self._timer.time("cluster"):
            outcome.clustered = vectors.assign_clusters(
                self._conn,
                self._settings.ollama.embedding_model,
                threshold=analytics.cluster_threshold,
                window_days=analytics.cluster_window_days,
                rebuild=rebuild,
            )

    # ------------------------------------------------------------------ #

    def run(
        self,
        *,
        run_id: int | None = None,
        article_ids: list[int] | None = None,
        backlog: int | None = None,
        reclassify: bool = False,
        recluster: bool = False,
        classify: bool = True,
    ) -> EnrichOutcome:
        """Run every step. ``backlog=None`` classifies every unclassified article."""
        outcome = EnrichOutcome()
        steps = [
            ("kev", lambda: self.refresh_kev(run_id, outcome)),
            ("embed", lambda: self.embed_missing(outcome)),
        ]
        if classify:
            steps.append((
                "classify",
                lambda: self.classify(outcome, article_ids=article_ids, backlog=backlog,
                                      reclassify=reclassify),
            ))
        steps.append(("cluster", lambda: self.cluster(outcome, rebuild=recluster)))

        for name, step in steps:
            try:
                step()
            except Exception as exc:
                log.exception("Enrichment step %s failed", name)
                outcome.errors.append(f"{name}: {type(exc).__name__}: {exc}")

        outcome.status = "partial" if outcome.errors else "success"
        outcome.timings = json.loads(self._timer.as_json())
        for line in self._timer.summary_lines():
            log.info("ENRICH %s", line)
        log.info(
            "Enrichment %s: kev=%s embedded=%d classified=%d failed=%d remaining=%d "
            "clustered=%d",
            outcome.status,
            outcome.kev_ok,
            outcome.embedded,
            outcome.classified,
            outcome.classify_failed,
            outcome.classify_remaining,
            outcome.clustered,
        )
        if run_id is not None:
            with db.transaction(self._conn):
                self._conn.execute(
                    "UPDATE runs SET enrich_status = ?, enrich_summary = ? WHERE id = ?",
                    (outcome.status, outcome.summary(), run_id),
                )
        return outcome
