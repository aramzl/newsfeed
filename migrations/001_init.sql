-- Initial schema for news-digest.

CREATE TABLE sources (
    id          INTEGER PRIMARY KEY,
    name        TEXT    NOT NULL UNIQUE,
    type        TEXT    NOT NULL CHECK (type IN ('rss', 'website')),
    url         TEXT    NOT NULL,
    tags        TEXT    NOT NULL DEFAULT '',
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT    NOT NULL
);

CREATE TABLE articles (
    id                INTEGER PRIMARY KEY,
    url_normalized    TEXT    NOT NULL UNIQUE,
    url_original      TEXT    NOT NULL,
    title             TEXT    NOT NULL,
    title_fingerprint TEXT    NOT NULL,
    source_name       TEXT    NOT NULL,
    author            TEXT,
    published_at      TEXT,
    fetched_at        TEXT    NOT NULL,
    extracted_text    TEXT,
    content_hash      TEXT
);

CREATE INDEX idx_articles_fingerprint ON articles (title_fingerprint);
CREATE INDEX idx_articles_published   ON articles (published_at);

CREATE TABLE embeddings (
    article_id INTEGER PRIMARY KEY REFERENCES articles (id) ON DELETE CASCADE,
    model      TEXT    NOT NULL,
    dim        INTEGER NOT NULL,
    vector     BLOB    NOT NULL,   -- float32 little-endian, `dim` values
    created_at TEXT    NOT NULL
);

CREATE TABLE runs (
    id            INTEGER PRIMARY KEY,
    started_at    TEXT    NOT NULL,
    ended_at      TEXT,
    status        TEXT    NOT NULL CHECK (status IN ('running', 'success', 'partial', 'failed')),
    n_fetched     INTEGER NOT NULL DEFAULT 0,
    n_new         INTEGER NOT NULL DEFAULT 0,
    n_selected    INTEGER NOT NULL DEFAULT 0,
    n_summarized  INTEGER NOT NULL DEFAULT 0,
    error_summary TEXT
);

CREATE INDEX idx_runs_started ON runs (started_at DESC);

CREATE TABLE source_fetches (
    id          INTEGER PRIMARY KEY,
    run_id      INTEGER NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
    source_name TEXT    NOT NULL,
    status      TEXT    NOT NULL CHECK (status IN ('ok', 'failed')),
    n_items     INTEGER NOT NULL DEFAULT 0,
    error       TEXT
);

CREATE INDEX idx_source_fetches_run ON source_fetches (run_id);

CREATE TABLE scores (
    id            INTEGER PRIMARY KEY,
    run_id        INTEGER NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
    article_id    INTEGER NOT NULL REFERENCES articles (id) ON DELETE CASCADE,
    llm_score     REAL,
    llm_reason    TEXT,
    learned_score REAL,              -- NULL while the learned signal is inactive
    final_score   REAL    NOT NULL,
    kept          INTEGER NOT NULL DEFAULT 0,
    drop_reason   TEXT,
    created_at    TEXT    NOT NULL
);

CREATE INDEX idx_scores_run     ON scores (run_id);
CREATE INDEX idx_scores_article ON scores (article_id);

CREATE TABLE summaries (
    id         INTEGER PRIMARY KEY,
    run_id     INTEGER NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
    article_id INTEGER NOT NULL REFERENCES articles (id) ON DELETE CASCADE,
    text       TEXT    NOT NULL,
    model      TEXT    NOT NULL,
    created_at TEXT    NOT NULL
);

CREATE INDEX idx_summaries_run ON summaries (run_id);

CREATE TABLE digest_items (
    short_id   TEXT    PRIMARY KEY,
    run_id     INTEGER NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
    article_id INTEGER NOT NULL REFERENCES articles (id) ON DELETE CASCADE,
    position   INTEGER NOT NULL
);

CREATE INDEX idx_digest_items_run ON digest_items (run_id, position);

CREATE TABLE feedback (
    id         INTEGER PRIMARY KEY,
    article_id INTEGER NOT NULL REFERENCES articles (id) ON DELETE CASCADE,
    rating     TEXT    NOT NULL CHECK (rating IN ('good', 'bad')),
    origin     TEXT    NOT NULL DEFAULT 'cli',
    note       TEXT,
    created_at TEXT    NOT NULL
);

CREATE INDEX idx_feedback_article ON feedback (article_id);
CREATE INDEX idx_feedback_created ON feedback (created_at DESC);
