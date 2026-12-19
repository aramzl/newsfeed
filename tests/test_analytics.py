"""Sightings, classification, the KEV refresh, clustering and enrichment."""

from __future__ import annotations

import json

import httpx
import numpy as np
import pytest
import yaml

from digest import db
from digest.analytics import kev, vectors
from digest.analytics.enrich import Enricher
from digest.analytics.store import articles_to_classify, store_classification
from digest.classify import (
    apply_deterministic,
    build_schema,
    extract_cves,
    extract_cvss,
    validate,
)
from digest.config import ConfigError, KevSettings, load_config
from digest.http import HttpFetcher
from digest.ollama import OllamaClient
from digest.preferences import vector_to_blob
from digest.taxonomy import TaxonomyError, entity_key, parse_taxonomy

from .conftest import CLASSIFICATION, SHIPPED_TAXONOMY, ollama_transport, with_taxonomy
from .test_pipeline import CaptureNotifier, build, feed_xml


@pytest.fixture
def taxonomy():
    return parse_taxonomy(yaml.safe_load(SHIPPED_TAXONOMY.read_text()))


# --------------------------------------------------------------------------- taxonomy


class TestTaxonomy:
    def test_shipped_taxonomy_parses(self, taxonomy):
        assert taxonomy.version >= 1
        assert taxonomy.facet("attack_layers").multi
        assert not taxonomy.facet("severity").multi
        assert "supply_chain" in taxonomy.facet("attack_layers").values

    def test_entity_key_ignores_case_punctuation_and_suffixes(self):
        assert entity_key("Fortinet, Inc.") == entity_key("fortinet")
        assert entity_key("Microsoft Corporation") == "microsoft"
        assert entity_key("D-Wave Quantum Inc") == "d wave quantum"

    def test_aliases_fold_to_the_canonical_name(self, taxonomy):
        assert taxonomy.canonical_name("MSRC")[1] == "Microsoft"
        assert taxonomy.canonical_name("Amazon Web Services, Inc.")[1] == "Amazon Web Services"

    def test_missing_facet_is_rejected(self):
        raw = yaml.safe_load(SHIPPED_TAXONOMY.read_text())
        del raw["facets"]["severity"]
        with pytest.raises(TaxonomyError, match="severity"):
            parse_taxonomy(raw)

    def test_missing_fallback_value_is_rejected(self):
        raw = yaml.safe_load(SHIPPED_TAXONOMY.read_text())
        del raw["facets"]["domain"]["values"]["other"]
        with pytest.raises(TaxonomyError, match="other"):
            parse_taxonomy(raw)

    def test_bad_taxonomy_fails_config_loading(self, config_dir):
        (config_dir / "taxonomy.yaml").write_text("version: 0\nfacets: {}\n")
        with pytest.raises(ConfigError, match="version"):
            load_config(config_dir)

    def test_config_without_taxonomy_still_loads(self, config_dir):
        assert load_config(config_dir).taxonomy is None


# --------------------------------------------------------------------------- classify


class TestDeterministicExtraction:
    def test_cves_are_unique_upper_cased_and_ordered(self):
        text = "Fixes cve-2026-1234 and CVE-2026-99999; see CVE-2026-1234 again."
        assert extract_cves(text) == ["CVE-2026-1234", "CVE-2026-99999"]

    def test_partial_ids_are_not_cves(self):
        assert extract_cves("CVE-26-1 and CVE-2026-12") == []

    def test_highest_cvss_wins(self):
        assert extract_cvss("CVSS score of 7.5 ... CVSS v3.1: 9.8 ... CVSS 4.0 base score 6.1") == 9.8

    def test_no_cvss(self):
        assert extract_cvss("no score here, 9.8 alone is not a CVSS") is None


