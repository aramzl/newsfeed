"""The cyber attack tracker: config, validation, incident merging, the sweep,
the dashboard queries and the export."""

from __future__ import annotations

import csv
import io
import json
import threading
import urllib.request
from datetime import UTC, date, datetime, timedelta
from http.server import ThreadingHTTPServer

import httpx
import pytest
import yaml

from digest import db
from digest.attacks import countries, schema
from digest.attacks.export import incident_rows, to_csv
from digest.attacks.store import articles_to_extract, store_reports
from digest.attacks.sweep import AttackSweep
from digest.config import ConfigError, load_config
from digest.dashboard import attack_queries
from digest.dashboard.queries import Filters, QueryError
from digest.dashboard.server import DashboardState, make_handler
from digest.http import HttpFetcher
from digest.ollama import OllamaClient

from .conftest import INCIDENT, INCIDENTS, ollama_transport, web_transport, with_taxonomy
from .test_pipeline import feed_xml

TEXT = "Acme Hospital was hit by ransomware. Officials said the lure was written with ChatGPT."
LATEST = date(2026, 12, 28)


def report(**overrides):
    return schema.validate_incident({**INCIDENT, **overrides}, article_text=TEXT, latest=LATEST)


def flt(**params):
    out: dict[str, list[str]] = {}
    for k, v in params.items():
        out[k] = v if isinstance(v, list) else [str(v)]
    return Filters.from_params(out)


@pytest.fixture
def conn(config_dir):
    config = load_config(with_taxonomy(config_dir))
    connection = db.connect(config.settings.database_path)
    db.migrate(connection)
    yield connection
    connection.close()


def add_article(conn, title, *, days_ago=1.0, source="Feed", stream="attacks", text=TEXT):
    return db.insert_article(
        conn, url_normalized=f"https://e/{title}", url_original=f"https://e/{title}",
        title=title, title_fingerprint=title, source_name=source, author=None,
        published_at=datetime.now(UTC) - timedelta(days=days_ago), extracted_text=text,
        content_hash=title, stream=stream)


# --------------------------------------------------------------------------- countries


class TestCountries:
    def test_codes_and_names_normalize(self):
        assert countries.normalize_code("us") == "US"
        assert countries.normalize_code("United States of America") == "US"
        assert countries.normalize_code("UK") == "GB"
        assert countries.normalize_code("Côte d'Ivoire") == "CI"
        assert countries.normalize_code("unknown") is None
        assert countries.normalize_code(None) is None

    def test_continents(self):
        assert countries.continent("JP") == "Asia"
        assert countries.continent("BR") == "South America"
        assert countries.continent(None) is None


# --------------------------------------------------------------------------- validation


