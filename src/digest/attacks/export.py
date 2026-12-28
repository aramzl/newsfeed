"""Incidents as flat rows, for CSV/JSON export and the CLI listing."""

from __future__ import annotations

import csv
import io
import json
import sqlite3

from . import countries

COLUMNS = (
    "id", "reported_at", "last_reported_at", "attack_date", "disclosed_date",
    "victim_name", "victim_type", "sector", "country", "country_name", "continent",
    "other_countries", "attack_type", "attack_types", "initial_vector", "threat_actor",
    "actor_type", "attribution", "attacker_country", "impact_level", "impacts", "data_types",
    "records_affected", "people_affected", "downtime_days", "financial_loss_usd",
    "ransom_demand_usd", "ransom_paid", "status", "confirmation", "ai_involvement", "ai_roles",
    "ai_description", "ai_evidence", "ai_evidence_verified", "ai_evidence_url", "summary",
    "impact_summary", "n_articles", "n_sources", "sources", "urls",
)


def incident_rows(conn: sqlite3.Connection, *, since: str | None = None,
                  ai_only: bool = False, limit: int | None = None) -> list[dict]:
    """Every incident (newest first) with its labels and articles flattened."""
    clauses, args = ["1"], []
    if since:
        clauses.append("i.reported_at >= ?")
        args.append(since)
    if ai_only:
        clauses.append("i.ai_involvement != 'none'")
    sql = (
        "SELECT i.*, ev.url_original AS ai_evidence_url FROM incidents i"
        " LEFT JOIN articles ev ON ev.id = i.ai_evidence_article_id"
        f" WHERE {' AND '.join(clauses)} ORDER BY i.reported_at DESC, i.id DESC"
    )
    if limit:
        sql += " LIMIT ?"
        args.append(limit)
    rows = [dict(r) for r in conn.execute(sql, args)]
    if not rows:
        return []
    ids = [r["id"] for r in rows]
    marks = ", ".join("?" for _ in ids)
    labels: dict[int, dict[str, list[str]]] = {}
    for r in conn.execute(
        f"SELECT incident_id, facet, value FROM incident_labels WHERE incident_id IN ({marks})"
        " ORDER BY facet, value", ids,
    ):
        labels.setdefault(r[0], {}).setdefault(r[1], []).append(r[2])
    articles: dict[int, list[tuple[str, str]]] = {}
    for r in conn.execute(
        "SELECT DISTINCT ir.incident_id, a.source_name, a.url_original FROM incident_reports ir"
        f" JOIN articles a ON a.id = ir.article_id WHERE ir.incident_id IN ({marks})"
        " ORDER BY a.event_at", ids,
    ):
        articles.setdefault(r[0], []).append((r[1], r[2]))

    out = []
    for row in rows:
        facets = labels.get(row["id"], {})
        linked = articles.get(row["id"], [])
        row["country_name"] = countries.name(row["country"])
        row["other_countries"] = [c for c in facets.get("countries", []) if c != row["country"]]
        for facet in ("attack_types", "impacts", "data_types", "ai_roles"):
            row[facet] = facets.get(facet, [])
        row["sources"] = list(dict.fromkeys(s for s, _ in linked))
        row["urls"] = [u for _, u in linked]
        row["ai_evidence_verified"] = bool(row["ai_evidence_verified"])
        out.append({c: row.get(c) for c in COLUMNS})
    return out


def to_csv(rows: list[dict]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: "; ".join(v) if isinstance(v, list) else v for k, v in row.items()})
    return buffer.getvalue()


def to_json(rows: list[dict]) -> str:
    return json.dumps(rows, ensure_ascii=False, indent=2)
