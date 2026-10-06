import numpy as np
import pytest

from digest import db
from digest.preferences import (
    PreferenceStore,
    RatingError,
    blob_to_vector,
    cosine_similarities,
    learned_score,
    mean_top_k,
    record_rating,
    vector_to_blob,
)


class TestVectorRoundTrip:
    def test_round_trip(self):
        vector = [0.5, -0.25, 1.0]
        assert blob_to_vector(vector_to_blob(vector)).tolist() == pytest.approx(vector)

    def test_accepts_numpy_input(self):
        array = np.array([1.0, 2.0], dtype=np.float64)
        assert blob_to_vector(vector_to_blob(array)).dtype == np.float32


class TestCosineSimilarities:
    def test_identical_vectors_score_one(self):
        query = np.array([1.0, 0.0])
        assert cosine_similarities(query, np.array([[1.0, 0.0]]))[0] == pytest.approx(1.0)

    def test_orthogonal_vectors_score_zero(self):
        query = np.array([1.0, 0.0])
        assert cosine_similarities(query, np.array([[0.0, 1.0]]))[0] == pytest.approx(0.0)

    def test_opposite_vectors_score_minus_one(self):
        query = np.array([1.0, 0.0])
        assert cosine_similarities(query, np.array([[-1.0, 0.0]]))[0] == pytest.approx(-1.0)

    def test_magnitude_does_not_matter(self):
        query = np.array([1.0, 1.0])
        sims = cosine_similarities(query, np.array([[5.0, 5.0], [0.1, 0.1]]))
        assert sims[0] == pytest.approx(sims[1])

    def test_empty_matrix(self):
        assert cosine_similarities(np.array([1.0, 0.0]), np.empty((0, 0))).size == 0

    def test_zero_vector_does_not_produce_nan(self):
        sims = cosine_similarities(np.array([1.0, 0.0]), np.array([[0.0, 0.0]]))
        assert sims[0] == 0.0


class TestMeanTopK:
    def test_takes_the_largest(self):
        assert mean_top_k(np.array([0.1, 0.9, 0.5]), 2) == pytest.approx(0.7)

    def test_k_larger_than_available(self):
        assert mean_top_k(np.array([0.2, 0.4]), 10) == pytest.approx(0.3)

    def test_empty_is_zero(self):
        assert mean_top_k(np.empty(0), 3) == 0.0


class TestLearnedScore:
    def test_matches_good_examples(self):
        vector = np.array([1.0, 0.0])
        good = np.array([[1.0, 0.0]])
        bad = np.array([[0.0, 1.0]])
        assert learned_score(vector, good, bad, 1) == pytest.approx(1.0)

    def test_matches_bad_examples(self):
        vector = np.array([0.0, 1.0])
        good = np.array([[1.0, 0.0]])
        bad = np.array([[0.0, 1.0]])
        assert learned_score(vector, good, bad, 1) == pytest.approx(0.0)

    def test_neutral_when_equally_similar(self):
        vector = np.array([1.0, 1.0])
        good = np.array([[1.0, 0.0]])
        bad = np.array([[0.0, 1.0]])
        assert learned_score(vector, good, bad, 1) == pytest.approx(0.5)

    def test_result_stays_in_unit_range(self):
        rng = np.random.default_rng(0)
        for _ in range(20):
            vector = rng.normal(size=8)
            good = rng.normal(size=(4, 8))
            bad = rng.normal(size=(4, 8))
            assert 0.0 <= learned_score(vector, good, bad, 2) <= 1.0

    def test_only_good_examples_still_works(self):
        vector = np.array([1.0, 0.0])
        score = learned_score(vector, np.array([[1.0, 0.0]]), np.empty((0, 0)), 1)
        assert score == pytest.approx(1.0)


