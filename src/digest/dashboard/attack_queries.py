"""Read-only queries behind the dashboard's "Cyber attacks" tab.

Incidents are placed in time by ``reported_at`` (the first article about
them), not the attack date, which is often unknown or months earlier.
"""

from __future__ import annotations

import sqlite3

from ..attacks import countries
from ..attacks.export import incident_rows
from .queries import INCIDENT_MULTI, INCIDENT_SINGLE, TOP_SERIES, Filters, QueryError, _rows

IMPACT_LEVELS = ("critical", "high", "medium", "low", "unknown")
AI_LEVELS = ("confirmed", "suspected", "none")

_LIST_COLUMNS = """i.id, i.victim_name, i.victim_type, i.sector, i.country, i.continent,
    i.attack_type, i.initial_vector, i.threat_actor, i.actor_type, i.attribution,
    i.attacker_country, i.attack_date, i.disclosed_date, i.reported_at, i.last_reported_at,
    i.impact_level, i.records_affected, i.people_affected, i.downtime_days,
    i.financial_loss_usd, i.ransom_demand_usd, i.ransom_paid, i.status, i.confirmation,
    i.ai_involvement, i.ai_description, i.ai_evidence, i.ai_evidence_verified, i.summary,
    i.impact_summary, i.n_articles, i.n_sources,
    (SELECT GROUP_CONCAT(value, ',') FROM incident_labels il WHERE il.incident_id = i.id
       AND il.facet = 'ai_roles') AS ai_roles,
    (SELECT a.url_original FROM incident_reports r JOIN articles a ON a.id = r.article_id
       WHERE r.incident_id = i.id ORDER BY a.event_at LIMIT 1) AS url"""

_IMPACT_RANK = ("CASE i.impact_level WHEN 'critical' THEN 0 WHEN 'high' THEN 1"
                " WHEN 'medium' THEN 2 WHEN 'low' THEN 3 ELSE 4 END")


def _with_names(rows: list[dict]) -> list[dict]:
    for row in rows:
        if "country" in row:
            row["country_name"] = countries.name(row["country"])
        if "attacker_country" in row:
            row["attacker_country_name"] = countries.name(row["attacker_country"])
    return rows


def _kpis(conn: sqlite3.Connection, flt: Filters) -> dict:
    where, args = flt.incident_where()
    row = conn.execute(
        f"""SELECT COUNT(*) AS incidents,
                   SUM(i.victim_key IS NOT NULL) AS named,
                   COUNT(DISTINCT i.country) AS countries,
                   SUM(i.attack_type = 'ransomware') AS ransomware,
                   SUM(i.ai_involvement != 'none') AS ai,
                   SUM(i.ai_involvement = 'confirmed') AS ai_confirmed,
                   SUM(i.impact_level = 'critical') AS critical,
                   SUM(i.impact_level = 'high') AS high,
                   SUM(COALESCE(i.records_affected, i.people_affected, 0)) AS records,
                   COUNT(DISTINCT i.threat_actor) AS actors,
                   SUM(i.n_articles) AS articles
            FROM incidents i WHERE {where}""",
        args,
    ).fetchone()
    return {k: (v or 0) for k, v in dict(row).items()}


def overview(conn: sqlite3.Connection, flt: Filters) -> dict:
    corpus = conn.execute(
        "SELECT (SELECT COUNT(*) FROM incidents) AS incidents,"
        " (SELECT COUNT(*) FROM articles WHERE stream = 'attacks') AS attack_articles,"
        " (SELECT COUNT(*) FROM incident_extractions) AS read,"
        " (SELECT MAX(reported_at) FROM incidents) AS last"
    ).fetchone()
    return {"current": _kpis(conn, flt), "previous": _kpis(conn, flt.previous()),
            "corpus": dict(corpus)}


def _dimension_sql(dim: str) -> tuple[str, str]:
    """(select expression, join) for a breakdown or time-series dimension."""
    if dim in INCIDENT_MULTI:
        return "il.value", " JOIN incident_labels il ON il.incident_id = i.id AND il.facet = ?"
    if dim in INCIDENT_SINGLE:
        return f"i.{INCIDENT_SINGLE[dim]}", ""
    raise QueryError(f"unknown incident dimension {dim!r}")


