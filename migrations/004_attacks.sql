-- Cyber attack tracker: a second, separate search stream for attacks around
-- the world, and structured incidents extracted from its articles (and from
-- incident-shaped articles of the digest stream).

-- Which search an article came from: 'digest' (feeds.yaml) or 'attacks'
-- (attacks.yaml). Attack-search articles are never scored or sent.
ALTER TABLE articles ADD COLUMN stream TEXT NOT NULL DEFAULT 'digest';
CREATE INDEX idx_articles_stream ON articles (stream);

-- A run is either the daily digest or an attack sweep.
ALTER TABLE runs ADD COLUMN kind TEXT NOT NULL DEFAULT 'digest';

-- One row per article the extractor has looked at, incident or not, so the
-- backlog query can tell "no incident in it" from "not looked at yet".
CREATE TABLE incident_extractions (
    article_id      INTEGER PRIMARY KEY REFERENCES articles (id) ON DELETE CASCADE,
    schema_version  INTEGER NOT NULL,
    model           TEXT    NOT NULL,
    status          TEXT    NOT NULL CHECK (status IN ('incident', 'none', 'failed')),
    n_incidents     INTEGER NOT NULL DEFAULT 0,
    error           TEXT,
    created_at      TEXT    NOT NULL
);

-- One consolidated record per real-world incident. Rebuilt from its reports
-- whenever a report is added, so it is always derivable from them.
CREATE TABLE incidents (
    id                  INTEGER PRIMARY KEY,
    victim_key          TEXT,              -- normalized victim name; NULL when unnamed
    victim_name         TEXT,
    victim_type         TEXT NOT NULL,
    victim_entity_id    INTEGER REFERENCES entities (id) ON DELETE SET NULL,
    sector              TEXT NOT NULL,
    country             TEXT,              -- ISO 3166-1 alpha-2 of the victim
    continent           TEXT,
    attack_type         TEXT NOT NULL,
    initial_vector      TEXT NOT NULL,
    threat_actor        TEXT,
    actor_type          TEXT NOT NULL,
    actor_entity_id     INTEGER REFERENCES entities (id) ON DELETE SET NULL,
    attribution         TEXT NOT NULL,
    attacker_country    TEXT,
    attack_date         TEXT,              -- YYYY, YYYY-MM or YYYY-MM-DD, as precise as stated
    disclosed_date      TEXT,
    reported_at         TEXT NOT NULL,     -- UTC, earliest article about it
    last_reported_at    TEXT NOT NULL,
    impact_level        TEXT NOT NULL,
    records_affected    INTEGER,
    people_affected     INTEGER,
    downtime_days       REAL,
    financial_loss_usd  INTEGER,
    ransom_demand_usd   INTEGER,
    ransom_paid         TEXT NOT NULL,
    status              TEXT NOT NULL,
    confirmation        TEXT NOT NULL,
    ai_involvement      TEXT NOT NULL CHECK (ai_involvement IN ('confirmed', 'suspected', 'none')),
    ai_description      TEXT,
    ai_evidence         TEXT,
    ai_evidence_verified INTEGER NOT NULL DEFAULT 0,
    ai_evidence_article_id INTEGER REFERENCES articles (id) ON DELETE SET NULL,
    summary             TEXT,
    impact_summary      TEXT,
    n_articles          INTEGER NOT NULL DEFAULT 0,
    n_sources           INTEGER NOT NULL DEFAULT 0,
    updated_at          TEXT NOT NULL
);
CREATE INDEX idx_incidents_reported ON incidents (reported_at);
CREATE INDEX idx_incidents_victim   ON incidents (victim_key);
CREATE INDEX idx_incidents_country  ON incidents (country);

-- What one article said about one incident. An article can report several.
CREATE TABLE incident_reports (
    id                  INTEGER PRIMARY KEY,
    article_id          INTEGER NOT NULL REFERENCES articles (id) ON DELETE CASCADE,
    position            INTEGER NOT NULL,
    incident_id         INTEGER REFERENCES incidents (id) ON DELETE SET NULL,
    schema_version      INTEGER NOT NULL,
    model               TEXT    NOT NULL,
    victim_key          TEXT,
    victim_name         TEXT,
    victim_type         TEXT NOT NULL,
    sector              TEXT NOT NULL,
    country             TEXT,
    attack_type         TEXT NOT NULL,
    initial_vector      TEXT NOT NULL,
    threat_actor        TEXT,
    actor_type          TEXT NOT NULL,
    attribution         TEXT NOT NULL,
    attacker_country    TEXT,
    attack_date         TEXT,
    disclosed_date      TEXT,
    impact_level        TEXT NOT NULL,
    records_affected    INTEGER,
    people_affected     INTEGER,
    downtime_days       REAL,
    financial_loss_usd  INTEGER,
    ransom_demand_usd   INTEGER,
    ransom_paid         TEXT NOT NULL,
    status              TEXT NOT NULL,
    confirmation        TEXT NOT NULL,
    ai_involvement      TEXT NOT NULL,
    ai_description      TEXT,
    ai_evidence         TEXT,
    ai_evidence_verified INTEGER NOT NULL DEFAULT 0,
    summary             TEXT,
    impact_summary      TEXT,
    raw                 TEXT NOT NULL,     -- the model's JSON for this incident
    created_at          TEXT NOT NULL,
    UNIQUE (article_id, position)
);
CREATE INDEX idx_incident_reports_incident ON incident_reports (incident_id);

-- Multi-valued incident attributes (attack_types, impacts, data_types,
-- ai_roles, countries), long form. Rebuilt with the incident.
CREATE TABLE incident_labels (
    incident_id INTEGER NOT NULL REFERENCES incidents (id) ON DELETE CASCADE,
    facet       TEXT    NOT NULL,
    value       TEXT    NOT NULL,
    PRIMARY KEY (incident_id, facet, value)
) WITHOUT ROWID;
CREATE INDEX idx_incident_labels_facet ON incident_labels (facet, value);

-- The view gains the stream, so the dashboard can split the two searches.
DROP VIEW article_facts;
CREATE VIEW article_facts AS
SELECT
    a.id              AS article_id,
    a.title,
    a.source_name,
    a.url_original    AS url,
    a.event_at,
    a.stream,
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