class TestValidation:
    def test_a_full_incident_validates(self):
        r = report()
        assert r.victim_name == "Acme Hospital"
        assert r.country == "DE" and r.countries == ["DE", "AT"]
        assert r.attack_types == ["ransomware", "data_breach"]
        assert r.actor_type == "ransomware_group"  # ransomware with a named actor
        assert r.people_affected is None and r.financial_loss_usd is None  # -1 = unknown
        assert r.ransom_demand_usd == 2_000_000

    def test_record_counts_raise_the_impact_level(self):
        assert report(records_affected=250_000).impact_level == "high"
        assert report(records_affected=17_000_000).impact_level == "critical"
        assert report(records_affected=-1, impact_level="low").impact_level == "low"

    def test_unknown_values_fall_back(self):
        r = report(sector="space pirates", country="Atlantis", attack_type="nope")
        assert r.sector == "unknown" and r.country is None
        assert r.attack_type == "ransomware"  # first of attack_types

    def test_dates_must_be_iso_and_not_in_the_future(self):
        assert report(attack_date="2026-12").attack_date == "2026-12"
        assert report(attack_date="2027-03-01").attack_date is None
        assert report(attack_date="last week").attack_date is None
        assert report(attack_date="2026-02-30").attack_date is None

    def test_a_year_the_article_never_states_is_re_anchored(self):
        # "Christmas Eve" in a December 2026 headline; the model wrote 2025.
        assert report(attack_date="2025-12-24").attack_date == "2026-12-24"
        # A year the article does state is kept.
        r = schema.validate_incident({**INCIDENT, "attack_date": "2025-12-24"},
                                     article_text=TEXT + " It began in December 2025.",
                                     latest=LATEST)
        assert r.attack_date == "2025-12-24"
        # Early January articles about late December keep the previous year.
        assert schema.anchor_year("2026-12-30", text="", latest=date(2027, 1, 3)) == "2026-12-30"
        # "Last March": moving it to this year would be wrong, so it is kept.
        assert schema.anchor_year("2025-03", text="", latest=LATEST) == "2025-03"

    def test_ai_confirmed_with_a_verbatim_quote(self):
        r = report()
        assert r.ai_involvement == "confirmed" and r.ai_evidence_verified

    def test_ai_quote_not_in_the_article_downgrades_to_suspected(self):
        r = report(ai_evidence="hackers built a custom AI model")
        assert r.ai_involvement == "suspected" and not r.ai_evidence_verified

    def test_ai_claim_on_an_article_that_never_mentions_ai_is_dropped(self):
        r = schema.validate_incident(INCIDENT, article_text="Acme Hospital hit by ransomware.",
                                     latest=LATEST)
        assert r.ai_involvement == "none" and r.ai_roles == [] and r.ai_evidence is None

    def test_ai_only_on_the_defense_side_is_not_involvement(self):
        r = report(ai_roles=["ai_in_defense"], ai_description="An AI tool spotted it.")
        assert r.ai_involvement == "none"
        assert r.ai_roles == ["ai_in_defense"] and r.ai_description

    def test_generic_actor_descriptions_are_not_names(self):
        assert report(threat_actor="North Korean hackers").threat_actor is None
        assert report(threat_actor="Lazarus Group").threat_actor == "Lazarus Group"

    def test_not_an_attack_report(self):
        assert schema.validate({"is_attack_report": False, "incidents": [INCIDENT]},
                               article_text=TEXT, latest=LATEST) == []

    def test_the_outlet_is_never_the_victim(self):
        r = schema.validate_incident({**INCIDENT, "victim_name": "Feed"}, article_text=TEXT,
                                     latest=LATEST, publisher="Feed")
        assert r.victim_name is None

    def test_schema_constrains_country_codes(self):
        props = schema.build_schema()["properties"]["incidents"]["items"]["properties"]
        assert "US" in props["country"]["enum"] and "unknown" in props["country"]["enum"]
        assert set(props["ai_involvement"]["enum"]) == {"confirmed", "suspected", "none"}


# --------------------------------------------------------------------------- merging