def _db(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    db.migrate(conn)
    return conn


def _article(conn, title="An article", url="https://example.com/a"):
    return db.insert_article(
        conn,
        url_normalized=url,
        url_original=url,
        title=title,
        title_fingerprint=title,
        source_name="Source",
        author=None,
        published_at=None,
        extracted_text="text",
        content_hash="hash",
    )


class TestRecordRating:
    def test_records_against_a_short_id(self, tmp_path):
        conn = _db(tmp_path)
        article_id = _article(conn)
        run_id = db.start_run(conn)
        db.insert_digest_item(conn, "ab12", run_id, article_id, 1)

        assert record_rating(conn, "ab12", "good") == article_id
        assert db.feedback_count(conn) == 1

    def test_is_case_and_space_insensitive(self, tmp_path):
        conn = _db(tmp_path)
        article_id = _article(conn)
        run_id = db.start_run(conn)
        db.insert_digest_item(conn, "ab12", run_id, article_id, 1)

        record_rating(conn, " AB12 ", " GOOD ")
        assert db.feedback_count(conn) == 1

    def test_unknown_short_id(self, tmp_path):
        with pytest.raises(RatingError, match="no digest item"):
            record_rating(_db(tmp_path), "zzzz", "good")

    def test_invalid_rating(self, tmp_path):
        with pytest.raises(RatingError, match="rating must be one of"):
            record_rating(_db(tmp_path), "ab12", "meh")

    def test_origin_is_stored(self, tmp_path):
        conn = _db(tmp_path)
        article_id = _article(conn)
        run_id = db.start_run(conn)
        db.insert_digest_item(conn, "ab12", run_id, article_id, 1)

        record_rating(conn, "ab12", "bad", origin="imessage")
        row = conn.execute("SELECT origin FROM feedback").fetchone()
        assert row["origin"] == "imessage"


class TestPreferenceStore:
    def _store(self, conn, min_ratings=2):
        return PreferenceStore(
            conn, embedding_model="test-embedder", min_ratings=min_ratings, top_k=2
        )

    def _rated(self, conn, title, url, rating, vector):
        article_id = _article(conn, title=title, url=url)
        db.store_embedding(conn, article_id, "test-embedder", vector_to_blob(vector), len(vector))
        db.insert_feedback(conn, article_id, rating)
        return article_id

    def test_inactive_below_the_threshold(self, tmp_path):
        conn = _db(tmp_path)
        self._rated(conn, "A", "https://a", "good", [1.0, 0.0])
        store = self._store(conn, min_ratings=2)
        assert not store.is_active()
        assert store.score(np.array([1.0, 0.0])) is None

    def test_active_at_the_threshold(self, tmp_path):
        conn = _db(tmp_path)
        self._rated(conn, "A", "https://a", "good", [1.0, 0.0])
        self._rated(conn, "B", "https://b", "bad", [0.0, 1.0])
        store = self._store(conn, min_ratings=2)
        assert store.is_active()
        assert store.score(np.array([1.0, 0.0])) == pytest.approx(1.0)

    def test_none_vector_scores_none(self, tmp_path):
        conn = _db(tmp_path)
        self._rated(conn, "A", "https://a", "good", [1.0, 0.0])
        self._rated(conn, "B", "https://b", "bad", [0.0, 1.0])
        assert self._store(conn).score(None) is None

    def test_few_shot_examples_are_most_recent_first(self, tmp_path):
        conn = _db(tmp_path)
        self._rated(conn, "Older", "https://a", "good", [1.0, 0.0])
        self._rated(conn, "Newer", "https://b", "bad", [0.0, 1.0])
        examples = self._store(conn).few_shot_examples(5)
        assert examples[0][0] == "Newer"
        assert examples[0][2] == "bad"

    def test_few_shot_examples_respects_zero_limit(self, tmp_path):
        conn = _db(tmp_path)
        self._rated(conn, "A", "https://a", "good", [1.0, 0.0])
        assert self._store(conn).few_shot_examples(0) == []

    def test_latest_rating_wins_for_an_article(self, tmp_path):
        conn = _db(tmp_path)
        article_id = self._rated(conn, "A", "https://a", "good", [1.0, 0.0])
        self._rated(conn, "B", "https://b", "bad", [0.0, 1.0])
        db.insert_feedback(conn, article_id, "bad")

        rows = db.rated_embeddings(conn, "test-embedder")
        ratings = {row["article_id"]: row["rating"] for row in rows}
        assert ratings[article_id] == "bad"
