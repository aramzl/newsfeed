-- Analytics: every sighting of every item, classifications, entities, the CISA
-- KEV catalog, story clusters and full-text search.

-- When the story happened, in UTC: the published date, or the fetch time when
-- there is none (or it is in the future). Everything time-based keys off this.
ALTER TABLE articles ADD COLUMN event_at TEXT;
UPDATE articles SET event_at = CASE
    WHEN published_at IS NULL
      OR strftime('%Y-%m-%dT%H:%M:%SZ', published_at) IS NULL
      OR julianday(published_at) > julianday(fetched_at)
    THEN strftime('%Y-%m-%dT%H:%M:%SZ', fetched_at)
    ELSE strftime('%Y-%m-%dT%H:%M:%SZ', published_at)
END;
CREATE INDEX idx_articles_event_at ON articles (event_at);
CREATE INDEX idx_articles_source   ON articles (source_name);

-- NULL marks vectors embedded before task prefixes were used.
ALTER TABLE embeddings ADD COLUMN prefix TEXT;

-- Post-delivery enrichment, recorded on the run that triggered it.
ALTER TABLE runs ADD COLUMN enrich_status TEXT;
ALTER TABLE runs ADD COLUMN enrich_summary TEXT;

-- One row per (URL, source) ever fetched, whatever happened to it.
CREATE TABLE sightings (
    id             INTEGER PRIMARY KEY,
    url_normalized TEXT    NOT NULL,
    source_name    TEXT    NOT NULL,
    url_original   TEXT    NOT NULL,
    title          TEXT    NOT NULL,
    published_at   TEXT,
    first_seen_at  TEXT    NOT NULL,
    last_seen_at   TEXT    NOT NULL,
    first_run_id   INTEGER,
    last_run_id    INTEGER,
    times_seen     INTEGER NOT NULL DEFAULT 1,
    outcome        TEXT    NOT NULL CHECK (outcome IN (
                       'stored', 'stale', 'duplicate_url', 'duplicate_title',
                       'near_duplicate', 'no_text', 'extract_error', 'backfilled')),
    article_id     INTEGER REFERENCES articles (id) ON DELETE SET NULL,
    UNIQUE (url_normalized, source_name)
);
CREATE INDEX idx_sightings_article ON sightings (article_id);
CREATE INDEX idx_sightings_last    ON sightings (last_seen_at);

-- Every stored article had a first sighting; record it.
INSERT INTO sightings (url_normalized, source_name, url_original, title, published_at,
                       first_seen_at, last_seen_at, outcome, article_id)
SELECT url_normalized, source_name, url_original, title, published_at,
       fetched_at, fetched_at, 'backfilled', id
FROM articles;

CREATE TABLE classifications (
    article_id        INTEGER PRIMARY KEY REFERENCES articles (id) ON DELETE CASCADE,
    taxonomy_version  INTEGER NOT NULL,
    model             TEXT    NOT NULL,
    domain            TEXT    NOT NULL,
    article_type      TEXT    NOT NULL,
    severity          TEXT    NOT NULL,
    exploited         TEXT    NOT NULL,
    patch_available   TEXT    NOT NULL,
    cvss              REAL,
    headline_only     INTEGER NOT NULL DEFAULT 0,
    raw               TEXT    NOT NULL,   -- the model's JSON, for audits and reprocessing
    created_at        TEXT    NOT NULL
);
CREATE INDEX idx_classifications_domain   ON classifications (domain);
CREATE INDEX idx_classifications_severity ON classifications (severity);

-- Multi-valued facets (attack_layers, actions, impacts, sectors, topics), long form.
CREATE TABLE article_labels (
    article_id INTEGER NOT NULL REFERENCES articles (id) ON DELETE CASCADE,
    facet      TEXT    NOT NULL,
    value      TEXT    NOT NULL,
    PRIMARY KEY (article_id, facet, value)
) WITHOUT ROWID;
CREATE INDEX idx_article_labels_facet ON article_labels (facet, value);

CREATE TABLE entities (
    id    INTEGER PRIMARY KEY,
    kind  TEXT NOT NULL CHECK (kind IN ('org', 'product', 'threat_actor', 'malware', 'cve',
                                        'region')),
    key   TEXT NOT NULL,      -- normalized for matching
    name  TEXT NOT NULL,      -- display name
    UNIQUE (kind, key)
);