def timeseries(conn: sqlite3.Connection, flt: Filters, dim: str) -> dict:
    """Incidents per bucket split by ``dim``; the top series kept, the rest folded."""
    where, args = flt.incident_where()
    bucket = flt.bucket_sql("i", "reported_at")
    if dim == "total":
        expr, join = "'incidents'", ""
    else:
        expr, join = _dimension_sql(dim)
        if join:
            args = [dim, *args]
    rows = _rows(
        conn,
        f"SELECT {bucket} AS bucket, COALESCE({expr}, 'unknown') AS value, COUNT(*) AS n"
        f" FROM incidents i{join} WHERE {where} GROUP BY 1, 2",
        args,
    )
    totals: dict[str, int] = {}
    for row in rows:
        totals[row["value"]] = totals.get(row["value"], 0) + row["n"]
    order = {"impact_level": IMPACT_LEVELS, "ai_involvement": AI_LEVELS}.get(dim)
    if order:
        keep = [v for v in order if v in totals]
    else:
        keep = sorted(totals, key=lambda v: -totals[v])[:TOP_SERIES]
    buckets = flt.buckets()
    index = {b: i for i, b in enumerate(buckets)}
    series = {name: [0] * len(buckets) for name in keep}
    other = [0] * len(buckets)
    for row in rows:
        i = index.get(row["bucket"])
        if i is None:
            continue
        if row["value"] in series:
            series[row["value"]][i] += row["n"]
        else:
            other[i] += row["n"]
    result = [{"name": n, "values": v, "total": totals[n]} for n, v in series.items()]
    if any(other):
        result.append({"name": "other", "values": other, "total": sum(other)})
    return {"buckets": buckets, "grain": flt.grain, "series": result,
            "stacks_overlap": dim in INCIDENT_MULTI}


def breakdown(conn: sqlite3.Connection, flt: Filters, facet: str, limit: int = 15) -> dict:
    """Incidents per value now and in the previous window."""
    expr, join = _dimension_sql(facet)

    def counts(window: Filters) -> dict[str, int]:
        where, args = window.incident_where()
        if join:
            args = [facet, *args]
        return {r["value"]: r["n"] for r in conn.execute(
            f"SELECT {expr} AS value, COUNT(*) AS n FROM incidents i{join}"
            f" WHERE {where} AND {expr} IS NOT NULL GROUP BY 1", args)}

    now = counts(flt)
    before = counts(flt.previous())
    values = sorted(now, key=lambda v: -now[v])[:limit]
    country_like = facet in ("country", "attacker_country", "countries")
    return {
        "facet": facet,
        "rows": [{"value": v, "label": countries.name(v) if country_like else None,
                  "n": now[v], "prev": before.get(v, 0), "delta": now[v] - before.get(v, 0)}
                 for v in values],
    }


def incidents(conn: sqlite3.Connection, flt: Filters, limit: int = 100, *,
              order: str = "recent") -> dict:
    where, args = flt.incident_where()
    sort = {
        "recent": "i.reported_at DESC",
        "impact": f"{_IMPACT_RANK}, COALESCE(i.records_affected, i.people_affected, 0) DESC,"
                  " i.reported_at DESC",
        "coverage": "i.n_sources DESC, i.n_articles DESC, i.reported_at DESC",
    }.get(order)
    if sort is None:
        raise QueryError("order must be recent, impact or coverage")
    rows = _rows(conn, f"SELECT {_LIST_COLUMNS} FROM incidents i WHERE {where}"
                       f" ORDER BY {sort} LIMIT ?", [*args, limit])
    return {"rows": _with_names(rows)}


def incident_detail(conn: sqlite3.Connection, incident_id: int) -> dict:
    row = conn.execute(f"SELECT {_LIST_COLUMNS}, i.victim_entity_id, i.actor_entity_id,"
                       " i.ai_evidence_article_id FROM incidents i WHERE i.id = ?",
                       (incident_id,)).fetchone()
    if row is None:
        raise QueryError(f"no incident {incident_id}")
    detail = _with_names([dict(row)])[0]
    detail["labels"] = _rows(
        conn, "SELECT facet, value FROM incident_labels WHERE incident_id = ?"
              " ORDER BY facet, value", (incident_id,))
    for label in detail["labels"]:
        if label["facet"] == "countries":
            label["label"] = countries.name(label["value"])
    detail["reports"] = _rows(
        conn,
        "SELECT a.id AS article_id, a.title, a.source_name, a.url_original AS url, a.event_at,"
        " a.stream, r.victim_name, r.attack_type, r.impact_level, r.ai_involvement,"
        " r.ai_description, r.ai_evidence, r.ai_evidence_verified, r.summary"
        " FROM incident_reports r JOIN articles a ON a.id = r.article_id"
        " WHERE r.incident_id = ? ORDER BY a.event_at", (incident_id,))
    return detail


def export(conn: sqlite3.Connection, flt: Filters) -> list[dict]:
    """Every incident matching the filters, all attributes, for download."""
    where, args = flt.incident_where()
    ids = {r[0] for r in conn.execute(f"SELECT i.id FROM incidents i WHERE {where}", args)}
    return [r for r in incident_rows(conn) if r["id"] in ids]


def health(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM incident_extractions WHERE status = 'incident') AS found,"
        " (SELECT COUNT(*) FROM incident_extractions WHERE status = 'none') AS none,"
        " (SELECT COUNT(*) FROM incident_extractions WHERE status = 'failed') AS failed,"
        " (SELECT started_at FROM runs WHERE kind = 'attacks' ORDER BY id DESC LIMIT 1)"
        "   AS last_sweep,"
        " (SELECT status FROM runs WHERE kind = 'attacks' ORDER BY id DESC LIMIT 1)"
        "   AS last_status"
    ).fetchone()
    return dict(row)