class TestMerging:
    def test_same_victim_merges_and_consolidates(self, conn):
        a = add_article(conn, "Acme Hospital hit", days_ago=3, source="A")
        b = add_article(conn, "Acme Hospital update", days_ago=1, source="B")
        store_reports(conn, a, [report(records_affected=250_000, status="ongoing")], None,
                      model="m", merge_window_days=45)
        store_reports(conn, b, [report(records_affected=900_000, status="recovered",
                                       ai_involvement="none", ai_roles=[])],
                      None, model="m", merge_window_days=45)
        rows = conn.execute("SELECT * FROM incidents").fetchall()
        assert len(rows) == 1
        i = rows[0]
        assert i["n_articles"] == 2 and i["n_sources"] == 2
        assert i["records_affected"] == 900_000          # largest figure
        assert i["status"] == "recovered"               # latest report
        assert i["ai_involvement"] == "confirmed"       # strongest report
        assert i["ai_evidence_article_id"] == a
        assert i["continent"] == "Europe"

    def test_name_containment_merges(self, conn):
        a = add_article(conn, "Mistral hit", days_ago=2)
        b = add_article(conn, "Mistral AI hit", days_ago=1)
        store_reports(conn, a, [report(victim_name="Mistral", country="FR")], None,
                      model="m", merge_window_days=45)
        store_reports(conn, b, [report(victim_name="Mistral AI", country="FR")], None,
                      model="m", merge_window_days=45)
        assert conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 1

    def test_different_country_does_not_merge_on_containment(self, conn):
        a = add_article(conn, "Quantum hit", days_ago=2)
        b = add_article(conn, "Quantum Health hit", days_ago=1)
        store_reports(conn, a, [report(victim_name="Quantum", country="US")], None,
                      model="m", merge_window_days=45)
        store_reports(conn, b, [report(victim_name="Quantum Health", country="GB")], None,
                      model="m", merge_window_days=45)
        assert conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 2

    def test_outside_the_window_is_a_new_incident(self, conn):
        a = add_article(conn, "Acme 1", days_ago=100)
        b = add_article(conn, "Acme 2", days_ago=1)
        for aid in (a, b):
            store_reports(conn, aid, [report()], None, model="m", merge_window_days=45)
        assert conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 2

    def test_unnamed_victims_merge_on_overlapping_summaries(self, conn):
        a = add_article(conn, "Payment firms 1", days_ago=2)
        b = add_article(conn, "Payment firms 2", days_ago=1)
        c = add_article(conn, "Unrelated", days_ago=1)
        common = {"victim_name": "", "victim_type": "multiple_organizations", "country": "CN",
                  "attack_type": "account_takeover"}
        store_reports(conn, a, [report(**common, summary="Hackers using AI hit accounts of more "
                                       "than 50 Chinese payment firms on Christmas Eve.")],
                      None, model="m", merge_window_days=45)
        store_reports(conn, b, [report(**common, summary="More than 50 Chinese payment firms "
                                       "were targeted by hackers using AI tools.")],
                      None, model="m", merge_window_days=45)
        d = add_article(conn, "Payment firms 3", days_ago=1)
        store_reports(conn, d, [report(**{**common, "attack_type": "data_breach"},
                                       summary="More than 50 Chinese payment firms targeted by "
                                       "hackers using AI tools on Christmas Eve.")],
                      None, model="m", merge_window_days=45)
        store_reports(conn, c, [report(**common, summary="A botnet flooded regional banks.")],
                      None, model="m", merge_window_days=45)
        assert conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 2

    def test_rereading_an_article_replaces_its_reports(self, conn):
        a = add_article(conn, "Acme")
        store_reports(conn, a, [report()], None, model="m", merge_window_days=45)
        store_reports(conn, a, [], None, model="m", merge_window_days=45)
        assert conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 0
        assert conn.execute("SELECT status FROM incident_extractions").fetchone()[0] == "none"

    def test_labels_are_stored(self, conn):
        a = add_article(conn, "Acme")
        store_reports(conn, a, [report()], None, model="m", merge_window_days=45)
        facets = {(r[0], r[1]) for r in conn.execute("SELECT facet, value FROM incident_labels")}
        assert ("countries", "AT") in facets and ("ai_roles", "ai_generated_phishing") in facets
        assert ("data_types", "health") in facets


# --------------------------------------------------------------------------- candidates


def test_candidates_are_attack_articles_and_incident_shaped_digest_articles(conn):
    attack = add_article(conn, "From the attack search")
    digest_plain = add_article(conn, "Quantum milestone", stream="digest")
    digest_breach = add_article(conn, "Breach at Acme", stream="digest")
    for aid, kind in ((digest_plain, "research"), (digest_breach, "breach_incident")):
        conn.execute(
            "INSERT INTO classifications (article_id, taxonomy_version, model, domain,"
            " article_type, severity, exploited, patch_available, raw, created_at)"
            " VALUES (?, 1, 'm', ?, ?, 'info', 'unknown', 'unknown', '{}', 'now')",
            (aid, "security" if kind == "breach_incident" else "quantum", kind))
    conn.commit()
    ids = {r["id"] for r in articles_to_extract(conn)}
    assert ids == {attack, digest_breach}
    assert {r["id"] for r in articles_to_extract(conn, include_digest=False)} == {attack}


# --------------------------------------------------------------------------- config


