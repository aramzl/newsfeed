"""SQLite access: connection, migrations, and the queries the pipeline needs."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


class MigrationError(Exception):
    """Raised when the migrations directory is unusable."""


def connect(path: Path) -> sqlite3.Connection:
    """Open the database, creating parent directories as needed."""
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Commit on success, roll back on any exception."""
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    conn.commit()


def _applied_versions(conn: sqlite3.Connection) -> set[int]:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "  version INTEGER PRIMARY KEY,"
        "  applied_at TEXT NOT NULL"
        ")"
    )
    conn.commit()
    return {row["version"] for row in conn.execute("SELECT version FROM schema_migrations")}


def _discover_migrations(directory: Path) -> list[tuple[int, Path]]:
    if not directory.is_dir():
        raise MigrationError(f"{directory}: migrations directory not found")
    found: list[tuple[int, Path]] = []
    for path in sorted(directory.glob("*.sql")):
        prefix = path.name.split("_", 1)[0]
        if not prefix.isdigit():
            raise MigrationError(f"{path.name}: migration files must start with a number")
        found.append((int(prefix), path))
    if not found:
        raise MigrationError(f"{directory}: no .sql migrations found")
    return found


def migrate(conn: sqlite3.Connection, directory: Path = MIGRATIONS_DIR) -> list[int]:
    """Apply any numbered migrations not yet recorded. Returns versions applied."""
    applied = _applied_versions(conn)
    newly_applied: list[int] = []
    for version, path in _discover_migrations(directory):
        if version in applied:
            continue
        log.info("Applying migration %s", path.name)
        with transaction(conn):
            conn.executescript(path.read_text())
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (version, _now()),
            )
        newly_applied.append(version)
    return newly_applied


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# sources
# --------------------------------------------------------------------------- #


def upsert_sources(conn: sqlite3.Connection, sources: Sequence) -> None:
    """Mirror the configured sources into the DB so stored rows have a referent."""
    with transaction(conn):
        for source in sources:
            conn.execute(
                "INSERT INTO sources (name, type, url, tags, enabled, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (name) DO UPDATE SET"
                "   type = excluded.type,"
                "   url = excluded.url,"
                "   tags = excluded.tags,"
                "   enabled = excluded.enabled",
                (
                    source.name,
                    source.type,
                    source.url,
                    ",".join(source.tags),
                    int(source.enabled),
                    _now(),
                ),
            )


# --------------------------------------------------------------------------- #
# runs
# --------------------------------------------------------------------------- #


def start_run(conn: sqlite3.Connection, kind: str = "digest") -> int:
    with transaction(conn):
        cursor = conn.execute(
            "INSERT INTO runs (started_at, status, kind) VALUES (?, 'running', ?)",
            (_now(), kind),
        )
    return int(cursor.lastrowid)


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    status: str,
    counts,
    error_summary: str | None = None,
    timings: str | None = None,
) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE runs SET ended_at = ?, status = ?, n_fetched = ?, n_new = ?,"
            " n_selected = ?, n_summarized = ?, error_summary = ?, timings = ? WHERE id = ?",
            (
                _now(),
                status,
                counts.fetched,
                counts.new,
                counts.selected,
                counts.summarized,
                error_summary,
                timings,
                run_id,
            ),
        )


def record_source_fetch(
    conn: sqlite3.Connection,
    run_id: int,
    source_name: str,
    *,
    status: str,
    n_items: int,
    error: str | None,
) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO source_fetches (run_id, source_name, status, n_items, error)"
            " VALUES (?, ?, ?, ?, ?)",
            (run_id, source_name, status, n_items, error),
        )


def recent_runs(conn: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    return list(
        conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))
    )


def failed_sources_for_run(conn: sqlite3.Connection, run_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT source_name, error FROM source_fetches"
            " WHERE run_id = ? AND status = 'failed' ORDER BY source_name",
            (run_id,),
        )
    )


# --------------------------------------------------------------------------- #
# articles
# --------------------------------------------------------------------------- #


def known_urls(conn: sqlite3.Connection) -> set[str]:
    return {row["url_normalized"] for row in conn.execute("SELECT url_normalized FROM articles")}


def known_title_fingerprints(conn: sqlite3.Connection, since: str | None = None) -> set[str]:
    if since is None:
        rows = conn.execute("SELECT title_fingerprint FROM articles")
    else:
        rows = conn.execute(
            "SELECT title_fingerprint FROM articles WHERE fetched_at >= ?", (since,)
        )
    return {row["title_fingerprint"] for row in rows}


