"""Persistence for incident reports and the incidents they consolidate into.

Each article's reports are stored as they came. A report joins the incident
with the same victim reported within ``merge_window_days``; otherwise it
starts a new one. The incident row is then rebuilt from all its reports, so
it is always derivable from them:

- categorical fields: the most recent report that knows the value wins
- counts and money: the largest figure reported (numbers grow as an
  investigation goes on)
- dates: the earliest stated
- multi-valued fields: the union
- AI involvement: the strongest any report documents, with that report's
  description and evidence
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import UTC, datetime, timedelta

from ..analytics.store import _entity_id
from ..db import transaction
from ..dedupe import title_similarity
from ..taxonomy import Taxonomy, entity_key
from . import countries
from .schema import AI_ORDER, IMPACT_ORDER, MULTI_FACETS, SCHEMA_VERSION, IncidentReport

# Report columns copied from IncidentReport as they are.
_REPORT_FIELDS = (
    "victim_name", "victim_type", "sector", "country", "attack_type", "initial_vector",
    "threat_actor", "actor_type", "attribution", "attacker_country", "attack_date",
    "disclosed_date", "impact_level", "records_affected", "people_affected", "downtime_days",
    "financial_loss_usd", "ransom_demand_usd", "ransom_paid", "status", "confirmation",
    "ai_involvement", "ai_description", "ai_evidence", "ai_evidence_verified", "summary",
    "impact_summary",
)
_LATEST_WINS = ("victim_type", "sector", "country", "attack_type", "initial_vector",
                "threat_actor", "actor_type", "attribution", "attacker_country", "ransom_paid",
                "status", "confirmation", "summary", "impact_summary")
_LARGEST = ("records_affected", "people_affected", "downtime_days", "financial_loss_usd",
            "ransom_demand_usd")
_UNKNOWN = {None, "", "unknown", "other"}

# Article types and attacker actions that make a digest-stream article worth
# reading for incidents.
INCIDENT_ARTICLE_TYPES = ("breach_incident", "active_exploitation", "threat_research")
INCIDENT_ACTIONS = ("ransomware", "data_exfiltration", "ddos", "fraud", "espionage")


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def victim_key(name: str | None, taxonomy: Taxonomy | None) -> tuple[str | None, str | None]:
    """``(key, display name)`` for a victim, with the taxonomy's aliases applied."""
    if not name:
        return None, None
    if taxonomy is not None:
        key, display = taxonomy.canonical_name(name)
    else:
        key, display = entity_key(name), name
    return (key or None), display


# --------------------------------------------------------------------------- #
# candidates
# --------------------------------------------------------------------------- #


def articles_to_extract(
    conn: sqlite3.Connection,
    *,
    article_ids: list[int] | None = None,
    backlog: int | None = None,
    include_digest: bool = True,
    reextract: bool = False,
) -> list[sqlite3.Row]:
    """Articles to read for incidents: ``article_ids`` first, then up to
    ``backlog`` older candidates, newest first (``None`` means all of them).

    Every attack-search article is a candidate. A digest-stream article is one
    only once it is classified as incident-shaped.
    """
    stale = "x.article_id IS NULL"
    if reextract:
        stale = f"(x.article_id IS NULL OR x.schema_version < {SCHEMA_VERSION})"
    digest_clause = ""
    if include_digest:
        types = ", ".join(f"'{t}'" for t in INCIDENT_ARTICLE_TYPES)
        actions = ", ".join(f"'{a}'" for a in INCIDENT_ACTIONS)
        digest_clause = (
            f" OR (c.domain = 'security' AND (c.article_type IN ({types})"
            " OR EXISTS (SELECT 1 FROM article_labels l WHERE l.article_id = a.id"
            f" AND l.facet = 'actions' AND l.value IN ({actions}))))"
        )
    base = (
        "SELECT a.id, a.title, a.source_name, a.extracted_text, a.event_at, a.stream"
        " FROM articles a"
        " LEFT JOIN classifications c ON c.article_id = a.id"
        " LEFT JOIN incident_extractions x ON x.article_id = a.id"
        f" WHERE {stale} AND (a.stream = 'attacks'{digest_clause})"
    )
    rows: list[sqlite3.Row] = []
    seen: set[int] = set()
    if article_ids:
        marks = ", ".join("?" for _ in article_ids)
        for row in conn.execute(f"{base} AND a.id IN ({marks}) ORDER BY a.id DESC", article_ids):
            rows.append(row)
            seen.add(row["id"])
    if backlog is None or backlog > 0:
        added = 0
        for row in conn.execute(f"{base} ORDER BY a.event_at DESC, a.id DESC"):
            if row["id"] in seen:
                continue
            rows.append(row)
            seen.add(row["id"])
            added += 1
            if backlog is not None and added >= backlog:
                break
    return rows