class TestConfig:
    def test_attacks_yaml_is_optional(self, config_dir):
        assert load_config(config_dir).attack_sources == []

    def test_attacks_yaml_loads_with_max_items(self, config_dir):
        (config_dir / "attacks.yaml").write_text(yaml.safe_dump({"sources": [
            {"name": "Attacks", "type": "rss", "url": "https://feed.example.com/a",
             "max_items": 5, "headline_only": True}]}))
        config = load_config(config_dir)
        assert config.attack_sources[0].max_items == 5
        assert config.settings.attacks.merge_window_days == 45

    def test_name_clash_with_feeds_is_rejected(self, config_dir):
        (config_dir / "attacks.yaml").write_text(yaml.safe_dump({"sources": [
            {"name": "Test Feed", "type": "rss", "url": "https://x.example.com/"}]}))
        with pytest.raises(ConfigError, match="also used in feeds.yaml"):
            load_config(config_dir)

    def test_bad_max_items_is_rejected(self, config_dir):
        (config_dir / "attacks.yaml").write_text(yaml.safe_dump({"sources": [
            {"name": "A", "type": "rss", "url": "https://x.example.com/", "max_items": 0}]}))
        with pytest.raises(ConfigError, match="attacks.yaml.*max_items"):
            load_config(config_dir)

    def test_shipped_attacks_yaml_parses(self):
        from pathlib import Path

        from digest.config import parse_sources
        shipped = Path(__file__).resolve().parents[1] / "config" / "attacks.yaml"
        sources = parse_sources(yaml.safe_load(shipped.read_text()), "attacks.yaml")
        assert len(sources) >= 10


# --------------------------------------------------------------------------- sweep


def make_sweep(config_dir, *, incidents=None, calls=None, feed=None):
    with_taxonomy(config_dir)
    (config_dir / "attacks.yaml").write_text(yaml.safe_dump({"sources": [
        {"name": "Attack Search", "type": "rss", "url": "https://feed.example.com/attacks",
         "max_items": 1}]}))
    config = load_config(config_dir)
    conn = db.connect(config.settings.database_path)
    db.migrate(conn)
    ollama = OllamaClient(config.settings.ollama, client=httpx.Client(
        transport=ollama_transport(incidents=incidents, calls=calls),
        base_url=config.settings.ollama.host))
    fetcher = HttpFetcher(config.settings.fetch, client=httpx.Client(
        transport=web_transport(feed or feed_xml()), follow_redirects=True))
    return AttackSweep(config, conn, ollama, fetcher), conn


class TestSweep:
    def test_search_stores_attack_articles_and_extracts_incidents(self, config_dir):
        calls: list = []
        sweep, conn = make_sweep(config_dir, calls=calls)
        outcome = sweep.run()
        assert outcome.status == "success", outcome.errors
        assert outcome.fetched == 1 and outcome.new == 1      # max_items: 1
        assert outcome.reports == 1
        assert conn.execute("SELECT stream FROM articles").fetchone()[0] == "attacks"
        assert conn.execute("SELECT kind FROM runs").fetchone()[0] == "attacks"
        assert "classify" in calls and "incidents" in calls
        assert "score" not in calls and "summarize" not in calls  # never in the digest
        incident = conn.execute("SELECT * FROM incidents").fetchone()
        assert incident["victim_name"] == "Acme Hospital"
        # The feed text never mentions AI, so the stubbed AI claim is dropped.
        assert incident["ai_involvement"] == "none"

    def test_a_second_sweep_finds_nothing_new(self, config_dir):
        sweep, _ = make_sweep(config_dir)
        sweep.run()
        sweep2, conn = make_sweep(config_dir)
        outcome = sweep2.run()
        assert outcome.new == 0 and outcome.read == 0
        assert conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 1

    def test_non_attack_articles_are_marked_read(self, config_dir):
        sweep, conn = make_sweep(config_dir, incidents={"is_attack_report": False,
                                                        "incidents": []})
        outcome = sweep.run()
        assert outcome.read == 1 and outcome.reports == 0
        assert conn.execute("SELECT status FROM incident_extractions").fetchone()[0] == "none"
        assert outcome.remaining == 0

    def test_garbage_answers_are_recorded_as_failures(self, config_dir):
        sweep, conn = make_sweep(config_dir, incidents=["not", "an", "object"])
        outcome = sweep.run()
        assert outcome.reports == 0
        assert conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 0


# --------------------------------------------------------------------------- dashboard


@pytest.fixture
def seeded(conn):
    ai_text = TEXT
    plain = "Globex was hit by a DDoS attack."
    specs = [
        ("Acme ransomware", 2, ai_text, {}),
        ("Globex DDoS", 3, plain, {"victim_name": "Globex", "country": "US", "attack_type": "ddos",
                                   "attack_types": ["ddos"], "sector": "finance",
                                   "threat_actor": "", "records_affected": -1,
                                   "impact_level": "low"}),
        ("Old breach", 40, plain, {"victim_name": "Initech", "country": "GB"}),
    ]
    for title, days, text, overrides in specs:
        aid = add_article(conn, title, days_ago=days, text=text, source=f"S-{title}")
        reports = schema.validate({"is_attack_report": True,
                                   "incidents": [{**INCIDENT, **overrides}]},
                                  article_text=text, latest=datetime.now(UTC).date() + timedelta(days=1))
        store_reports(conn, aid, reports, None, model="m", merge_window_days=45)
    return conn


