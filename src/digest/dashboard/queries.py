"""Read-only queries behind the dashboard. Every function takes a Filters and a
read-only connection and returns plain JSON-able data."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

SEVERITIES = ("critical", "high", "medium", "low", "info")
MULTI_FACETS = ("attack_layers", "actions", "impacts", "sectors", "topics")
SINGLE_FACETS = ("domain", "article_type", "severity", "exploited")
TOP_SERIES = 7  # categorical slots before folding into "other"

# Incident filters the browser may send as ``inc=field:value``, to their column.
INCIDENT_SINGLE = {
    "country": "country", "continent": "continent", "attack_type": "attack_type",
    "sector": "sector", "victim_type": "victim_type", "initial_vector": "initial_vector",
    "impact_level": "impact_level", "actor": "threat_actor", "actor_type": "actor_type",
    "attacker_country": "attacker_country", "ai_involvement": "ai_involvement",
    "status": "status", "confirmation": "confirmation", "attribution": "attribution",
    "ransom_paid": "ransom_paid",
}
INCIDENT_MULTI = ("attack_types", "impacts", "data_types", "ai_roles", "countries")
INCIDENT_FIELDS = {**INCIDENT_SINGLE, **{m: m for m in INCIDENT_MULTI}, "victim": "id"}


class QueryError(ValueError):
    """Bad parameters from the browser."""


# --------------------------------------------------------------------------- #
# filters
# --------------------------------------------------------------------------- #


def _parse_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise QueryError(f"bad date {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()  # a bare date means local midnight
    return parsed.astimezone(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Filters:
    start: datetime
    end: datetime
    grain: str = "day"
    domain: list[str] = field(default_factory=list)
    severity: list[str] = field(default_factory=list)
    source: list[str] = field(default_factory=list)
    labels: list[tuple[str, str]] = field(default_factory=list)   # (facet, value)
    entity: list[int] = field(default_factory=list)
    exploited: bool = False
    stream: list[str] = field(default_factory=list)                # digest | attacks
    incident: list[tuple[str, str]] = field(default_factory=list)  # (field, value)

    @classmethod
    def from_params(cls, params: dict[str, list[str]]) -> Filters:
        def one(key: str, default: str | None = None) -> str | None:
            values = params.get(key)
            return values[0] if values and values[0] != "" else default

        def many(key: str) -> list[str]:
            out: list[str] = []
            for value in params.get(key, []):
                out.extend(v for v in value.split(",") if v)
            return out

        now = datetime.now(UTC)
        end = _parse_time(one("to")) if one("to") else now
        if one("from"):
            start = _parse_time(one("from"))
        else:
            days = one("days", "30")
            try:
                start = end - timedelta(days=float(days))
            except ValueError as exc:
                raise QueryError(f"bad days {days!r}") from exc
        if start >= end:
            raise QueryError("`from` must be before `to`")

        grain = one("grain", "auto")
        if grain == "auto":
            grain = "day" if (end - start) <= timedelta(days=62) else "week"
        if grain not in ("day", "week"):
            raise QueryError("grain must be day or week")

        labels: list[tuple[str, str]] = []
        for facet in MULTI_FACETS:
            labels.extend((facet, value) for value in many(facet))
        entity: list[int] = []
        for value in many("entity"):
            if not value.isdigit():
                raise QueryError("entity must be numeric ids")
            entity.append(int(value))
        streams = many("stream")
        if any(v not in ("digest", "attacks") for v in streams):
            raise QueryError("stream must be digest or attacks")
        incident: list[tuple[str, str]] = []
        for value in params.get("inc", []):
            name, _, wanted = value.partition(":")
            if name not in INCIDENT_FIELDS or not wanted:
                raise QueryError(f"bad incident filter {value!r}")
            incident.append((name, wanted))
        return cls(
            start=start,
            end=end,
            grain=grain,
            domain=many("domain"),
            severity=many("severity"),
            source=many("source"),
            labels=labels,
            entity=entity,
            exploited=one("exploited") in ("1", "yes", "true"),
            stream=streams,
            incident=incident,
        )

    def previous(self) -> Filters:
        """The same filters over the equal-length window just before this one."""
        span = self.end - self.start
        return Filters(self.start - span, self.start, self.grain, self.domain, self.severity,
                       self.source, self.labels, self.entity, self.exploited, self.stream,
                       self.incident)

    def where(self, alias: str = "f", *, time: bool = True) -> tuple[str, list]:
        """SQL predicate over ``article_facts`` (aliased ``alias``) and its params."""
        clauses: list[str] = []
        args: list = []
        if time:
            clauses.append(f"{alias}.event_at >= ? AND {alias}.event_at < ?")
            args += [_iso(self.start), _iso(self.end)]

        def any_of(column: str, values: list) -> None:
            if values:
                clauses.append(f"{alias}.{column} IN ({', '.join('?' for _ in values)})")
                args.extend(values)

        any_of("domain", self.domain)
        any_of("severity", self.severity)
        any_of("source_name", self.source)
        any_of("stream", self.stream)
        if self.exploited:
            clauses.append(f"{alias}.exploited = 'yes'")
        for facet, value in self.labels:
            clauses.append(
                f"EXISTS (SELECT 1 FROM article_labels l WHERE l.article_id = {alias}.article_id"
                " AND l.facet = ? AND l.value = ?)"
            )
            args += [facet, value]
        for entity_id in self.entity:
            clauses.append(
                "EXISTS (SELECT 1 FROM article_entities ae WHERE"
                f" ae.article_id = {alias}.article_id AND ae.entity_id = ?)"
            )
            args.append(entity_id)
        return (" AND ".join(clauses) or "1"), args

    def incident_where(self, alias: str = "i") -> tuple[str, list]:
        """SQL predicate over ``incidents`` (aliased ``alias``) and its params.

        Incidents are placed in time by when they were first reported. The
        article filters (domain, severity, layer, exploited) do not apply;
        source and entity do, through the incident's articles.
        """
        clauses = [f"{alias}.reported_at >= ? AND {alias}.reported_at < ?"]
        args: list = [_iso(self.start), _iso(self.end)]
        if self.source:
            marks = ", ".join("?" for _ in self.source)
            clauses.append(
                "EXISTS (SELECT 1 FROM incident_reports r JOIN articles a ON a.id = r.article_id"
                f" WHERE r.incident_id = {alias}.id AND a.source_name IN ({marks}))")
            args += self.source
        if self.stream:
            marks = ", ".join("?" for _ in self.stream)
            clauses.append(
                "EXISTS (SELECT 1 FROM incident_reports r JOIN articles a ON a.id = r.article_id"
                f" WHERE r.incident_id = {alias}.id AND a.stream IN ({marks}))")
            args += self.stream
        for entity_id in self.entity:
            clauses.append(
                f"({alias}.victim_entity_id = ? OR {alias}.actor_entity_id = ? OR EXISTS ("
                "SELECT 1 FROM incident_reports r JOIN article_entities ae"
                f" ON ae.article_id = r.article_id WHERE r.incident_id = {alias}.id"
                " AND ae.entity_id = ?))")
            args += [entity_id, entity_id, entity_id]
        for name, value in self.incident:
            if name in INCIDENT_MULTI:
                clauses.append(
                    "EXISTS (SELECT 1 FROM incident_labels il WHERE il.incident_id ="
                    f" {alias}.id AND il.facet = ? AND il.value = ?)")
                args += [name, value]
            elif name == "ai_involvement" and value == "any":
                clauses.append(f"{alias}.ai_involvement != 'none'")
            elif name == "victim":
                clauses.append(f"{alias}.id = ?")
                args.append(int(value) if value.isdigit() else -1)
            else:
                clauses.append(f"{alias}.{INCIDENT_FIELDS[name]} = ?")
                args.append(value)
        return " AND ".join(clauses), args

    def bucket_sql(self, alias: str = "f", column: str = "event_at") -> str:
        if self.grain == "week":
            # Monday of the local week.
            return f"date({alias}.{column}, 'localtime', '-6 days', 'weekday 1')"
        return f"date({alias}.{column}, 'localtime')"

    def buckets(self) -> list[str]:
        """Every bucket label in the window, so gaps render as zero."""
        local_start = self.start.astimezone().date()
        local_end = (self.end - timedelta(seconds=1)).astimezone().date()
        if self.grain == "week":
            local_start -= timedelta(days=local_start.weekday())
            step = timedelta(days=7)
        else:
            step = timedelta(days=1)
        out: list[str] = []
        day = local_start
        while day <= local_end:
            out.append(day.isoformat())
            day += step
        return out


def _rows(conn: sqlite3.Connection, sql: str, args: list | tuple = ()) -> list[dict]:
    return [dict(row) for row in conn.execute(sql, args)]


# --------------------------------------------------------------------------- #
# overview
# --------------------------------------------------------------------------- #


def _kpis(conn: sqlite3.Connection, flt: Filters) -> dict:
    where, args = flt.where()
    row = conn.execute(
        f"""SELECT COUNT(*) AS articles,
                   SUM(f.domain IS NOT NULL) AS classified,
                   SUM(f.domain = 'security') AS security,
                   SUM(f.severity = 'critical') AS critical,
                   SUM(f.severity = 'high') AS high,
                   SUM(f.exploited = 'yes') AS exploited,
                   COUNT(DISTINCT f.cluster_id) AS stories,
                   COUNT(DISTINCT f.source_name) AS sources
            FROM article_facts f WHERE {where}""",
        args,
    ).fetchone()
    kpis = {k: (v or 0) for k, v in dict(row).items()}
    entity_rows = conn.execute(
        f"""SELECT e.kind, COUNT(DISTINCT e.id) AS n FROM article_facts f
            JOIN article_entities ae ON ae.article_id = f.article_id
            JOIN entities e ON e.id = ae.entity_id
            WHERE {where} AND (e.kind = 'cve' OR (e.kind = 'org' AND ae.role = 'affected')
                               OR e.kind = 'threat_actor')
            GROUP BY e.kind""",
        args,
    ).fetchall()
    counts = {r["kind"]: r["n"] for r in entity_rows}
    kpis["cves"] = counts.get("cve", 0)
    kpis["affected_orgs"] = counts.get("org", 0)
    kpis["threat_actors"] = counts.get("threat_actor", 0)
    return kpis


def overview(conn: sqlite3.Connection, flt: Filters) -> dict:
    current = _kpis(conn, flt)
    previous = _kpis(conn, flt.previous())
    for kpis, window in ((current, flt), (previous, flt.previous())):
        where, args = window.incident_where()
        row = conn.execute(
            f"SELECT COUNT(*), SUM(i.ai_involvement != 'none') FROM incidents i WHERE {where}",
            args).fetchone()
        kpis["incidents"], kpis["ai_incidents"] = row[0] or 0, row[1] or 0
    totals = conn.execute(
        "SELECT COUNT(*) AS articles, (SELECT COUNT(*) FROM classifications) AS classified,"
        " (SELECT COUNT(*) FROM kev) AS kev, MIN(event_at) AS first, MAX(event_at) AS last"
        " FROM articles"
    ).fetchone()
    return {
        "current": current,
        "previous": previous,
        "window": {"from": _iso(flt.start), "to": _iso(flt.end), "grain": flt.grain},
        "corpus": dict(totals),
    }


# --------------------------------------------------------------------------- #
# trends and breakdowns
# --------------------------------------------------------------------------- #


def timeseries(conn: sqlite3.Connection, flt: Filters, dim: str) -> dict:
    """Counts per bucket split by ``dim``; the top series kept, the rest folded."""
    where, args = flt.where()
    bucket = flt.bucket_sql()
    if dim == "total":
        sql = (f"SELECT {bucket} AS bucket, 'articles' AS value, COUNT(*) AS n"
               f" FROM article_facts f WHERE {where} GROUP BY 1")
    elif dim in SINGLE_FACETS:
        sql = (f"SELECT {bucket} AS bucket, f.{dim} AS value, COUNT(*) AS n"
               f" FROM article_facts f WHERE {where} AND f.{dim} IS NOT NULL GROUP BY 1, 2")
    elif dim in MULTI_FACETS:
        sql = (f"SELECT {bucket} AS bucket, l.value AS value, COUNT(*) AS n"
               f" FROM article_facts f JOIN article_labels l ON l.article_id = f.article_id"
               f" AND l.facet = ? WHERE {where} GROUP BY 1, 2")
        args = [dim, *args]
    elif dim == "source":
        sql = (f"SELECT {bucket} AS bucket, f.source_name AS value, COUNT(*) AS n"
               f" FROM article_facts f WHERE {where} GROUP BY 1, 2")
    else:
        raise QueryError(f"unknown dimension {dim!r}")

    rows = _rows(conn, sql, args)
    totals: dict[str, int] = {}
    for row in rows:
        totals[row["value"]] = totals.get(row["value"], 0) + row["n"]

    if dim == "severity":
        keep = [s for s in SEVERITIES if s in totals]
    else:
        keep = sorted(totals, key=lambda v: -totals[v])[:TOP_SERIES]
    buckets = flt.buckets()
    index = {b: i for i, b in enumerate(buckets)}
    series: dict[str, list[int]] = {name: [0] * len(buckets) for name in keep}
    other = [0] * len(buckets)
    for row in rows:
        i = index.get(row["bucket"])
        if i is None:
            continue
        if row["value"] in series:
            series[row["value"]][i] += row["n"]
        else:
            other[i] += row["n"]
    result = [{"name": name, "values": values, "total": totals[name]}
              for name, values in series.items()]
    if any(other):
        result.append({"name": "other", "values": other, "total": sum(other)})
    return {"buckets": buckets, "grain": flt.grain, "series": result,
            "stacks_overlap": dim in MULTI_FACETS}


def breakdown(conn: sqlite3.Connection, flt: Filters, facet: str, limit: int = 15) -> dict:
    """Counts per value now and in the previous window — the movers view."""

    def counts(window: Filters) -> dict[str, int]:
        where, args = window.where()
        if facet in MULTI_FACETS:
            sql = (f"SELECT l.value AS value, COUNT(*) AS n FROM article_facts f"
                   f" JOIN article_labels l ON l.article_id = f.article_id AND l.facet = ?"
                   f" WHERE {where} GROUP BY 1")
            args = [facet, *args]
        elif facet in SINGLE_FACETS:
            sql = (f"SELECT f.{facet} AS value, COUNT(*) AS n FROM article_facts f"
                   f" WHERE {where} AND f.{facet} IS NOT NULL GROUP BY 1")
        elif facet == "source":
            sql = (f"SELECT f.source_name AS value, COUNT(*) AS n FROM article_facts f"
                   f" WHERE {where} GROUP BY 1")
        else:
            raise QueryError(f"unknown facet {facet!r}")
        return {r["value"]: r["n"] for r in conn.execute(sql, args)}

    now = counts(flt)
    before = counts(flt.previous())
    values = sorted(now, key=lambda v: -now[v])[:limit]
    return {
        "facet": facet,
        "rows": [{"value": v, "n": now[v], "prev": before.get(v, 0),
                  "delta": now[v] - before.get(v, 0)} for v in values],
    }


def heatmap(conn: sqlite3.Connection, flt: Filters,
            rows_facet: str = "attack_layers", cols_facet: str = "actions") -> dict:
    if rows_facet not in MULTI_FACETS or cols_facet not in MULTI_FACETS:
        raise QueryError("heatmap facets must be multi-valued facets")
    where, args = flt.where()
    data = _rows(
        conn,
        f"""SELECT r.value AS row, c.value AS col, COUNT(*) AS n FROM article_facts f
            JOIN article_labels r ON r.article_id = f.article_id AND r.facet = ?
            JOIN article_labels c ON c.article_id = f.article_id AND c.facet = ?
            WHERE {where} GROUP BY 1, 2""",
        [rows_facet, cols_facet, *args],
    )
    row_totals: dict[str, int] = {}
    col_totals: dict[str, int] = {}
    for d in data:
        row_totals[d["row"]] = row_totals.get(d["row"], 0) + d["n"]
        col_totals[d["col"]] = col_totals.get(d["col"], 0) + d["n"]
    return {
        "rows": sorted(row_totals, key=lambda v: -row_totals[v]),
        "cols": sorted(col_totals, key=lambda v: -col_totals[v]),
        "cells": data,
    }


# --------------------------------------------------------------------------- #
# entities, threats, CVEs
# --------------------------------------------------------------------------- #

_SEVERITY_RANK = (
    "MAX(CASE f.severity WHEN 'critical' THEN 4 WHEN 'high' THEN 3 WHEN 'medium' THEN 2"
    " WHEN 'low' THEN 1 WHEN 'info' THEN 0 END)"
)
_SEVERITY_NAMES = ("info", "low", "medium", "high", "critical")


def _severity_name(rank: int | None) -> str | None:
    """None when no article in the group is classified yet (not 'info')."""
    return None if rank is None else _SEVERITY_NAMES[rank]


def entities(conn: sqlite3.Connection, flt: Filters, kind: str, role: str | None = None,
             limit: int = 25) -> dict:
    if kind not in ("org", "product", "threat_actor", "malware", "cve", "region"):
        raise QueryError(f"unknown entity kind {kind!r}")
    where, args = flt.where()
    role_sql = ""
    if role:
        role_sql = " AND ae.role = ?"
        args = [*args, role]
    rows = _rows(
        conn,
        f"""SELECT e.id, e.name, COUNT(DISTINCT f.article_id) AS articles,
                   COUNT(DISTINCT f.cluster_id) AS stories,
                   SUM(f.severity IN ('critical', 'high')) AS severe,
                   SUM(f.exploited = 'yes') AS exploited,
                   {_SEVERITY_RANK} AS worst,
                   MAX(f.event_at) AS last_seen,
                   GROUP_CONCAT(DISTINCT ae.role) AS roles
            FROM article_facts f
            JOIN article_entities ae ON ae.article_id = f.article_id
            JOIN entities e ON e.id = ae.entity_id AND e.kind = ?
            WHERE {where}{role_sql}
            GROUP BY e.id ORDER BY stories DESC, articles DESC LIMIT ?""",
        [kind, *args, limit],
    )
    for row in rows:
        row["worst"] = _severity_name(row["worst"])
    return {"kind": kind, "role": role, "rows": rows}


def cves(conn: sqlite3.Connection, flt: Filters, limit: int = 50) -> dict:
    where, args = flt.where()
    rows = _rows(
        conn,
        f"""SELECT e.id, e.name AS cve, COUNT(DISTINCT f.article_id) AS articles,
                   COUNT(DISTINCT f.source_name) AS sources,
                   MIN(f.event_at) AS first_seen, MAX(f.event_at) AS last_seen,
                   MAX(f.cvss) AS cvss, {_SEVERITY_RANK} AS worst,
                   k.cve_id IS NOT NULL AS in_kev, k.vendor, k.product, k.name AS kev_name,
                   k.date_added, k.ransomware
            FROM article_facts f
            JOIN article_entities ae ON ae.article_id = f.article_id
            JOIN entities e ON e.id = ae.entity_id AND e.kind = 'cve'
            LEFT JOIN kev k ON k.cve_id = e.name
            WHERE {where}
            GROUP BY e.id ORDER BY in_kev DESC, articles DESC, last_seen DESC LIMIT ?""",
        [*args, limit],
    )
    for row in rows:
        row["worst"] = _severity_name(row["worst"])
    return {"rows": rows}


# --------------------------------------------------------------------------- #
# article lists
# --------------------------------------------------------------------------- #

_ARTICLE_COLUMNS = """f.article_id AS id, f.title, f.url, f.source_name, f.event_at,
    f.domain, f.article_type, f.severity, f.exploited, f.in_kev, f.cvss, f.cluster_id,
    (SELECT COUNT(*) FROM article_clusters c2 WHERE c2.cluster_id = f.cluster_id) AS cluster_size,
    (SELECT COUNT(*) FROM sightings s WHERE s.article_id = f.article_id) AS sightings,
    (SELECT GROUP_CONCAT(e.name, ', ') FROM article_entities ae JOIN entities e
        ON e.id = ae.entity_id WHERE ae.article_id = f.article_id AND e.kind = 'cve') AS cves,
    (SELECT GROUP_CONCAT(e.name, ', ') FROM article_entities ae JOIN entities e
        ON e.id = ae.entity_id WHERE ae.article_id = f.article_id AND e.kind = 'org'
        AND ae.role = 'affected') AS affected"""


def critical_feed(conn: sqlite3.Connection, flt: Filters, limit: int = 100) -> dict:
    where, args = flt.where()
    rows = _rows(
        conn,
        f"""SELECT {_ARTICLE_COLUMNS} FROM article_facts f
            WHERE {where} AND (f.severity IN ('critical', 'high') OR f.exploited = 'yes')
            ORDER BY CASE f.severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 ELSE 2 END,
                     f.event_at DESC LIMIT ?""",
        [*args, limit],
    )
    return {"rows": rows}


def articles(conn: sqlite3.Connection, flt: Filters, limit: int = 100) -> dict:
    where, args = flt.where()
    rows = _rows(
        conn,
        f"SELECT {_ARTICLE_COLUMNS} FROM article_facts f WHERE {where}"
        " ORDER BY f.event_at DESC LIMIT ?",
        [*args, limit],
    )
    return {"rows": rows}


def stories(conn: sqlite3.Connection, flt: Filters, limit: int = 30) -> dict:
    """The most widely covered stories: clusters with members in the window."""
    where, args = flt.where()
    rows = _rows(
        conn,
        f"""SELECT f.cluster_id AS id,
                   COUNT(*) AS articles,
                   COUNT(DISTINCT f.source_name) AS sources,
                   (SELECT COUNT(*) FROM sightings s JOIN article_clusters c3
                      ON c3.article_id = s.article_id WHERE c3.cluster_id = f.cluster_id)
                      AS sightings,
                   MIN(f.event_at) AS first_seen, MAX(f.event_at) AS last_seen,
                   {_SEVERITY_RANK} AS worst,
                   MAX(f.exploited = 'yes') AS exploited,
                   r.title AS title, r.url_original AS url
            FROM article_facts f
            JOIN articles r ON r.id = (
                -- Label the story with its most central member: the one that
                -- matched the cluster most strongly. The first article often
                -- has a vague headline ("Now It Can Be Told").
                SELECT c4.article_id FROM article_clusters c4
                WHERE c4.cluster_id = f.cluster_id
                ORDER BY COALESCE(c4.similarity, 0) DESC, c4.article_id LIMIT 1)
            WHERE {where} AND f.cluster_id IS NOT NULL
            GROUP BY f.cluster_id HAVING COUNT(*) >= 2
            ORDER BY sources DESC, articles DESC, worst DESC LIMIT ?""",
        [*args, limit],
    )
    for row in rows:
        row["worst"] = _severity_name(row["worst"])
    return {"rows": rows}


def article_detail(conn: sqlite3.Connection, article_id: int) -> dict:
    row = conn.execute(
        f"SELECT {_ARTICLE_COLUMNS}, a.author, a.fetched_at, substr(a.extracted_text, 1, 1500)"
        " AS excerpt FROM article_facts f JOIN articles a ON a.id = f.article_id"
        " WHERE f.article_id = ?",
        (article_id,),
    ).fetchone()
    if row is None:
        raise QueryError(f"no article {article_id}")
    detail = dict(row)
    detail["labels"] = _rows(
        conn, "SELECT facet, value FROM article_labels WHERE article_id = ? ORDER BY facet",
        (article_id,))
    detail["entities"] = _rows(
        conn,
        "SELECT e.id, e.kind, e.name, ae.role FROM article_entities ae"
        " JOIN entities e ON e.id = ae.entity_id WHERE ae.article_id = ? ORDER BY e.kind",
        (article_id,))
    summary = conn.execute(
        "SELECT text FROM summaries WHERE article_id = ? ORDER BY id DESC LIMIT 1",
        (article_id,)).fetchone()
    detail["summary"] = summary["text"] if summary else None
    score = conn.execute(
        "SELECT final_score, llm_reason, kept FROM scores WHERE article_id = ?"
        " ORDER BY id DESC LIMIT 1", (article_id,)).fetchone()
    detail["score"] = dict(score) if score else None
    detail["seen_in"] = _rows(
        conn,
        "SELECT source_name, url_original, outcome, times_seen, first_seen_at FROM sightings"
        " WHERE article_id = ? ORDER BY first_seen_at", (article_id,))
    detail["cluster"] = _rows(
        conn,
        "SELECT a.id, a.title, a.source_name, a.url_original AS url, a.event_at, c.similarity"
        " FROM article_clusters c JOIN articles a ON a.id = c.article_id"
        " WHERE c.cluster_id = ? AND a.id != ? ORDER BY a.event_at LIMIT 30",
        (detail["cluster_id"], article_id)) if detail["cluster_id"] else []
    return detail


# --------------------------------------------------------------------------- #
# search
# --------------------------------------------------------------------------- #

_FTS_TOKEN = re.compile(r"[\w\-\.]+", re.UNICODE)


def fts_query(text: str) -> str:
    """User text to a safe FTS5 query: every word quoted, all required."""
    tokens = _FTS_TOKEN.findall(text)
    if not tokens:
        raise QueryError("empty search")
    return " ".join('"' + t.replace('"', "") + '"' for t in tokens[:12])


def keyword_search(conn: sqlite3.Connection, flt: Filters, text: str, limit: int = 50) -> dict:
    where, args = flt.where()
    rows = _rows(
        conn,
        f"""SELECT {_ARTICLE_COLUMNS}, bm25(articles_fts, 4.0, 1.0) AS rank
            FROM articles_fts JOIN article_facts f ON f.article_id = articles_fts.rowid
            WHERE articles_fts MATCH ? AND {where}
            ORDER BY rank LIMIT ?""",
        [fts_query(text), *args, limit],
    )
    return {"rows": rows}


def rows_for_ids(conn: sqlite3.Connection, flt: Filters, ranked: list[tuple[int, float]],
                 limit: int = 50) -> dict:
    """Article rows for vector hits, in rank order, after applying the filters."""
    if not ranked:
        return {"rows": []}
    where, args = flt.where()
    ids = [aid for aid, _ in ranked]
    marks = ", ".join("?" for _ in ids)
    found = {
        row["id"]: row
        for row in _rows(
            conn,
            f"SELECT {_ARTICLE_COLUMNS} FROM article_facts f WHERE f.article_id IN ({marks})"
            f" AND {where}",
            [*ids, *args],
        )
    }
    rows = []
    for aid, sim in ranked:
        if aid in found:
            rows.append({**found[aid], "similarity": round(sim, 3)})
        if len(rows) >= limit:
            break
    return {"rows": rows}


# --------------------------------------------------------------------------- #
# pipeline health
# --------------------------------------------------------------------------- #


def health(conn: sqlite3.Connection, flt: Filters) -> dict:
    start, end = _iso(flt.start), _iso(flt.end)
    runs = _rows(
        conn,
        """SELECT id, kind, started_at, ended_at, status, n_fetched, n_new, n_selected,
                  n_summarized, enrich_status, enrich_summary,
                  CAST((julianday(ended_at) - julianday(started_at)) * 86400 AS INTEGER)
                    AS seconds
           FROM runs WHERE julianday(started_at) >= julianday(?)
             AND julianday(started_at) < julianday(?)
           ORDER BY id DESC LIMIT 120""",
        (start, end),
    )
    sources = _rows(
        conn,
        """SELECT sf.source_name AS source, COUNT(*) AS fetches,
                  SUM(sf.status = 'failed') AS failures, SUM(sf.n_items) AS items,
                  (SELECT COUNT(*) FROM articles a WHERE a.source_name = sf.source_name
                     AND a.event_at >= ? AND a.event_at < ?) AS stored,
                  (SELECT error FROM source_fetches s2 WHERE s2.source_name = sf.source_name
                     AND s2.status = 'failed' ORDER BY s2.id DESC LIMIT 1) AS last_error
           FROM source_fetches sf JOIN runs r ON r.id = sf.run_id
           WHERE julianday(r.started_at) >= julianday(?) AND julianday(r.started_at) < julianday(?)
           GROUP BY sf.source_name ORDER BY stored DESC""",
        (start, end, start, end),
    )
    outcomes = _rows(
        conn,
        "SELECT outcome, COUNT(*) AS n, SUM(times_seen) AS seen FROM sightings"
        " WHERE last_seen_at >= ? GROUP BY outcome ORDER BY n DESC",
        (flt.start.astimezone().isoformat(timespec="seconds"),),
    )
    kev = conn.execute(
        "SELECT attempted_at, status, n_entries, catalog_version, error FROM kev_refreshes"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()
    last_ok = conn.execute(
        "SELECT attempted_at FROM kev_refreshes WHERE status = 'ok' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    backlog = conn.execute(
        "SELECT COUNT(*) FROM articles a LEFT JOIN classifications c ON c.article_id = a.id"
        " WHERE c.article_id IS NULL"
    ).fetchone()[0]
    return {
        "runs": runs,
        "sources": sources,
        "sightings": outcomes,
        "kev": dict(kev) if kev else None,
        "kev_last_ok": last_ok[0] if last_ok else None,
        "unclassified": backlog,
    }


# --------------------------------------------------------------------------- #
# options for the filter bar
# --------------------------------------------------------------------------- #


def options(conn: sqlite3.Connection, taxonomy) -> dict:
    facets = {}
    if taxonomy is not None:
        for facet in taxonomy.facets.values():
            facets[facet.name] = [{"value": v, "description": d}
                                  for v, d in facet.values.items()]
    sources = [r[0] for r in conn.execute(
        "SELECT DISTINCT source_name FROM articles ORDER BY source_name")]
    from ..attacks import countries, schema

    attack_vocab = {
        "attack_type": schema.ATTACK_TYPES, "sector": schema.SECTORS,
        "victim_type": schema.VICTIM_TYPES, "initial_vector": schema.INITIAL_VECTORS,
        "impact_level": schema.IMPACT_LEVELS, "ai_involvement": schema.AI_INVOLVEMENT,
        "ai_roles": schema.AI_ROLES, "impacts": schema.IMPACTS, "data_types": schema.DATA_TYPES,
    }
    attacks = {name: [{"value": v, "description": d} for v, d in vocab.items()]
               for name, vocab in attack_vocab.items()}
    seen = {r[0] for r in conn.execute("SELECT DISTINCT country FROM incidents")}
    attacks["country"] = sorted(
        ({"value": code, "description": countries.name(code)} for code in seen
         if countries.name(code)),
        key=lambda item: item["description"],
    )
    return {"facets": facets, "sources": sources, "attacks": attacks}


def entity_lookup(conn: sqlite3.Connection, text: str, limit: int = 15) -> dict:
    return {"rows": _rows(
        conn,
        "SELECT e.id, e.kind, e.name, COUNT(ae.article_id) AS articles FROM entities e"
        " LEFT JOIN article_entities ae ON ae.entity_id = e.id"
        " WHERE e.name LIKE ? GROUP BY e.id ORDER BY articles DESC LIMIT ?",
        (f"%{text}%", limit),
    )}


# --------------------------------------------------------------------------- #
# SQL console
# --------------------------------------------------------------------------- #

MAX_SQL_ROWS = 1000
SQL_TIMEOUT_SECONDS = 5.0


def run_sql(conn: sqlite3.Connection, sql: str) -> dict:
    """Run one read-only statement with a row cap and a time limit."""
    import time

    statement = sql.strip().rstrip(";").strip()
    if not statement:
        raise QueryError("empty query")
    if not re.match(r"(?is)^\s*(select|with|explain|pragma\s+table_info)\b", statement):
        raise QueryError("only SELECT / WITH / EXPLAIN queries are allowed")
    deadline = time.monotonic() + SQL_TIMEOUT_SECONDS
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
    try:
        cursor = conn.execute(statement)
        columns = [d[0] for d in cursor.description or []]
        rows = cursor.fetchmany(MAX_SQL_ROWS + 1)
    except sqlite3.Error as exc:
        raise QueryError(str(exc)) from exc
    finally:
        conn.set_progress_handler(None, 0)
    truncated = len(rows) > MAX_SQL_ROWS
    return {
        "columns": columns,
        "rows": [[_jsonable(v) for v in row] for row in rows[:MAX_SQL_ROWS]],
        "truncated": truncated,
    }


def _jsonable(value):
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    return value