def pending_count(conn: sqlite3.Connection, *, include_digest: bool = True) -> int:
    return len(articles_to_extract(conn, backlog=None, include_digest=include_digest))


# --------------------------------------------------------------------------- #
# storing
# --------------------------------------------------------------------------- #


def record_failure(conn: sqlite3.Connection, article_id: int, model: str, error: str) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO incident_extractions (article_id, schema_version, model, status,"
            " n_incidents, error, created_at) VALUES (?, ?, ?, 'failed', 0, ?, ?)"
            " ON CONFLICT (article_id) DO UPDATE SET status = 'failed', error = excluded.error,"
            " created_at = excluded.created_at",
            (article_id, SCHEMA_VERSION, model, error[:500], _now()),
        )


def store_reports(
    conn: sqlite3.Connection,
    article_id: int,
    reports: list[IncidentReport],
    taxonomy: Taxonomy | None,
    *,
    model: str,
    merge_window_days: int,
) -> list[int]:
    """Replace this article's reports with ``reports``; returns the incident ids touched."""
    article = conn.execute("SELECT event_at FROM articles WHERE id = ?", (article_id,)).fetchone()
    event_at = article["event_at"] if article else None
    with transaction(conn):
        previous = {r[0] for r in conn.execute(
            "SELECT incident_id FROM incident_reports WHERE article_id = ?"
            " AND incident_id IS NOT NULL", (article_id,))}
        conn.execute("DELETE FROM incident_reports WHERE article_id = ?", (article_id,))

        touched: list[int] = []
        for position, report in enumerate(reports):
            key, display = victim_key(report.victim_name, taxonomy)
            incident_id = match_incident(conn, report, key, event_at, merge_window_days)
            if incident_id is None:
                incident_id = _new_incident(conn, key, display, event_at)
            values = {f: getattr(report, f) for f in _REPORT_FIELDS}
            values["victim_name"] = display or report.victim_name
            values["ai_evidence_verified"] = int(report.ai_evidence_verified)
            columns = ["article_id", "position", "incident_id", "schema_version", "model",
                       "victim_key", *values, "raw", "created_at"]
            args = [article_id, position, incident_id, SCHEMA_VERSION, model, key,
                    *values.values(),
                    json.dumps({**report.raw, "_labels": report.labels()}, ensure_ascii=False),
                    _now()]
            conn.execute(
                f"INSERT INTO incident_reports ({', '.join(columns)})"
                f" VALUES ({', '.join('?' for _ in columns)})",
                args,
            )
            if incident_id not in touched:
                touched.append(incident_id)

        conn.execute(
            "INSERT INTO incident_extractions (article_id, schema_version, model, status,"
            " n_incidents, error, created_at) VALUES (?, ?, ?, ?, ?, NULL, ?)"
            " ON CONFLICT (article_id) DO UPDATE SET schema_version = excluded.schema_version,"
            " model = excluded.model, status = excluded.status,"
            " n_incidents = excluded.n_incidents, error = NULL, created_at = excluded.created_at",
            (article_id, SCHEMA_VERSION, model, "incident" if reports else "none", len(reports),
             _now()),
        )
        for incident_id in sorted(previous | set(touched)):
            rebuild_incident(conn, incident_id, taxonomy)
    return touched