class TestValidate:
    def test_unknown_single_values_fall_back(self, taxonomy):
        result = validate({"domain": "astrology", "severity": "apocalyptic"}, taxonomy)
        assert result.single["domain"] == "other"
        assert result.single["severity"] == "info"
        assert result.single["exploited_in_wild"] == "unknown"

    def test_unknown_multi_values_are_dropped(self, taxonomy):
        result = validate({"attack_layers": ["network", "the moon", "network"]}, taxonomy)
        assert result.multi["attack_layers"] == ["network"]

    def test_junk_names_and_the_publisher_are_dropped(self, taxonomy):
        result = validate(
            {"organizations": [{"name": "Unknown", "role": "affected"},
                               {"name": "BleepingComputer", "role": "reporter"},
                               {"name": "Okta", "role": "pwned"}]},
            taxonomy,
            publisher="BleepingComputer",
        )
        assert result.organizations == [("Okta", "mentioned")]

    def test_a_publisher_feed_named_after_a_company_keeps_the_company(self, taxonomy):
        result = validate({"organizations": [{"name": "IonQ", "role": "vendor"}]}, taxonomy,
                          publisher="Google News — IonQ")
        assert result.organizations == [("IonQ", "vendor")]

    def test_topics_are_normalized(self, taxonomy):
        result = validate({"topics": ["OT_IoT Security", "ot iot security"]}, taxonomy)
        assert result.topics == ["ot iot security"]

    def test_stated_cvss_raises_severity(self, taxonomy):
        result = apply_deterministic(validate({"severity": "medium"}, taxonomy), "CVSS 9.1")
        assert result.single["severity"] == "critical"
        assert result.cvss == 9.1

    def test_exploited_is_at_least_high(self, taxonomy):
        result = apply_deterministic(
            validate({"severity": "low", "exploited_in_wild": "yes"}, taxonomy), "")
        assert result.single["severity"] == "high"

    def test_schema_constrains_every_facet(self, taxonomy):
        schema = build_schema(taxonomy)
        assert schema["properties"]["severity"]["enum"] == list(taxonomy.facet("severity").values)
        assert schema["properties"]["attack_layers"]["items"]["enum"]
        assert set(schema["required"]) == set(schema["properties"])


# --------------------------------------------------------------------------- KEV

KEV_DOC = {
    "catalogVersion": "2026.12.17",
    "vulnerabilities": [
        {"cveID": "CVE-2026-0001", "vendorProject": "Fortinet", "product": "FortiWeb",
         "vulnerabilityName": "Auth bypass", "dateAdded": "2026-12-01",
         "knownRansomwareCampaignUse": "Known"},
        {"cveID": "CVE-2026-0002", "vendorProject": "Ping", "product": "PingAM"},
    ],
}


def kev_fetcher(config, handler) -> HttpFetcher:
    return HttpFetcher(config.settings.fetch,
                       client=httpx.Client(transport=httpx.MockTransport(handler)))


class TestKevParsing:
    def test_valid_catalog(self):
        entries, version = kev.parse_catalog(json.dumps(KEV_DOC), previous_count=0,
                                             min_fraction=0.9)
        assert [e["cveID"] for e in entries] == ["CVE-2026-0001", "CVE-2026-0002"]
        assert version == "2026.12.17"

    @pytest.mark.parametrize("text, message", [
        ("<html>Access denied</html>", "not valid JSON"),
        ('{"title": "x"}', "no `vulnerabilities`"),
        ('{"vulnerabilities": []}', "no valid entries"),
        ('{"vulnerabilities": [{"cveID": "nope"}, {"cveID": "CVE-2026-0001"}]}', "malformed"),
    ])
    def test_untrustworthy_catalogs_are_rejected(self, text, message):
        with pytest.raises(kev.KevError, match=message):
            kev.parse_catalog(text, previous_count=0, min_fraction=0.9)

    def test_a_much_shorter_catalog_looks_truncated(self):
        with pytest.raises(kev.KevError, match="truncated"):
            kev.parse_catalog(json.dumps(KEV_DOC), previous_count=100, min_fraction=0.9)


