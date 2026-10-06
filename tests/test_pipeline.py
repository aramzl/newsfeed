"""End-to-end runs with Ollama and the network stubbed out."""

from __future__ import annotations

from datetime import UTC, datetime
from email.utils import format_datetime

import httpx

from digest import db
from digest.config import load_config
from digest.http import HttpFetcher
from digest.notify.base import NotifyError
from digest.ollama import OllamaClient
from digest.pipeline import DigestPipeline

from .conftest import FEED_XML, ollama_transport, web_transport


class CaptureNotifier:
    name = "capture"

    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[list[str]] = []
        self.alerts: list[str] = []
        self._fail = fail

    def send(self, messages):
        if self._fail:
            raise NotifyError("Shortcut 'X' failed (exit 1)")
        self.sent.append(list(messages))

    def send_alert(self, text):
        self.alerts.append(text)


def feed_xml(*, hours_ago: float = 1.0) -> str:
    published = datetime.now(UTC).timestamp() - hours_ago * 3600
    pubdate = format_datetime(datetime.fromtimestamp(published, tz=UTC))
    # Long enough that the feed body is used directly, with no page fetch.
    body = "A detailed paragraph about the subject matter. " * 40
    return FEED_XML.format(pubdate=pubdate, body=body)


def build(config_dir, *, ollama=None, web=None, notifier=None):
    config = load_config(config_dir)
    conn = db.connect(config.settings.database_path)
    db.migrate(conn)

    ollama_client = OllamaClient(
        config.settings.ollama,
        client=httpx.Client(
            transport=ollama or ollama_transport(), base_url=config.settings.ollama.host
        ),
    )
    fetcher = HttpFetcher(
        config.settings.fetch,
        client=httpx.Client(transport=web or web_transport(feed_xml()), follow_redirects=True),
    )
    notifier = notifier or CaptureNotifier()
    pipeline = DigestPipeline(config, conn, ollama_client, fetcher, notifier)
    return pipeline, conn, notifier, config


class TestHappyPath:
    def test_run_succeeds_and_delivers(self, config_dir):
        pipeline, _conn, notifier, _ = build(config_dir)
        outcome = pipeline.run()

        assert outcome.status == "success"
        assert outcome.errors == []
        assert outcome.counts.fetched == 2
        assert outcome.counts.new == 2
        assert outcome.counts.selected == 2
        assert outcome.counts.summarized == 2
        assert len(notifier.sent) == 1

    def test_articles_and_digest_items_are_persisted(self, config_dir):
        pipeline, conn, _, _ = build(config_dir)
        outcome = pipeline.run()

        assert conn.execute("SELECT COUNT(*) AS n FROM articles").fetchone()["n"] == 2
        assert conn.execute("SELECT COUNT(*) AS n FROM summaries").fetchone()["n"] == 2
        items = db.digest_items_for_run(conn, outcome.run_id)
        assert [row["position"] for row in items] == [1, 2]
        assert all(row["summary"] for row in items)

    def test_urls_are_stored_normalized(self, config_dir):
        pipeline, conn, _, _ = build(config_dir)
        pipeline.run()
        urls = {row["url_normalized"] for row in conn.execute("SELECT url_normalized FROM articles")}
        assert "https://example.com/vacuum" in urls

    def test_run_record_is_marked_success(self, config_dir):
        pipeline, conn, _, _ = build(config_dir)
        outcome = pipeline.run()
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (outcome.run_id,)).fetchone()
        assert row["status"] == "success"
        assert row["ended_at"] is not None
        assert row["error_summary"] is None

    def test_embeddings_are_stored_for_future_learning(self, config_dir):
        pipeline, conn, _, _ = build(config_dir)
        pipeline.run()
        assert conn.execute("SELECT COUNT(*) AS n FROM embeddings").fetchone()["n"] == 2

    def test_short_ids_are_unique_and_typeable(self, config_dir):
        pipeline, conn, _, _ = build(config_dir)
        outcome = pipeline.run()
        ids = [row["short_id"] for row in db.digest_items_for_run(conn, outcome.run_id)]
        assert len(set(ids)) == len(ids)
        assert all(len(short_id) == 4 and short_id.isalnum() for short_id in ids)

    def test_delivered_message_contains_the_links(self, config_dir):
        pipeline, _, notifier, _ = build(config_dir)
        pipeline.run()
        text = " ".join(notifier.sent[0])
        assert "https://example.com/vacuum" in text
        assert "https://example.com/dogs" in text


