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


def start_run(conn: sqlite3.Connection) -> int:
    with transaction(conn):
        cursor = conn.execute(
            "INSERT INTO runs (started_at, status) VALUES (?, 'running')", (_now(),)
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
) -> int:
    with transaction(conn):
        cursor = conn.execute(
            "INSERT INTO articles (url_normalized, url_original, title, title_fingerprint,"
            " source_name, author, published_at, fetched_at, extracted_text, content_hash)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
            ),
        )
    return int(cursor.lastrowid)


def article_by_id(conn: sqlite3.Connection, article_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()


# --------------------------------------------------------------------------- #
# embeddings
# --------------------------------------------------------------------------- #


def store_embedding(
    conn: sqlite3.Connection, article_id: int, model: str, vector: bytes, dim: int
) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO embeddings (article_id, model, dim, vector, created_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (article_id) DO UPDATE SET"
            "   model = excluded.model, dim = excluded.dim, vector = excluded.vector,"
            "   created_at = excluded.created_at",
            (article_id, model, dim, vector, _now()),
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