class TestDashboard:
    def test_overview_counts_the_window(self, seeded):
        o = attack_queries.overview(seeded, flt(days=30))
        assert o["current"]["incidents"] == 2
        assert o["current"]["ai"] == 1 and o["current"]["ransomware"] == 1
        assert o["previous"]["incidents"] == 1

    def test_breakdown_by_country_has_names(self, seeded):
        rows = attack_queries.breakdown(seeded, flt(days=30), "country")["rows"]
        assert {(r["value"], r["label"]) for r in rows} == {("DE", "Germany"),
                                                           ("US", "United States")}

    def test_incident_filters(self, seeded):
        only_us = attack_queries.incidents(seeded, flt(days=30, inc="country:US"))["rows"]
        assert [r["victim_name"] for r in only_us] == ["Globex"]
        ai = attack_queries.incidents(seeded, flt(days=30, inc="ai_involvement:any"))["rows"]
        assert [r["victim_name"] for r in ai] == ["Acme Hospital"]
        multi = attack_queries.incidents(seeded, flt(days=30, inc="data_types:health"))["rows"]
        assert len(multi) == 2

    def test_bad_incident_filters_are_rejected(self):
        with pytest.raises(QueryError):
            flt(inc="victim_name; DROP TABLE x:1")
        with pytest.raises(QueryError):
            flt(stream="everything")

    def test_timeseries_by_ai_and_impact_order(self, seeded):
        ts = attack_queries.timeseries(seeded, flt(days=30), "impact_level")
        assert [s["name"] for s in ts["series"]] == ["high", "low"]
        assert sum(sum(s["values"]) for s in ts["series"]) == 2

    def test_detail_documents_ai(self, seeded):
        acme = attack_queries.incidents(seeded, flt(days=30, inc="country:DE"))["rows"][0]
        detail = attack_queries.incident_detail(seeded, acme["id"])
        assert detail["ai_evidence_verified"] and "ChatGPT" in detail["ai_evidence"]
        assert detail["reports"][0]["stream"] == "attacks"

    def test_main_overview_carries_incident_counts(self, seeded):
        from digest.dashboard import queries
        o = queries.overview(seeded, flt(days=30))
        assert o["current"]["incidents"] == 2 and o["current"]["ai_incidents"] == 1

    def test_stream_filter_splits_articles(self, seeded):
        from digest.dashboard import queries
        add_article(seeded, "A digest article", stream="digest")
        assert queries.overview(seeded, flt(days=30, stream="digest"))["current"]["articles"] == 1


class TestExport:
    def test_csv_has_every_attribute(self, seeded):
        rows = incident_rows(seeded)
        parsed = list(csv.DictReader(io.StringIO(to_csv(rows))))
        assert len(parsed) == 3
        acme = next(r for r in parsed if r["victim_name"] == "Acme Hospital")
        assert acme["country_name"] == "Germany" and acme["other_countries"] == "AT"
        assert acme["ai_involvement"] == "confirmed" and acme["ai_evidence_verified"] == "True"
        assert acme["urls"].startswith("https://e/")

    def test_ai_only(self, seeded):
        assert [r["victim_name"] for r in incident_rows(seeded, ai_only=True)] == ["Acme Hospital"]

    def test_http_download(self, config_dir, seeded):
        config = load_config(config_dir)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(DashboardState(config)))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            with urllib.request.urlopen(f"{base}/api/attacks/export?days=30&format=json") as r:
                assert "attachment" in r.headers["Content-Disposition"]
                assert len(json.loads(r.read())) == 2
            with urllib.request.urlopen(f"{base}/api/attacks/overview?days=30") as r:
                assert json.loads(r.read())["current"]["incidents"] == 2
        finally:
            httpd.shutdown()
            httpd.server_close()


def test_incidents_fixture_is_an_attack_report():
    assert INCIDENTS["is_attack_report"] is True