# Mirrors the backfill in migrations/003_analytics.sql.
EVENT_AT_SQL = (
    "CASE WHEN published_at IS NULL"
    " OR strftime('%Y-%m-%dT%H:%M:%SZ', published_at) IS NULL"
    " OR julianday(published_at) > julianday(fetched_at)"
    " THEN strftime('%Y-%m-%dT%H:%M:%SZ', fetched_at)"
    " ELSE strftime('%Y-%m-%dT%H:%M:%SZ', published_at) END"
)


def insert_article(
    conn: sqlite3.Connection,
    *,
    url_normalized: str,
    url_original: str,
    title: str,
    title_fingerprint: str,
    source_name: str,
    author: str | None,
    published_at: datetime | None,
    extracted_text: str,
    content_hash: str,
    stream: str = "digest",
) -> int:
    with transaction(conn):
        cursor = conn.execute(
            "INSERT INTO articles (url_normalized, url_original, title, title_fingerprint,"
            " source_name, author, published_at, fetched_at, extracted_text, content_hash,"
            " stream) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                url_normalized,
                url_original,
                title,
                title_fingerprint,
                source_name,
                author,
                published_at.isoformat() if published_at else None,
                _now(),
                extracted_text,
                content_hash,
                stream,
            ),
        )
        article_id = int(cursor.lastrowid)
        conn.execute(f"UPDATE articles SET event_at = {EVENT_AT_SQL} WHERE id = ?", (article_id,))
    return article_id


def article_by_id(conn: sqlite3.Connection, article_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()


# --------------------------------------------------------------------------- #
# embeddings
# --------------------------------------------------------------------------- #


def store_embedding(
    conn: sqlite3.Connection,
    article_id: int,
    model: str,
    vector: bytes,
    dim: int,
    *,
    prefix: str | None = None,
) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO embeddings (article_id, model, dim, vector, created_at, prefix)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (article_id) DO UPDATE SET"
            "   model = excluded.model, dim = excluded.dim, vector = excluded.vector,"
            "   created_at = excluded.created_at, prefix = excluded.prefix",
            (article_id, model, dim, vector, _now(), prefix),
        )


def rated_embeddings(conn: sqlite3.Connection, model: str) -> list[sqlite3.Row]:
    """Embeddings of every article that carries feedback, with its latest rating."""
    return list(
        conn.execute(
            "SELECT e.article_id, e.vector, e.dim, f.rating FROM embeddings e"
            " JOIN ("
            "   SELECT article_id, rating, MAX(id) AS latest FROM feedback GROUP BY article_id"
            " ) f ON f.article_id = e.article_id"
            " WHERE e.model = ?",
            (model,),
        )
    )


# --------------------------------------------------------------------------- #
# scores, summaries, digest items
# --------------------------------------------------------------------------- #


def insert_score(
    conn: sqlite3.Connection,
    run_id: int,
    article_id: int,
    *,
    llm_score: float | None,
    llm_reason: str | None,
    learned_score: float | None,
    final_score: float,
    kept: bool,
    drop_reason: str | None,
) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO scores (run_id, article_id, llm_score, llm_reason, learned_score,"
            " final_score, kept, drop_reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                article_id,
                llm_score,
                llm_reason,
                learned_score,
                final_score,
                int(kept),
                drop_reason,
                _now(),
            ),
        )


def insert_summary(
    conn: sqlite3.Connection, run_id: int, article_id: int, text: str, model: str
) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO summaries (run_id, article_id, text, model, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (run_id, article_id, text, model, _now()),
        )


def insert_digest_item(
    conn: sqlite3.Connection, short_id: str, run_id: int, article_id: int, position: int
) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO digest_items (short_id, run_id, article_id, position)"
            " VALUES (?, ?, ?, ?)",
            (short_id, run_id, article_id, position),
        )


def existing_short_ids(conn: sqlite3.Connection) -> set[str]:
    return {row["short_id"] for row in conn.execute("SELECT short_id FROM digest_items")}


def digest_items_for_run(conn: sqlite3.Connection, run_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT d.short_id, d.position, a.*, s.text AS summary,"
            "       sc.final_score, sc.llm_reason"
            " FROM digest_items d"
            " JOIN articles a ON a.id = d.article_id"
            " LEFT JOIN summaries s ON s.article_id = d.article_id AND s.run_id = d.run_id"
            " LEFT JOIN scores sc ON sc.article_id = d.article_id AND sc.run_id = d.run_id"
            " WHERE d.run_id = ? ORDER BY d.position",
            (run_id,),
        )
    )


