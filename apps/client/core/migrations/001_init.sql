-- Base du client, version 1 (PLAN_v2.md D26).
-- Source de vérité pour tout ce qui concerne ce client. Les series_id / season_id /
-- episode_id sont ceux du serveur ; le client ne garde pas le catalogue.
-- Le token d'appareil n'est PAS ici : il est dans /data/connection.json (0600).

CREATE TABLE settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Propriétaire et membres, avec leurs clés publiques et leurs permissions.
CREATE TABLE members (
    user_id     INTEGER PRIMARY KEY,
    username    TEXT NOT NULL,
    sign_pk     BLOB NOT NULL CHECK (length(sign_pk) = 32),
    box_pk      BLOB NOT NULL CHECK (length(box_pk) = 32),
    recovery_pk BLOB NOT NULL CHECK (length(recovery_pk) = 32),
    role        TEXT NOT NULL CHECK (role IN ('owner', 'member')),
    permissions TEXT NOT NULL DEFAULT '{}',
    added_by    INTEGER,
    added_at    INTEGER NOT NULL
);
CREATE UNIQUE INDEX idx_single_owner ON members(role) WHERE role = 'owner';

-- Anti-rejeu : un nonce déjà vu est refusé (purgé après 24 h).
CREATE TABLE seen_nonces (
    nonce TEXT PRIMARY KEY,
    ts    INTEGER NOT NULL
);

-- Trace de chaque action signée reçue, acceptée ou refusée.
CREATE TABLE action_log (
    id           INTEGER PRIMARY KEY,
    user_id      INTEGER,
    action       TEXT NOT NULL,
    payload_hash BLOB NOT NULL,
    signature    TEXT NOT NULL,
    ts           INTEGER NOT NULL,
    result       TEXT NOT NULL            -- ok | refused:<raison>
);
CREATE INDEX idx_action_log_ts ON action_log(ts);

-- Config (D16) : une seule ligne, JSON validé par config_schema.validate_config.
CREATE TABLE config (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    version    INTEGER NOT NULL,
    value_json TEXT NOT NULL,
    updated_by INTEGER,
    updated_at INTEGER NOT NULL
);

-- Les bibliothèques sont dans la config ; on les référence par leur dossier (unique).
CREATE TABLE watchlist (
    id             INTEGER PRIMARY KEY,
    series_id      INTEGER NOT NULL,
    season_id      INTEGER,               -- NULL = toutes les saisons
    lang           TEXT NOT NULL,
    library_folder TEXT NOT NULL,
    mode           TEXT NOT NULL CHECK (mode IN ('auto', 'once')),
    title_cache    TEXT NOT NULL,
    added_by       INTEGER,
    added_at       INTEGER NOT NULL
);
-- Une langue par série (et saison) et par bibliothèque (Q44).
CREATE UNIQUE INDEX idx_watchlist_unique ON watchlist(series_id, IFNULL(season_id, 0), library_folder);

CREATE TABLE requests (
    id             INTEGER PRIMARY KEY,
    user_id        INTEGER NOT NULL,
    series_id      INTEGER NOT NULL,
    season_id      INTEGER,
    lang           TEXT NOT NULL,
    library_folder TEXT NOT NULL,
    mode           TEXT NOT NULL CHECK (mode IN ('auto', 'once')),
    title_cache    TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'refused')),
    created_at     INTEGER NOT NULL,
    decided_by     INTEGER,
    decided_at     INTEGER
);
CREATE INDEX idx_requests_status ON requests(status, created_at);

CREATE TABLE jobs (
    id             INTEGER PRIMARY KEY,
    episode_id     INTEGER NOT NULL,
    series_id      INTEGER NOT NULL,
    season_number  INTEGER NOT NULL,
    episode_number INTEGER NOT NULL,
    lang           TEXT NOT NULL,
    library_folder TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'queued'
                   CHECK (status IN ('queued', 'running', 'waiting_links', 'done', 'failed', 'cancelled')),
    step           TEXT NOT NULL DEFAULT '',
    requested_by   INTEGER,
    error          TEXT,
    created_at     INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL
);
CREATE INDEX idx_jobs_status ON jobs(status, created_at);
CREATE UNIQUE INDEX idx_jobs_active
    ON jobs(episode_id, library_folder) WHERE status IN ('queued', 'running', 'waiting_links');

-- Anti-doublon par bibliothèque (Q44).
CREATE TABLE downloads (
    episode_id     INTEGER NOT NULL,
    library_folder TEXT NOT NULL,
    lang           TEXT NOT NULL,
    final_path     TEXT NOT NULL,
    link_host      TEXT NOT NULL,
    size_bytes     INTEGER NOT NULL,
    downloaded_at  INTEGER NOT NULL,
    PRIMARY KEY (episode_id, library_folder)
);