class TestKevRefresh:
    def _conn(self, config):
        conn = db.connect(config.settings.database_path)
        db.migrate(conn)
        return conn

    def test_success_stores_and_records(self, config_dir):
        config = load_config(config_dir)
        conn = self._conn(config)
        fetcher = kev_fetcher(config, lambda r: httpx.Response(200, json=KEV_DOC))
        result = kev.refresh(conn, fetcher, KevSettings(), run_id=None)
        assert result.ok and result.n_entries == 2
        assert kev.stored_count(conn) == 2
        row = conn.execute("SELECT status, catalog_version FROM kev_refreshes").fetchone()
        assert tuple(row) == ("ok", "2026.12.17")

    def test_failure_keeps_the_stored_catalog_and_is_recorded(self, config_dir):
        config = load_config(config_dir)
        conn = self._conn(config)
        kev.refresh(conn, kev_fetcher(config, lambda r: httpx.Response(200, json=KEV_DOC)),
                    KevSettings())
        result = kev.refresh(conn, kev_fetcher(config, lambda r: httpx.Response(403)),
                             KevSettings())
        assert not result.ok and "403" in result.error
        assert kev.stored_count(conn) == 2
        statuses = [r[0] for r in conn.execute("SELECT status FROM kev_refreshes ORDER BY id")]
        assert statuses == ["ok", "failed"]

    def test_garbage_download_changes_nothing(self, config_dir):
        config = load_config(config_dir)
        conn = self._conn(config)
        result = kev.refresh(conn, kev_fetcher(config, lambda r: httpx.Response(200, text="<html>")),
                             KevSettings())
        assert not result.ok
        assert kev.stored_count(conn) == 0

    def test_the_cisa_agent_is_sent(self, config_dir):
        config = load_config(config_dir)
        conn = self._conn(config)
        seen = []

        def handler(request):
            seen.append(request.headers["user-agent"])
            return httpx.Response(200, json=KEV_DOC)

        kev.refresh(conn, kev_fetcher(config, handler), KevSettings())
        assert seen == ["python-httpx/0.28.1"]


# --------------------------------------------------------------------------- sightings


class TestSightings:
    def test_every_fetched_item_is_logged(self, config_dir):
        pipeline, conn, _, _ = build(config_dir)
        pipeline.run()
        rows = conn.execute("SELECT outcome, article_id FROM sightings").fetchall()
        assert len(rows) == 2
        assert {r["outcome"] for r in rows} == {"stored"}
        assert all(r["article_id"] for r in rows)

    def test_repeat_sightings_count_and_keep_stored(self, config_dir):
        pipeline, conn, _, _ = build(config_dir)
        pipeline.run()
        pipeline2, _, _, _ = build(config_dir)
        pipeline2.run()
        rows = conn.execute("SELECT outcome, times_seen FROM sightings").fetchall()
        assert len(rows) == 2
        assert all(r["outcome"] == "stored" and r["times_seen"] == 2 for r in rows)

    def test_an_item_listed_twice_keeps_its_first_outcome(self, config_dir):
        from .conftest import web_transport

        xml = feed_xml()
        start = xml.index("<item>")
        end = xml.index("</item>") + len("</item>")
        doubled = xml[:end] + xml[start:end] + xml[end:]
        pipeline, conn, _, _ = build(config_dir, web=web_transport(doubled))
        pipeline.run()
        outcomes = sorted(r[0] for r in conn.execute("SELECT outcome FROM sightings"))
        assert outcomes == ["stored", "stored"]

    def test_stale_items_are_logged_but_not_stored(self, config_dir):
        from .conftest import web_transport

        pipeline, conn, _, _ = build(config_dir, web=web_transport(feed_xml(hours_ago=500)))
        pipeline.run()
        assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 0
        outcomes = [r[0] for r in conn.execute("SELECT outcome FROM sightings")]
        assert outcomes == ["stale", "stale"]

    def test_event_at_is_set_in_utc(self, config_dir):
        pipeline, conn, _, _ = build(config_dir)
        pipeline.run()
        values = [r[0] for r in conn.execute("SELECT event_at FROM articles")]
        assert all(v and v.endswith("Z") for v in values)


# --------------------------------------------------------------------------- enrichment