CREATE TABLE article_entities (
    article_id INTEGER NOT NULL REFERENCES articles (id) ON DELETE CASCADE,
    entity_id  INTEGER NOT NULL REFERENCES entities (id) ON DELETE CASCADE,
    role       TEXT    NOT NULL DEFAULT '',   -- org role, or threat actor type
    PRIMARY KEY (article_id, entity_id, role)
) WITHOUT ROWID;
CREATE INDEX idx_article_entities_entity ON article_entities (entity_id);

-- CISA Known Exploited Vulnerabilities. Only ever upserted: a bad download can
-- add nothing, but it can never remove what an earlier good one stored.
CREATE TABLE kev (
    cve_id            TEXT PRIMARY KEY,
    vendor            TEXT,
    product           TEXT,
    name              TEXT,
    date_added        TEXT,
    due_date          TEXT,
    ransomware        TEXT,
    short_description TEXT,
    updated_at        TEXT NOT NULL
);

CREATE TABLE kev_refreshes (
    id           INTEGER PRIMARY KEY,
    run_id       INTEGER REFERENCES runs (id) ON DELETE SET NULL,
    attempted_at TEXT    NOT NULL,
    status       TEXT    NOT NULL CHECK (status IN ('ok', 'failed')),
    n_entries    INTEGER NOT NULL DEFAULT 0,
    catalog_version TEXT,
    error        TEXT
);

-- Same story across sources. cluster_id is the id of the cluster's first article.
CREATE TABLE article_clusters (
    article_id INTEGER PRIMARY KEY REFERENCES articles (id) ON DELETE CASCADE,
    cluster_id INTEGER NOT NULL,
    similarity REAL
);
CREATE INDEX idx_article_clusters_cluster ON article_clusters (cluster_id);

-- Keyword search over the stored text.
CREATE VIRTUAL TABLE articles_fts USING fts5(
    title, extracted_text, content = 'articles', content_rowid = 'id',
    tokenize = 'porter unicode61'
);
INSERT INTO articles_fts (articles_fts) VALUES ('rebuild');

CREATE TRIGGER articles_fts_insert AFTER INSERT ON articles BEGIN
    INSERT INTO articles_fts (rowid, title, extracted_text)
    VALUES (new.id, new.title, new.extracted_text);
END;
CREATE TRIGGER articles_fts_delete AFTER DELETE ON articles BEGIN
    INSERT INTO articles_fts (articles_fts, rowid, title, extracted_text)
    VALUES ('delete', old.id, old.title, old.extracted_text);
END;
CREATE TRIGGER articles_fts_update AFTER UPDATE OF title, extracted_text ON articles BEGIN
    INSERT INTO articles_fts (articles_fts, rowid, title, extracted_text)
    VALUES ('delete', old.id, old.title, old.extracted_text);
    INSERT INTO articles_fts (rowid, title, extracted_text)
    VALUES (new.id, new.title, new.extracted_text);
END;

-- One row per article with the fields the dashboard filters on. KEV is joined
-- live, so a CVE CISA adds later marks older articles as exploited too.
CREATE VIEW article_facts AS
SELECT
    a.id              AS article_id,
    a.title,
    a.source_name,
    a.url_original    AS url,
    a.event_at,
    c.domain,
    c.article_type,
    c.cvss,
    c.patch_available,
    c.headline_only,
    CASE WHEN k.n > 0 THEN 1 ELSE 0 END AS in_kev,
    CASE WHEN c.exploited = 'yes' OR k.n > 0 THEN 'yes' ELSE c.exploited END AS exploited,
    CASE
        WHEN c.severity IS NULL THEN NULL
        WHEN k.n > 0 AND c.severity IN ('info', 'low', 'medium') THEN 'high'
        ELSE c.severity
    END AS severity,
    cl.cluster_id
FROM articles a
LEFT JOIN classifications c ON c.article_id = a.id
LEFT JOIN article_clusters cl ON cl.article_id = a.id
LEFT JOIN (
    SELECT ae.article_id, COUNT(*) AS n
    FROM article_entities ae
    JOIN entities e ON e.id = ae.entity_id AND e.kind = 'cve'
    JOIN kev ON kev.cve_id = e.name
    GROUP BY ae.article_id
) k ON k.article_id = a.id;