def last_run_with_digest(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT MAX(run_id) AS run_id FROM digest_items").fetchone()
    return int(row["run_id"]) if row and row["run_id"] is not None else None


def run_id_for_date(conn: sqlite3.Connection, date_prefix: str) -> int | None:
    row = conn.execute(
        "SELECT MAX(d.run_id) AS run_id FROM digest_items d"
        " JOIN runs r ON r.id = d.run_id WHERE r.started_at LIKE ?",
        (f"{date_prefix}%",),
    ).fetchone()
    return int(row["run_id"]) if row and row["run_id"] is not None else None


def article_id_for_short_id(conn: sqlite3.Connection, short_id: str) -> int | None:
    row = conn.execute(
        "SELECT article_id FROM digest_items WHERE short_id = ?", (short_id,)
    ).fetchone()
    return int(row["article_id"]) if row else None


# --------------------------------------------------------------------------- #
# feedback
# --------------------------------------------------------------------------- #


def insert_feedback(
    conn: sqlite3.Connection,
    article_id: int,
    rating: str,
    *,
    origin: str = "cli",
    note: str | None = None,
) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO feedback (article_id, rating, origin, note, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (article_id, rating, origin, note, _now()),
        )


def feedback_count(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(DISTINCT article_id) AS n FROM feedback").fetchone()
    return int(row["n"])


def recent_rated_titles(conn: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT a.title, a.source_name, f.rating FROM feedback f"
            " JOIN articles a ON a.id = f.article_id"
            " ORDER BY f.id DESC LIMIT ?",
            (limit,),
        )
    )


def recent_titles(conn: sqlite3.Connection, since: str) -> list[str]:
    """Titles of articles fetched at or after ``since``, for near-duplicate checks."""
    return [
        row["title"]
        for row in conn.execute(
            "SELECT title FROM articles WHERE fetched_at >= ? ORDER BY id DESC", (since,)
        )
    ]


# --------------------------------------------------------------------------- #
# sightings — every item every run fetched, whatever became of it
# --------------------------------------------------------------------------- #

# Outcomes that come from actually trying to store the item. They replace an
# earlier outcome; a repeat sighting (duplicate, stale) never does.
_EXTRACTION_OUTCOMES = ("stored", "no_text", "extract_error")


def record_sightings(conn: sqlite3.Connection, run_id: int, rows: Sequence[dict]) -> None:
    """Upsert one row per (URL, source). ``rows`` carry the sightings columns."""
    now = _now()
    placeholders = ", ".join("?" for _ in _EXTRACTION_OUTCOMES)
    with transaction(conn):
        sql = (
            "INSERT INTO sightings (url_normalized, source_name, url_original, title,"
            " published_at, first_seen_at, last_seen_at, first_run_id, last_run_id,"
            " times_seen, outcome, article_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)"
            " ON CONFLICT (url_normalized, source_name) DO UPDATE SET"
            "   last_seen_at = excluded.last_seen_at,"
            "   last_run_id = excluded.last_run_id,"
            "   times_seen = sightings.times_seen + 1,"
            f"  outcome = CASE WHEN excluded.outcome IN ({placeholders})"
            "     THEN excluded.outcome ELSE sightings.outcome END,"
            "   article_id = COALESCE(excluded.article_id, sightings.article_id)"
        )
        for row in rows:
            conn.execute(
                sql,
                (
                    row["url_normalized"],
                    row["source_name"],
                    row["url_original"],
                    row["title"],
                    row["published_at"],
                    now,
                    now,
                    run_id,
                    run_id,
                    row["outcome"],
                    row["article_id"],
                    *_EXTRACTION_OUTCOMES,
                ),
            )


def _lookup(conn: sqlite3.Connection, column: str, values: set[str]) -> dict[str, int]:
    """Map each value of ``column`` to the newest article carrying it."""
    found: dict[str, int] = {}
    ordered = list(values)
    for start in range(0, len(ordered), 500):
        chunk = ordered[start:start + 500]
        marks = ", ".join("?" for _ in chunk)
        for row in conn.execute(
            f"SELECT {column} AS v, MAX(id) AS id FROM articles"
            f" WHERE {column} IN ({marks}) GROUP BY {column}",
            chunk,
        ):
            found[row["v"]] = int(row["id"])
    return found


def article_ids_by(
    conn: sqlite3.Connection,
    *,
    urls: set[str] = frozenset(),
    fingerprints: set[str] = frozenset(),
    titles: set[str] = frozenset(),
) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    """Resolve what a duplicate duplicates: by URL, title fingerprint and title."""
    return (
        _lookup(conn, "url_normalized", set(urls)),
        _lookup(conn, "title_fingerprint", set(fingerprints)),
        _lookup(conn, "title", set(titles)),
    )