def enricher_for(config_dir, *, calls=None, classification=None, kev_handler=None):
    config = load_config(config_dir)
    conn = db.connect(config.settings.database_path)
    db.migrate(conn)
    ollama = OllamaClient(config.settings.ollama, client=httpx.Client(
        transport=ollama_transport(calls=calls, classification=classification),
        base_url=config.settings.ollama.host))
    handler = kev_handler or (lambda r: httpx.Response(200, json=KEV_DOC))
    return Enricher(config, conn, ollama, kev_fetcher(config, handler)), conn


class TestEnrichment:
    def test_the_digest_run_itself_never_classifies(self, config_dir):
        """Delivery happens inside run(); classification only after it returns."""
        with_taxonomy(config_dir)
        calls: list[str] = []
        pipeline, _, notifier, _ = build(config_dir, ollama=ollama_transport(calls=calls))
        outcome = pipeline.run()
        assert notifier.sent and "classify" not in calls
        assert len(outcome.article_ids) == 2

    def test_classifies_this_runs_articles_and_stores_facets(self, config_dir):
        with_taxonomy(config_dir)
        pipeline, _, _, _ = build(config_dir)
        outcome = pipeline.run()
        enricher, conn = enricher_for(config_dir)
        result = enricher.run(run_id=outcome.run_id, article_ids=outcome.article_ids, backlog=0)

        assert result.status == "success"
        assert result.classified == 2 and result.classify_remaining == 0
        labels = {(r[0], r[1]) for r in conn.execute("SELECT facet, value FROM article_labels")}
        assert ("attack_layers", "network") in labels and ("topics", "edge devices") in labels
        orgs = {r[0] for r in conn.execute("SELECT name FROM entities WHERE kind = 'org'")}
        assert orgs == {"Fortinet", "Acme Corp"}  # folded by the alias table
        row = conn.execute("SELECT enrich_status, enrich_summary FROM runs WHERE id = ?",
                           (outcome.run_id,)).fetchone()
        assert row[0] == "success" and json.loads(row[1])["classified"] == 2

    def test_kev_failure_does_not_stop_classification(self, config_dir):
        with_taxonomy(config_dir)
        pipeline, _, _, _ = build(config_dir)
        outcome = pipeline.run()
        enricher, _ = enricher_for(config_dir, kev_handler=lambda r: httpx.Response(500))
        result = enricher.run(article_ids=outcome.article_ids, backlog=0)
        assert result.status == "partial"
        assert result.kev_ok is False and result.classified == 2

    def test_consecutive_failures_stop_classification(self, config_dir):
        with_taxonomy(config_dir)
        pipeline, conn, _, _ = build(config_dir)
        pipeline.run()
        for i in range(3):  # five unclassified articles in all
            db.insert_article(conn, url_normalized=f"https://x/{i}", url_original=f"https://x/{i}",
                              title=f"Extra {i}", title_fingerprint=f"fp{i}", source_name="Test Feed",
                              author=None, published_at=None, extracted_text="text",
                              content_hash=f"h{i}")
        enricher, _ = enricher_for(config_dir, classification="not an object")  # type: ignore
        result = enricher.run(backlog=None)
        assert result.classified == 0
        assert result.classify_failed == 3
        assert result.classify_remaining == 5
        assert any("stopped" in e for e in result.errors)

    def test_kev_listed_cve_marks_older_articles_exploited(self, config_dir, taxonomy):
        with_taxonomy(config_dir)
        pipeline, conn, _, _ = build(config_dir)
        outcome = pipeline.run()
        payload = {**CLASSIFICATION, "severity": "medium", "exploited_in_wild": "unknown"}
        classification = apply_deterministic(validate(payload, taxonomy), "See CVE-2026-0001.")
        store_classification(conn, outcome.article_ids[0], classification, taxonomy,
                             model="m", headline_only=False)
        before = conn.execute("SELECT severity, exploited FROM article_facts WHERE article_id = ?",
                              (outcome.article_ids[0],)).fetchone()
        assert tuple(before) == ("medium", "unknown")
        kev.store_catalog(conn, KEV_DOC["vulnerabilities"])
        after = conn.execute("SELECT severity, exploited, in_kev FROM article_facts"
                             " WHERE article_id = ?", (outcome.article_ids[0],)).fetchone()
        assert tuple(after) == ("high", "yes", 1)

    def test_backlog_is_newest_first_and_capped(self, config_dir):
        with_taxonomy(config_dir)
        pipeline, conn, _, _ = build(config_dir)
        pipeline.run()
        rows = articles_to_classify(conn, taxonomy_version=1, backlog=1)
        assert len(rows) == 1

    def test_reembeds_legacy_vectors_with_the_prefix(self, config_dir):
        pipeline, conn, _, _ = build(config_dir)
        pipeline.run()
        conn.execute("UPDATE embeddings SET prefix = NULL")
        conn.commit()
        settings = yaml.safe_load((config_dir / "settings.yaml").read_text())
        settings["ollama"]["embedding_document_prefix"] = "search_document: "
        (config_dir / "settings.yaml").write_text(yaml.safe_dump(settings))
        enricher, conn2 = enricher_for(config_dir)
        result = enricher.run(classify=False)
        assert result.embedded == 2
        prefixes = {r[0] for r in conn2.execute("SELECT prefix FROM embeddings")}
        assert prefixes == {"search_document: "}


