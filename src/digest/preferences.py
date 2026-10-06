"""Feedback storage and the learned preference signal.

The rating API here is deliberately transport-agnostic: the CLI calls
:func:`record_rating` today, and an iMessage reply handler could call the same
function later without touching this module.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass

import numpy as np

from . import db

log = logging.getLogger(__name__)

VALID_RATINGS = ("good", "bad")


class RatingError(Exception):
    """The rating could not be recorded (unknown id or invalid rating)."""


# --------------------------------------------------------------------------- #
# vector storage
# --------------------------------------------------------------------------- #


def vector_to_blob(vector: list[float] | np.ndarray) -> bytes:
    return np.asarray(vector, dtype=np.float32).tobytes()


def blob_to_vector(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)


# --------------------------------------------------------------------------- #
# similarity maths
# --------------------------------------------------------------------------- #


def cosine_similarities(query: np.ndarray, matrix: np.ndarray) -> np.ndarray:
    """Cosine similarity of ``query`` against each row of ``matrix``."""
    if matrix.size == 0:
        return np.empty(0, dtype=np.float32)
    query_norm = np.linalg.norm(query)
    row_norms = np.linalg.norm(matrix, axis=1)
    denominator = query_norm * row_norms
    with np.errstate(divide="ignore", invalid="ignore"):
        sims = np.where(denominator > 0, matrix @ query / denominator, 0.0)
    return np.nan_to_num(sims, nan=0.0)


def mean_top_k(similarities: np.ndarray, k: int) -> float:
    """Mean of the ``k`` largest similarities; ``0.0`` when there are none."""
    if similarities.size == 0:
        return 0.0
    k = min(k, similarities.size)
    top = np.sort(similarities)[-k:]
    return float(top.mean())


def learned_score(
    vector: np.ndarray, good: np.ndarray, bad: np.ndarray, top_k: int
) -> float:
    """Similarity to liked articles minus similarity to disliked ones, in ``[0, 1]``.

    The raw difference of two cosine means lies in ``[-2, 2]`` in principle but
    in practice within ``[-1, 1]``; it is clamped there and rescaled so the
    result composes with the LLM score on the same 0–1 axis. ``0.5`` means "no
    evidence either way".
    """
    good_signal = mean_top_k(cosine_similarities(vector, good), top_k)
    bad_signal = mean_top_k(cosine_similarities(vector, bad), top_k)
    difference = max(-1.0, min(1.0, good_signal - bad_signal))
    return (difference + 1.0) / 2.0


# --------------------------------------------------------------------------- #
# store
# --------------------------------------------------------------------------- #


@dataclass
class RatedVectors:
    good: np.ndarray
    bad: np.ndarray
    n_rated: int


class PreferenceStore:
    """Reads feedback out of SQLite and turns it into a per-article signal."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        embedding_model: str,
        min_ratings: int,
        top_k: int,
    ) -> None:
        self._conn = conn
        self._embedding_model = embedding_model
        self._min_ratings = min_ratings
        self._top_k = top_k
        self._vectors: RatedVectors | None = None

    def _load(self) -> RatedVectors:
        if self._vectors is not None:
            return self._vectors

        good_rows: list[np.ndarray] = []
        bad_rows: list[np.ndarray] = []
        for row in db.rated_embeddings(self._conn, self._embedding_model):
            vector = blob_to_vector(row["vector"])
            (good_rows if row["rating"] == "good" else bad_rows).append(vector)

        def stack(rows: list[np.ndarray]) -> np.ndarray:
            return np.vstack(rows) if rows else np.empty((0, 0), dtype=np.float32)

        self._vectors = RatedVectors(
            good=stack(good_rows), bad=stack(bad_rows), n_rated=len(good_rows) + len(bad_rows)
        )
        return self._vectors

    @property
    def n_ratings(self) -> int:
        return db.feedback_count(self._conn)

    def is_active(self) -> bool:
        """Whether enough ratings exist for the learned signal to be trusted."""
        if self._min_ratings == 0:
            return self._load().n_rated > 0
        return self.n_ratings >= self._min_ratings

    def score(self, vector: np.ndarray | None) -> float | None:
        """Learned score for one article, or ``None`` if the signal is inactive."""
        if vector is None or not self.is_active():
            return None
        vectors = self._load()
        if vectors.n_rated == 0:
            return None
        return learned_score(vector, vectors.good, vectors.bad, self._top_k)

    def few_shot_examples(self, limit: int) -> list[tuple[str, str, str]]:
        """``(title, source, rating)`` for the most recently rated articles."""
        if limit <= 0:
            return []
        return [
            (row["title"], row["source_name"], row["rating"])
            for row in db.recent_rated_titles(self._conn, limit)
        ]


# --------------------------------------------------------------------------- #
# the rating API — shared by the CLI and any future transport
# --------------------------------------------------------------------------- #


def record_rating(
    conn: sqlite3.Connection, short_id: str, rating: str, *, origin: str = "cli",
    note: str | None = None,
) -> int:
    """Record feedback for the digest item ``short_id``. Returns the article id.

    Raises :class:`RatingError` for an unknown id or an invalid rating.
    """
    rating = rating.strip().lower()
    if rating not in VALID_RATINGS:
        raise RatingError(f"rating must be one of {VALID_RATINGS}, got {rating!r}")

    article_id = db.article_id_for_short_id(conn, short_id.strip().lower())
    if article_id is None:
        raise RatingError(f"no digest item with id {short_id!r}")

    db.insert_feedback(conn, article_id, rating, origin=origin, note=note)
    log.info("Recorded %s rating for item %s (article %d)", rating, short_id, article_id)
    return article_id