# Unnamed victims ("more than 50 Chinese payment firms") can only be matched by
# what the reports say, so the window is short and the summaries must overlap.
UNNAMED_WINDOW_DAYS = 7
UNNAMED_SUMMARY_SIMILARITY = 0.3
STRONG_OVERLAP = 0.5


def _compatible(left: str | None, right: str | None) -> bool:
    return left in _UNKNOWN or right in _UNKNOWN or left == right


def _contains(short: str, long: str) -> bool:
    """Whether every word of ``short`` is in ``long`` ("mistral" in "mistral ai")."""
    a, b = set(short.split()), set(long.split())
    return bool(a) and a < b and any(len(w) >= 4 for w in a)


def match_incident(conn: sqlite3.Connection, report: IncidentReport, key: str | None,
                   event_at: str | None, window_days: int) -> int | None:
    """The incident this report belongs to, or None for a new one.

    In order: the same victim key within the window; a victim key that contains
    or is contained in this one ("Mistral" / "Mistral AI") in a compatible
    country; for an unnamed victim, an unnamed incident of the same kind in the
    last week whose summary overlaps this one.
    """
    moment = _parse(event_at) or datetime.now(UTC)
    when = _iso(moment)

    def window(days: int) -> tuple[str, str]:
        return _iso(moment - timedelta(days=days)), _iso(moment + timedelta(days=days))

    if key:
        low, high = window(window_days)
        row = conn.execute(
            "SELECT id FROM incidents WHERE victim_key = ?"
            " AND last_reported_at >= ? AND reported_at <= ?"
            " ORDER BY ABS(julianday(reported_at) - julianday(?)) LIMIT 1",
            (key, low, high, when),
        ).fetchone()
        if row:
            return int(row[0])
        for row in conn.execute(
            "SELECT id, victim_key, country FROM incidents WHERE victim_key IS NOT NULL"
            " AND last_reported_at >= ? AND reported_at <= ?"
            " ORDER BY ABS(julianday(reported_at) - julianday(?))",
            (low, high, when),
        ):
            other = row["victim_key"]
            if (_contains(key, other) or _contains(other, key)) and _compatible(
                    row["country"], report.country):
                return int(row["id"])
        return None

    if not report.summary:
        return None
    low, high = window(UNNAMED_WINDOW_DAYS)
    best, best_score = None, UNNAMED_SUMMARY_SIMILARITY
    for row in conn.execute(
        "SELECT id, summary, country, victim_type, attack_type FROM incidents"
        " WHERE victim_key IS NULL AND summary IS NOT NULL"
        " AND last_reported_at >= ? AND reported_at <= ?",
        (low, high),
    ):
        if not (_compatible(row["country"], report.country)
                and _compatible(row["victim_type"], report.victim_type)):
            continue
        score = title_similarity(report.summary, row["summary"])
        # Models label one campaign differently from headline to headline
        # (account takeover / data breach); a strong overlap outweighs that.
        if not _compatible(row["attack_type"], report.attack_type) and score < STRONG_OVERLAP:
            continue
        if score >= best_score:
            best, best_score = int(row["id"]), score
    return best


def _new_incident(conn: sqlite3.Connection, key: str | None, name: str | None,
                  event_at: str | None) -> int:
    moment = event_at or _iso(datetime.now(UTC))
    cursor = conn.execute(
        "INSERT INTO incidents (victim_key, victim_name, victim_type, sector, attack_type,"
        " initial_vector, actor_type, attribution, reported_at, last_reported_at, impact_level,"
        " ransom_paid, status, confirmation, ai_involvement, updated_at)"
        " VALUES (?, ?, 'unknown', 'unknown', 'unknown', 'unknown', 'unknown', 'unknown', ?, ?,"
        " 'unknown', 'unknown', 'unknown', 'unknown', 'none', ?)",
        (key, name, moment, moment, _now()),
    )
    return int(cursor.lastrowid)


