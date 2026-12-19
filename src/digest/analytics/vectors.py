"""Embedding matrix, semantic search and story clustering.

Brute-force cosine similarity over every stored vector: at tens of thousands
of 768-dimension vectors one query is a few milliseconds of numpy, exact, and
needs no index to keep in sync. Worth revisiting past ~500k articles.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from ..db import transaction

log = logging.getLogger(__name__)


@dataclass
class VectorIndex:
    ids: np.ndarray        # article ids, int64
    matrix: np.ndarray     # unit-normalized rows, float32
    event_days: np.ndarray  # event_at as days since epoch, float64

    @property
    def size(self) -> int:
        return int(self.ids.size)

    def search(self, query: np.ndarray, k: int = 20,
               candidates: np.ndarray | None = None) -> list[tuple[int, float]]:
        """Top ``k`` ``(article_id, similarity)``, optionally within ``candidates`` rows."""
        if self.size == 0:
            return []
        norm = np.linalg.norm(query)
        if norm == 0:
            return []
        q = (query / norm).astype(np.float32)
        rows = np.arange(self.size) if candidates is None else candidates
        if rows.size == 0:
            return []
        sims = self.matrix[rows] @ q
        top = np.argsort(-sims)[:k]
        return [(int(self.ids[rows[i]]), float(sims[i])) for i in top]


def _days(iso: str | None) -> float:
    if not iso:
        return 0.0
    try:
        return datetime.fromisoformat(iso).timestamp() / 86400.0
    except ValueError:
        return 0.0


def load_index(conn: sqlite3.Connection, model: str) -> VectorIndex:
    """Every vector for ``model``, ordered by event time."""
    rows = conn.execute(
        "SELECT e.article_id, e.vector, a.event_at FROM embeddings e"
        " JOIN articles a ON a.id = e.article_id WHERE e.model = ?"
        " ORDER BY a.event_at, a.id",
        (model,),
    ).fetchall()
    if not rows:
        return VectorIndex(np.empty(0, np.int64), np.empty((0, 0), np.float32),
                           np.empty(0, np.float64))
    matrix = np.vstack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return VectorIndex(
        ids=np.array([r[0] for r in rows], dtype=np.int64),
        matrix=(matrix / norms).astype(np.float32),
        event_days=np.array([_days(r[2]) for r in rows], dtype=np.float64),
    )


def assign_clusters(
    conn: sqlite3.Connection,
    model: str,
    *,
    threshold: float,
    window_days: int,
    rebuild: bool = False,
) -> int:
    """Put every unclustered article into a story cluster. Returns how many.

    Articles are taken in event order. Each joins the cluster of its most
    similar earlier article within ``window_days`` when the similarity is at
    least ``threshold``; otherwise it starts its own cluster. Incremental: old
    assignments are kept unless ``rebuild``.
    """
    if rebuild:
        with transaction(conn):
            conn.execute("DELETE FROM article_clusters")

    index = load_index(conn, model)
    if index.size == 0:
        return 0
    assigned = {
        int(r[0]): int(r[1])
        for r in conn.execute("SELECT article_id, cluster_id FROM article_clusters")
    }
    pending = [i for i, aid in enumerate(index.ids) if int(aid) not in assigned]
    if not pending:
        return 0

    new_rows: list[tuple[int, int, float | None]] = []
    for i in pending:
        start_day = index.event_days[i] - window_days
        # Earlier rows (already ordered by time) inside the window.
        lo = int(np.searchsorted(index.event_days, start_day, side="left"))
        candidates = np.arange(lo, i)
        cluster_id = int(index.ids[i])
        similarity: float | None = None
        if candidates.size:
            sims = index.matrix[candidates] @ index.matrix[i]
            best = int(np.argmax(sims))
            if sims[best] >= threshold:
                match_id = int(index.ids[candidates[best]])
                cluster_id = assigned.get(match_id, match_id)
                similarity = float(sims[best])
        assigned[int(index.ids[i])] = cluster_id
        new_rows.append((int(index.ids[i]), cluster_id, similarity))

    with transaction(conn):
        conn.executemany(
            "INSERT INTO article_clusters (article_id, cluster_id, similarity) VALUES (?, ?, ?)"
            " ON CONFLICT (article_id) DO UPDATE SET cluster_id = excluded.cluster_id,"
            "   similarity = excluded.similarity",
            new_rows,
        )
    log.info("Clustered %d article(s)", len(new_rows))
    return len(new_rows)

