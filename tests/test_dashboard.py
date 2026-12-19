"""Dashboard queries and the HTTP layer."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from http.server import ThreadingHTTPServer

import pytest
import yaml

from digest import db
from digest.analytics.store import store_classification
from digest.classify import apply_deterministic, validate
from digest.config import load_config
from digest.dashboard import queries
from digest.dashboard.queries import Filters, QueryError
from digest.dashboard.server import DashboardState, handle_api, make_handler
from digest.taxonomy import parse_taxonomy

from .conftest import CLASSIFICATION, SHIPPED_TAXONOMY, with_taxonomy


@pytest.fixture
def seeded(config_dir):
    """Three classified articles: two security (one critical), one quantum."""
    with_taxonomy(config_dir)
    config = load_config(config_dir)
    taxonomy = parse_taxonomy(yaml.safe_load(SHIPPED_TAXONOMY.read_text()))
    conn = db.connect(config.settings.database_path)
    db.migrate(conn)
    now = datetime.now(UTC)
    specs = [
        ("FortiWeb exploited", {**CLASSIFICATION, "severity": "critical"}, 1, "CVE-2026-1111"),
        ("Okta phishing wave", {**CLASSIFICATION, "attack_layers": ["human_social"],
                                "actions": ["phishing_social"], "severity": "medium",
                                "exploited_in_wild": "no"}, 2, ""),
        ("Qubits up", {"domain": "quantum", "article_type": "research", "severity": "info"}, 40, ""),
    ]
    ids = []
    for title, payload, days_ago, text in specs:
        aid = db.insert_article(conn, url_normalized=f"https://e/{title}",
                                url_original=f"https://e/{title}", title=title,
                                title_fingerprint=title, source_name="Feed", author=None,
                                published_at=now - timedelta(days=days_ago),
                                extracted_text=f"{title} body {text}", content_hash=title)
        result = apply_deterministic(validate(payload, taxonomy), text)
        store_classification(conn, aid, result, taxonomy, model="m", headline_only=False)
        ids.append(aid)
    conn.commit()
    yield config, conn, ids
    conn.close()


def flt(**params):
    return Filters.from_params({k: [str(v)] for k, v in params.items()})


class TestFilters:
    def test_defaults_to_thirty_days_daily(self):
        f = flt()
        assert f.grain == "day"
        assert (f.end - f.start).days == 30

    def test_long_ranges_switch_to_weeks(self):
        assert flt(days=180).grain == "week"

    def test_previous_window_has_the_same_length(self):
        f = flt(days=7)
        p = f.previous()
        assert p.end == f.start and p.end - p.start == f.end - f.start

    def test_rejects_inverted_ranges(self):
        with pytest.raises(QueryError):
            flt(**{"from": "2026-12-10", "to": "2026-12-01"})

    def test_rejects_non_numeric_entities(self):
        with pytest.raises(QueryError):
            Filters.from_params({"entity": ["1; DROP TABLE x"]})

    def test_buckets_cover_the_window(self):
        f = flt(days=7)
        assert 7 <= len(f.buckets()) <= 8


class TestQueries:
    def test_overview_counts_the_window(self, seeded):
        _, conn, _ = seeded
        o = queries.overview(conn, flt(days=30))
        assert o["current"]["articles"] == 2
        assert o["current"]["critical"] == 1
        assert o["current"]["cves"] == 1
        assert o["previous"]["articles"] == 1  # the quantum article, 40 days ago

    def test_label_filter(self, seeded):
        _, conn, _ = seeded
        f = Filters.from_params({"days": ["30"], "attack_layers": ["human_social"]})
        assert queries.overview(conn, f)["current"]["articles"] == 1

    def test_breakdown_reports_the_delta(self, seeded):
        _, conn, _ = seeded
        rows = {r["value"]: r for r in queries.breakdown(conn, flt(days=30), "domain")["rows"]}
        assert rows["security"]["n"] == 2 and rows["security"]["delta"] == 2

    def test_timeseries_keeps_severity_order(self, seeded):
        _, conn, _ = seeded
        names = [s["name"] for s in queries.timeseries(conn, flt(days=30), "severity")["series"]]
        assert names == ["critical", "medium"]

    def test_heatmap_pairs(self, seeded):
        _, conn, _ = seeded
        data = queries.heatmap(conn, flt(days=30))
        assert {"row": "human_social", "col": "phishing_social", "n": 1} in data["cells"]

    def test_entities_by_role(self, seeded):
        _, conn, _ = seeded
        names = [r["name"] for r in queries.entities(conn, flt(days=30), "org", "affected")["rows"]]
        assert names == ["Acme Corp"]

    def test_critical_feed(self, seeded):
        _, conn, _ = seeded
        titles = [r["title"] for r in queries.critical_feed(conn, flt(days=30))["rows"]]
        assert titles[0] == "FortiWeb exploited"

    def test_stories_label_and_unclassified_severity(self, seeded):
        _, conn, _ = seeded
        now = datetime.now(UTC)
        extra = [
            db.insert_article(conn, url_normalized=f"https://e/s{i}", url_original=f"https://e/s{i}",
                              title=t, title_fingerprint=t, source_name=f"Src{i}", author=None,
                              published_at=now - timedelta(days=1), extracted_text=t,
                              content_hash=t)
            for i, t in enumerate(["Vague headline", "The central headline", "Another take"])
        ]
        conn.executemany(
            "INSERT INTO article_clusters (article_id, cluster_id, similarity) VALUES (?, ?, ?)",
            [(extra[0], extra[0], None), (extra[1], extra[0], 0.95), (extra[2], extra[0], 0.88)],
        )
        conn.commit()
        rows = queries.stories(conn, flt(days=30))["rows"]
        assert [(r["title"], r["articles"], r["worst"]) for r in rows] == [
            ("The central headline", 3, None)  # unclassified, not "info"
        ]

    def test_keyword_search(self, seeded):
        _, conn, _ = seeded
        rows = queries.keyword_search(conn, flt(days=30), "okta")["rows"]
        assert [r["title"] for r in rows] == ["Okta phishing wave"]

    def test_fts_query_is_quoted(self):
        assert queries.fts_query('foo" OR bar*') == '"foo" "OR" "bar"'
        with pytest.raises(QueryError):
            queries.fts_query("***")

    def test_article_detail(self, seeded):
        _, conn, ids = seeded
        detail = queries.article_detail(conn, ids[0])
        assert detail["title"] == "FortiWeb exploited"
        assert any(e["name"] == "CVE-2026-1111" for e in detail["entities"])


class TestSqlConsole:
    def test_select_works(self, seeded):
        _, conn, _ = seeded
        result = queries.run_sql(conn, "SELECT COUNT(*) AS n FROM articles;")
        assert result["columns"] == ["n"] and result["rows"] == [[3]]

    @pytest.mark.parametrize("sql", ["DELETE FROM articles", "DROP TABLE kev",
                                     "SELECT 1; DELETE FROM articles", ""])
    def test_writes_are_refused(self, seeded, sql):
        config, _, _ = seeded
        conn = DashboardState(config).connect()  # read-only, as the server uses
        with pytest.raises(QueryError):
            queries.run_sql(conn, sql)

    def test_the_server_connection_is_read_only(self, seeded):
        config, _, _ = seeded
        conn = DashboardState(config).connect()
        with pytest.raises(Exception, match="readonly|read-only|query_only"):
            conn.execute("DELETE FROM articles")


class TestHttp:
    @pytest.fixture
    def server(self, seeded):
        config, _, _ = seeded
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(DashboardState(config)))
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
        httpd.shutdown()
        httpd.server_close()

    def test_index_and_api(self, server):
        with urllib.request.urlopen(f"{server}/") as r:
            assert b"Security news trends" in r.read()
        with urllib.request.urlopen(f"{server}/api/overview?days=30") as r:
            assert json.loads(r.read())["current"]["articles"] == 2

    def test_bad_params_are_400(self, server):
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"{server}/api/timeseries?dim=nope")
        assert exc.value.code == 400

    def test_foreign_host_header_is_refused(self, server):
        request = urllib.request.Request(f"{server}/api/overview",
                                         headers={"Host": "evil.example.com"})
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(request)
        assert exc.value.code == 403

    def test_path_traversal_is_refused(self, server):
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"{server}/../server.py")
        assert exc.value.code == 404


def test_handle_api_rejects_unknown_endpoints(seeded):
    config, _, _ = seeded
    with pytest.raises(QueryError):
        handle_api(DashboardState(config), "/api/nope", {}, None)