def rebuild_incident(conn: sqlite3.Connection, incident_id: int,
                     taxonomy: Taxonomy | None = None) -> None:
    """Recompute one incident from its reports; delete it when none are left."""
    reports = [dict(r) for r in conn.execute(
        "SELECT r.*, a.event_at, a.source_name FROM incident_reports r"
        " JOIN articles a ON a.id = r.article_id WHERE r.incident_id = ?"
        " ORDER BY a.event_at, r.id", (incident_id,))]
    if not reports:
        conn.execute("DELETE FROM incidents WHERE id = ?", (incident_id,))
        return

    merged: dict = {}
    names = Counter(r["victim_name"] for r in reports if r["victim_name"])
    merged["victim_name"] = names.most_common(1)[0][0] if names else None
    merged["victim_key"] = next((r["victim_key"] for r in reports
                                 if r["victim_name"] == merged["victim_name"]
                                 and r["victim_key"]), None)
    for column in _LATEST_WINS:
        known = [r[column] for r in reports if r[column] not in _UNKNOWN]
        fallback = "other" if any(r[column] == "other" for r in reports) else None
        merged[column] = known[-1] if known else (fallback or _default(column))
    for column in _LARGEST:
        values = [r[column] for r in reports if r[column] is not None]
        merged[column] = max(values) if values else None
    for column in ("attack_date", "disclosed_date"):
        values = [r[column] for r in reports if r[column]]
        merged[column] = min(values) if values else None
    merged["impact_level"] = max((r["impact_level"] for r in reports), key=IMPACT_ORDER.index)

    strongest = max(reports, key=lambda r: (AI_ORDER.index(r["ai_involvement"]),
                                            r["ai_evidence_verified"], bool(r["ai_description"])))
    merged["ai_involvement"] = strongest["ai_involvement"]
    documented = strongest if strongest["ai_description"] or strongest["ai_evidence"] else None
    if documented is None:
        # "none" overall, but a report may still document AI on the defense side.
        documented = next((r for r in reports if r["ai_description"]), None)
    merged["ai_description"] = documented["ai_description"] if documented else None
    merged["ai_evidence"] = documented["ai_evidence"] if documented else None
    merged["ai_evidence_verified"] = documented["ai_evidence_verified"] if documented else 0
    merged["ai_evidence_article_id"] = documented["article_id"] if documented else None

    merged["continent"] = countries.continent(merged["country"])
    merged["reported_at"] = min(r["event_at"] for r in reports)
    merged["last_reported_at"] = max(r["event_at"] for r in reports)
    merged["n_articles"] = len({r["article_id"] for r in reports})
    merged["n_sources"] = len({r["source_name"] for r in reports})
    merged["victim_entity_id"] = (
        _entity_id(conn, "org", merged["victim_key"], merged["victim_name"])
        if merged["victim_key"] else None
    )
    actor = merged["threat_actor"]
    merged["actor_entity_id"] = (
        _entity_id(conn, "threat_actor", entity_key(actor), actor) if actor else None
    )
    merged["updated_at"] = _now()

    assignments = ", ".join(f"{column} = ?" for column in merged)
    conn.execute(f"UPDATE incidents SET {assignments} WHERE id = ?",
                 [*merged.values(), incident_id])

    labels: set[tuple[str, str]] = set()
    for report in reports:
        for facet, value in json.loads(report["raw"]).get("_labels", []):
            if facet in MULTI_FACETS:
                labels.add((facet, value))
    if merged["ai_involvement"] == "none":
        labels = {(f, v) for f, v in labels if f != "ai_roles" or v == "ai_in_defense"}
    conn.execute("DELETE FROM incident_labels WHERE incident_id = ?", (incident_id,))
    conn.executemany(
        "INSERT INTO incident_labels (incident_id, facet, value) VALUES (?, ?, ?)",
        [(incident_id, facet, value) for facet, value in sorted(labels)],
    )


def _default(column: str) -> str | None:
    return None if column in ("country", "threat_actor", "attacker_country", "summary",
                              "impact_summary") else "unknown"


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