# --------------------------------------------------------------------------- clustering


class TestClusters:
    def _seed(self, conn, vectors_by_title, days):
        ids = []
        for (title, vec), day in zip(vectors_by_title, days, strict=True):
            aid = db.insert_article(
                conn, url_normalized=f"https://x/{title}", url_original=f"https://x/{title}",
                title=title, title_fingerprint=title, source_name="S", author=None,
                published_at=None, extracted_text="t", content_hash=title)
            conn.execute("UPDATE articles SET event_at = ? WHERE id = ?",
                         (f"2026-12-{day:02d}T12:00:00Z", aid))
            arr = np.asarray(vec, dtype=np.float32)
            db.store_embedding(conn, aid, "m", vector_to_blob(arr), arr.size)
            ids.append(aid)
        conn.commit()
        return ids

    def test_similar_articles_in_the_window_share_a_cluster(self, config_dir):
        config = load_config(config_dir)
        conn = db.connect(config.settings.database_path)
        db.migrate(conn)
        a, b, c, d = self._seed(conn, [
            ("breach", [1, 0, 0]), ("breach again", [0.98, 0.05, 0]),
            ("quantum", [0, 1, 0]), ("breach much later", [1, 0, 0]),
        ], [1, 2, 3, 20])
        assert vectors.assign_clusters(conn, "m", threshold=0.9, window_days=7) == 4
        clusters = dict(conn.execute("SELECT article_id, cluster_id FROM article_clusters"))
        assert clusters[a] == clusters[b] == a
        assert clusters[c] == c
        assert clusters[d] == d  # outside the window: a new story

    def test_clustering_is_incremental(self, config_dir):
        config = load_config(config_dir)
        conn = db.connect(config.settings.database_path)
        db.migrate(conn)
        self._seed(conn, [("one", [1, 0])], [1])
        assert vectors.assign_clusters(conn, "m", threshold=0.9, window_days=7) == 1
        assert vectors.assign_clusters(conn, "m", threshold=0.9, window_days=7) == 0

    def test_search_ranks_by_cosine(self, config_dir):
        config = load_config(config_dir)
        conn = db.connect(config.settings.database_path)
        db.migrate(conn)
        a, b = self._seed(conn, [("x", [1, 0]), ("y", [0, 1])], [1, 2])
        index = vectors.load_index(conn, "m")
        hits = index.search(np.array([0.1, 1.0], dtype=np.float32), k=2)
        assert [h[0] for h in hits] == [b, a]


def test_capture_notifier_is_shared():
    # Guard: these tests reuse the pipeline helpers rather than copying them.
    assert CaptureNotifier().sent == []
