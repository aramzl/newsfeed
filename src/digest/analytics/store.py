"""Persistence for classifications, labels and entities."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from ..classify import Classification
from ..db import transaction
from ..taxonomy import Taxonomy, entity_key


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _entity_id(conn: sqlite3.Connection, kind: str, key: str, name: str) -> int | None:
    if not key:
        return None
    row = conn.execute(
        "INSERT INTO entities (kind, key, name) VALUES (?, ?, ?)"
        " ON CONFLICT (kind, key) DO UPDATE SET name = entities.name"
        " RETURNING id",
        (kind, key, name),
    ).fetchone()
    return int(row[0])


def store_classification(
    conn: sqlite3.Connection,
    article_id: int,
    classification: Classification,
    taxonomy: Taxonomy,
    *,
    model: str,
    headline_only: bool,
) -> None:
    """Replace whatever was stored for ``article_id`` with ``classification``."""
    single = classification.single
    with transaction(conn):
        conn.execute("DELETE FROM article_labels WHERE article_id = ?", (article_id,))
        conn.execute("DELETE FROM article_entities WHERE article_id = ?", (article_id,))
        conn.execute(
            "INSERT INTO classifications (article_id, taxonomy_version, model, domain,"
            " article_type, severity, exploited, patch_available, cvss, headline_only, raw,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (article_id) DO UPDATE SET"
            "   taxonomy_version = excluded.taxonomy_version, model = excluded.model,"
            "   domain = excluded.domain, article_type = excluded.article_type,"
            "   severity = excluded.severity, exploited = excluded.exploited,"
            "   patch_available = excluded.patch_available, cvss = excluded.cvss,"
            "   headline_only = excluded.headline_only, raw = excluded.raw,"
            "   created_at = excluded.created_at",
            (
                article_id,
                taxonomy.version,
                model,
                single["domain"],
                single["article_type"],
                single["severity"],
                single["exploited_in_wild"],
                single["patch_available"],
                classification.cvss,
                int(headline_only),
                json.dumps(classification.raw, ensure_ascii=False),
                _now(),
            ),
        )

        labels = [(facet, value) for facet, values in classification.multi.items()
                  for value in values]
        labels += [("topics", topic) for topic in classification.topics]
        conn.executemany(
            "INSERT OR IGNORE INTO article_labels (article_id, facet, value) VALUES (?, ?, ?)",
            [(article_id, facet, value) for facet, value in labels],
        )

        links: list[tuple[int, str]] = []
        for name, role in classification.organizations:
            key, display = taxonomy.canonical_name(name)
            links.append((_entity_id(conn, "org", key, display), role))
        for name in classification.products:
            links.append((_entity_id(conn, "product", entity_key(name), name), ""))
        for name, actor_type in classification.threat_actors:
            links.append((_entity_id(conn, "threat_actor", entity_key(name), name), actor_type))
        for name in classification.malware:
            links.append((_entity_id(conn, "malware", entity_key(name), name), ""))
        for name in classification.regions:
            links.append((_entity_id(conn, "region", entity_key(name), name), ""))
        for cve in classification.cves:
            links.append((_entity_id(conn, "cve", cve.lower(), cve), ""))

        conn.executemany(
            "INSERT OR IGNORE INTO article_entities (article_id, entity_id, role)"
            " VALUES (?, ?, ?)",
            [(article_id, entity_id, role) for entity_id, role in links if entity_id],
        )


def articles_to_classify(
    conn: sqlite3.Connection,
    *,
    taxonomy_version: int,
    article_ids: list[int] | None = None,
    backlog: int | None = None,
    reclassify: bool = False,
) -> list[sqlite3.Row]:
    """The articles from ``article_ids`` plus up to ``backlog`` older ones, newest first.

    ``backlog=None`` means every unclassified article. With ``reclassify``,
    articles classified under an older taxonomy version count as unclassified.
    """
    stale = "c.article_id IS NULL"
    if reclassify:
        stale = f"(c.article_id IS NULL OR c.taxonomy_version < {int(taxonomy_version)})"
    rows: list[sqlite3.Row] = []
    seen: set[int] = set()

    if article_ids:
        marks = ", ".join("?" for _ in article_ids)
        for row in conn.execute(
            "SELECT a.id, a.title, a.source_name, a.extracted_text FROM articles a"
            f" LEFT JOIN classifications c ON c.article_id = a.id"
            f" WHERE a.id IN ({marks}) AND {stale} ORDER BY a.id DESC",
            article_ids,
        ):
            rows.append(row)
            seen.add(row["id"])

    if backlog is None or backlog > 0:
        added = 0
        for row in conn.execute(
            "SELECT a.id, a.title, a.source_name, a.extracted_text FROM articles a"
            " LEFT JOIN classifications c ON c.article_id = a.id"
            f" WHERE {stale} ORDER BY a.event_at DESC, a.id DESC"
        ):
            if row["id"] in seen:
                continue
            rows.append(row)
            seen.add(row["id"])
            added += 1
            if backlog is not None and added >= backlog:
                break
    return rows