class TestSelection:
    def test_nothing_is_kept_below_the_threshold(self, config_dir):
        pipeline, _conn, notifier, _ = build(
            config_dir, ollama=ollama_transport(score=0.1, reason="off topic")
        )
        outcome = pipeline.run()

        assert outcome.status == "success"
        assert outcome.counts.selected == 0
        assert "Nothing cleared" in notifier.sent[0][0]

    def test_drop_reason_is_recorded(self, config_dir):
        pipeline, conn, _, _ = build(
            config_dir, ollama=ollama_transport(score=0.1, reason="off topic")
        )
        outcome = pipeline.run()
        rows = list(conn.execute("SELECT kept, drop_reason FROM scores WHERE run_id = ?",
                                 (outcome.run_id,)))
        assert all(row["kept"] == 0 for row in rows)
        assert all("below threshold" in row["drop_reason"] for row in rows)

    def test_cap_limits_the_digest(self, tmp_path, config_dir):
        import yaml

        settings_path = config_dir / "settings.yaml"
        settings = yaml.safe_load(settings_path.read_text())
        settings["selection"]["max_articles"] = 1
        settings_path.write_text(yaml.safe_dump(settings))

        pipeline, conn, _, _ = build(config_dir)
        outcome = pipeline.run()

        assert outcome.counts.selected == 1
        dropped = conn.execute(
            "SELECT drop_reason FROM scores WHERE run_id = ? AND kept = 0", (outcome.run_id,)
        ).fetchone()
        assert "over the cap" in dropped["drop_reason"]

    def test_llm_reason_is_stored(self, config_dir):
        pipeline, conn, _, _ = build(
            config_dir, ollama=ollama_transport(score=0.95, reason="squarely on topic")
        )
        outcome = pipeline.run()
        row = conn.execute("SELECT llm_reason FROM scores WHERE run_id = ?",
                           (outcome.run_id,)).fetchone()
        assert row["llm_reason"] == "squarely on topic"

    def test_learned_score_is_null_before_enough_ratings(self, config_dir):
        pipeline, conn, _, _ = build(config_dir)
        outcome = pipeline.run()
        rows = list(conn.execute("SELECT learned_score FROM scores WHERE run_id = ?",
                                 (outcome.run_id,)))
        assert all(row["learned_score"] is None for row in rows)

    def test_learned_score_is_applied_once_ratings_exist(self, config_dir):
        pipeline, conn, _, _ = build(config_dir)
        first = pipeline.run()

        # min_ratings_for_learning is 2 in the test config.
        for row in db.digest_items_for_run(conn, first.run_id):
            db.insert_feedback(conn, row["id"], "good")

        pipeline2, conn2, _, _ = build(config_dir, web=web_transport(feed_xml2()))
        second = pipeline2.run()
        rows = list(conn2.execute("SELECT learned_score FROM scores WHERE run_id = ?",
                                  (second.run_id,)))
        assert rows and all(row["learned_score"] is not None for row in rows)


def feed_xml2() -> str:
    """A second feed with different articles, so a later run has something new."""
    xml = feed_xml()
    return (
        xml.replace("Inside the Postgres vacuum", "Inside the MySQL optimizer")
        .replace("https://example.com/vacuum?utm_source=rss", "https://example.com/optimizer")
        .replace("Series B funding for a dog app", "Index design for time series")
        .replace("https://example.com/dogs", "https://example.com/timeseries")
    )


class TestDedupe:
    def test_second_run_finds_nothing_new(self, config_dir):
        pipeline, _, _, _ = build(config_dir)
        pipeline.run()

        pipeline2, conn2, _notifier2, _ = build(config_dir)
        outcome = pipeline2.run()

        assert outcome.counts.fetched == 2
        assert outcome.counts.new == 0
        assert outcome.counts.selected == 0
        assert conn2.execute("SELECT COUNT(*) AS n FROM articles").fetchone()["n"] == 2

    def test_items_outside_the_lookback_window_are_dropped(self, config_dir):
        # lookback_hours is 48 in the test config.
        pipeline, _, _, _ = build(config_dir, web=web_transport(feed_xml(hours_ago=100)))
        outcome = pipeline.run()
        assert outcome.counts.fetched == 2
        assert outcome.counts.new == 0


class TestFailures:
    def test_source_failure_makes_the_run_partial(self, config_dir):
        def broken(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("name resolution failed", request=request)

        pipeline, conn, _, _ = build(config_dir, web=httpx.MockTransport(broken))
        outcome = pipeline.run()

        assert outcome.status == "partial"
        assert outcome.errors
        failures = db.failed_sources_for_run(conn, outcome.run_id)
        assert failures and failures[0]["source_name"] == "Test Feed"

    def test_source_failure_still_delivers_whatever_worked(self, config_dir):
        def broken(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("name resolution failed", request=request)

        pipeline, _conn, notifier, _ = build(config_dir, web=httpx.MockTransport(broken))
        pipeline.run()
        assert len(notifier.sent) == 1

    def test_delivery_failure_makes_the_run_partial(self, config_dir):
        pipeline, conn, _notifier, _ = build(config_dir, notifier=CaptureNotifier(fail=True))
        outcome = pipeline.run()

        assert outcome.status == "partial"
        assert any("delivery" in error for error in outcome.errors)
        row = conn.execute("SELECT error_summary FROM runs WHERE id = ?",
                           (outcome.run_id,)).fetchone()
        assert "delivery" in row["error_summary"]

    def test_scoring_failure_skips_the_article_not_the_run(self, config_dir):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": []})
            if request.url.path == "/api/embed":
                return httpx.Response(200, json={"embeddings": [[0.1, 0.2]]})
            if request.url.path == "/api/generate":
                import json as _json

                payload = _json.loads(request.content)
                if payload.get("format") == "json":
                    return httpx.Response(200, json={"response": "not json at all"})
                return httpx.Response(200, json={"response": "A summary."})
            return httpx.Response(404)

        pipeline, _conn, _, _ = build(config_dir, ollama=httpx.MockTransport(handler))
        outcome = pipeline.run()

        assert outcome.status == "partial"
        assert outcome.counts.new == 2
        assert outcome.counts.selected == 0
        assert len(outcome.errors) == 2

    def test_embedding_failure_does_not_stop_the_run(self, config_dir):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": []})
            if request.url.path in ("/api/embed", "/api/embeddings"):
                return httpx.Response(500, json={"error": "no such model"})
            if request.url.path == "/api/generate":
                import json as _json

                payload = _json.loads(request.content)
                if payload.get("format") == "json":
                    return httpx.Response(
                        200, json={"response": _json.dumps({"score": 0.9, "reason": "ok"})}
                    )
                return httpx.Response(200, json={"response": "A summary."})
            return httpx.Response(404)

        pipeline, conn, _notifier, _ = build(config_dir, ollama=httpx.MockTransport(handler))
        outcome = pipeline.run()

        assert outcome.status == "success"
        assert outcome.counts.summarized == 2
        assert conn.execute("SELECT COUNT(*) AS n FROM embeddings").fetchone()["n"] == 0
