-- Base du serveur, version 1 (PLAN_v2.md D25).
-- Dates : INTEGER (timestamp UTC). JSON : TEXT. Clés publiques : BLOB de 32 octets.

CREATE TABLE settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Comptes : aucun mot de passe, seulement le sel et les clés publiques (D20).
CREATE TABLE users (
    id              INTEGER PRIMARY KEY,
    username        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    kdf_salt        BLOB NOT NULL,
    kdf_params      TEXT NOT NULL,
    sign_pk         BLOB NOT NULL UNIQUE CHECK (length(sign_pk) = 32),
    box_pk          BLOB NOT NULL CHECK (length(box_pk) = 32),
    recovery_pk     BLOB NOT NULL CHECK (length(recovery_pk) = 32),
    is_server_admin INTEGER NOT NULL DEFAULT 0,
    banned          INTEGER NOT NULL DEFAULT 0,
    created_at      INTEGER NOT NULL,
    key_changed_at  INTEGER
);

-- Liens de client générés par l'admin (ou par un visiteur en mode public).
CREATE TABLE client_links (
    code_hash  BLOB PRIMARY KEY,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    expires_at INTEGER NOT NULL,
    used_at    INTEGER
);

CREATE TABLE clients (
    id             INTEGER PRIMARY KEY,
    token_hash     BLOB NOT NULL UNIQUE,
    name           TEXT NOT NULL,
    platform       TEXT,
    client_version TEXT,
    claimed        INTEGER NOT NULL DEFAULT 0,
    revoked        INTEGER NOT NULL DEFAULT 0,
    created_at     INTEGER NOT NULL,
    last_seen      INTEGER
);

-- Copie de la liste signée publiée par le client : affichage et routage seulement.
CREATE TABLE client_member_lists (
    client_id   INTEGER PRIMARY KEY REFERENCES clients(id) ON DELETE CASCADE,
    version     INTEGER NOT NULL,
    signed_list TEXT NOT NULL,
    signature   BLOB NOT NULL,
    updated_at  INTEGER NOT NULL
);

CREATE TABLE client_members_public (
    client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (client_id, user_id)
);
CREATE INDEX idx_members_public_user ON client_members_public(user_id);

-- Actions signées en attente d'un client hors ligne (D19).
CREATE TABLE pending_actions (
    id         INTEGER PRIMARY KEY,
    client_id  INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    envelope   TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX idx_pending_actions_client ON pending_actions(client_id, created_at);

-- Copie chiffrée de l'état du client, illisible par le serveur (D20).
CREATE TABLE client_snapshots (
    client_id  INTEGER PRIMARY KEY REFERENCES clients(id) ON DELETE CASCADE,
    version    INTEGER NOT NULL,
    blob       TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

-- Logs du client chiffrés pour son propriétaire (D30).
CREATE TABLE client_logs (
    id         INTEGER PRIMARY KEY,
    client_id  INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    sealed     TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX idx_client_logs_client ON client_logs(client_id, id);

-- ---------------------------------------------------------------------------
-- Sources et catalogue
-- ---------------------------------------------------------------------------

CREATE TABLE sources (
    id                INTEGER PRIMARY KEY,
    name              TEXT NOT NULL UNIQUE,        -- 'anime-sama', 'franime'
    base_url          TEXT NOT NULL,
    api_url           TEXT,
    proposed_url      TEXT,                        -- domaine détecté par redirection (D24)
    enabled           INTEGER NOT NULL DEFAULT 1,
    last_domain_check INTEGER
);

CREATE TABLE series (
    id          INTEGER PRIMARY KEY,
    title       TEXT NOT NULL,
    title_norm  TEXT NOT NULL,                     -- titre normalisé pour la recherche
    anilist_id  INTEGER,                           -- indexation plus tard (D4)
    year        INTEGER,
    cover_url   TEXT,
    description TEXT,
    updated_at  INTEGER NOT NULL
);
CREATE INDEX idx_series_title_norm ON series(title_norm);
CREATE INDEX idx_series_anilist ON series(anilist_id) WHERE anilist_id IS NOT NULL;

CREATE TABLE source_entries (
    id           INTEGER PRIMARY KEY,
    source_id    INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    series_id    INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
    source_key   TEXT NOT NULL,                    -- slug anime-sama ou id franime
    title        TEXT NOT NULL,
    path         TEXT NOT NULL,                    -- relatif au domaine (D24)
    cover_url    TEXT,
    last_crawled INTEGER,
    crawl_status TEXT NOT NULL DEFAULT 'new',      -- new | ok | error | gone
    UNIQUE (source_id, source_key)
);
CREATE INDEX idx_source_entries_series ON source_entries(series_id);
CREATE INDEX idx_source_entries_crawl ON source_entries(source_id, last_crawled);

-- 'saison3' et 'saison3-2' sont une seule saison (Q52). Films/OVA ignorés en v1 (Q45).
CREATE TABLE seasons (
    id        INTEGER PRIMARY KEY,
    series_id INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
    number    INTEGER NOT NULL CHECK (number >= 0),
    kind      TEXT NOT NULL DEFAULT 'tv' CHECK (kind IN ('tv', 'film', 'ova', 'special')),
    label     TEXT NOT NULL,
    UNIQUE (series_id, number, kind)
);

CREATE TABLE episodes (
    id        INTEGER PRIMARY KEY,
    season_id INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    number    INTEGER NOT NULL CHECK (number >= 1),
    title     TEXT,
    UNIQUE (season_id, number)
);

-- Une saison × langue sur un site (ex. /catalogue/fool-night/saison1/vostfr).
CREATE TABLE source_seasons (
    id              INTEGER PRIMARY KEY,
    source_entry_id INTEGER NOT NULL REFERENCES source_entries(id) ON DELETE CASCADE,
    season_id       INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    lang            TEXT NOT NULL,
    path            TEXT NOT NULL,
    part            INTEGER NOT NULL DEFAULT 1 CHECK (part >= 1),
    episode_offset  INTEGER NOT NULL DEFAULT 0 CHECK (episode_offset >= 0),
    jeton           TEXT,                          -- epsJeton Anime-Sama (fixe par anime, Q41)
    episode_count   INTEGER NOT NULL DEFAULT 0,
    last_crawled    INTEGER,
    UNIQUE (source_entry_id, path)
);
CREATE INDEX idx_source_seasons_season ON source_seasons(season_id, lang);

CREATE TABLE planning (
    source_id       INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    source_entry_id INTEGER NOT NULL REFERENCES source_entries(id) ON DELETE CASCADE,
    weekday         INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 7),   -- 7 = sans jour
    lang            TEXT NOT NULL,
    label           TEXT NOT NULL,
    fetched_at      INTEGER NOT NULL,
    PRIMARY KEY (source_id, source_entry_id, weekday, lang, label)
);

-- Liens : un lien sans url est une tâche pour les crawlers de liens (D25).
CREATE TABLE episode_links (
    id               INTEGER PRIMARY KEY,
    episode_id       INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    source_season_id INTEGER NOT NULL REFERENCES source_seasons(id) ON DELETE CASCADE,
    lang             TEXT NOT NULL,
    host             TEXT NOT NULL,
    link_key         TEXT NOT NULL,                -- ID lien.php ou URL de l'API FrAnime
    url              TEXT,
    status           TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'ok', 'stale', 'dead')),
    score            INTEGER NOT NULL DEFAULT 5 CHECK (score BETWEEN 0 AND 10),   -- D29
    priority         INTEGER NOT NULL DEFAULT 0,
    attempts         INTEGER NOT NULL DEFAULT 0,
    next_try_at      INTEGER NOT NULL DEFAULT 0,
    locked_by        INTEGER,
    locked_at        INTEGER,
    last_ok          INTEGER,
    last_fail        INTEGER,
    resolved_at      INTEGER,
    UNIQUE (source_season_id, link_key)
);
CREATE INDEX idx_links_queue ON episode_links(status, priority DESC, next_try_at);
CREATE INDEX idx_links_episode ON episode_links(episode_id, lang, score DESC);

-- Un seul vote par client et par lien (D29).
CREATE TABLE link_votes (
    link_id   INTEGER NOT NULL REFERENCES episode_links(id) ON DELETE CASCADE,
    client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    vote      INTEGER NOT NULL CHECK (vote IN (-1, 1)),
    ts        INTEGER NOT NULL,
    PRIMARY KEY (link_id, client_id)
);

-- Séries suivies par chaque client, sans savoir qui les a demandées (D20).
CREATE TABLE client_subscriptions (
    client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    series_id INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
    season_id INTEGER REFERENCES seasons(id) ON DELETE CASCADE,
    lang      TEXT NOT NULL
);
CREATE UNIQUE INDEX idx_subscriptions_unique
    ON client_subscriptions(client_id, series_id, IFNULL(season_id, 0), lang);
CREATE INDEX idx_subscriptions_series ON client_subscriptions(series_id);

-- ---------------------------------------------------------------------------
-- Crawl (D12, D13, D15)
-- ---------------------------------------------------------------------------

CREATE TABLE egresses (
    id               INTEGER PRIMARY KEY,
    name             TEXT NOT NULL UNIQUE,
    flaresolverr_url TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'unknown' CHECK (status IN ('unknown', 'ok', 'paused', 'offline')),
    paused_until     INTEGER,
    fail_streak      INTEGER NOT NULL DEFAULT 0,
    last_ip          TEXT,
    last_check       INTEGER
);

CREATE TABLE crawlers (
    id          INTEGER PRIMARY KEY,
    source_id   INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL CHECK (kind IN ('catalog', 'links')),
    egress_id   INTEGER REFERENCES egresses(id) ON DELETE SET NULL,   -- NULL = direct
    delay_ms    INTEGER NOT NULL DEFAULT 1500 CHECK (delay_ms >= 0),
    enabled     INTEGER NOT NULL DEFAULT 1,
    cursor_json TEXT NOT NULL DEFAULT '{}'
    -- Un crawler de liens sans sortie (egress_id NULL) ne tourne pas : vérifié dans le code,
    -- pour qu'une sortie supprimée mette ses crawlers en attente au lieu de bloquer la suppression.
);

-- Valeurs par défaut.
INSERT INTO settings (key, value) VALUES
    ('registration_mode', 'invite'),
    ('server_name', 'Plex Anime Downloader'),
    ('unclaimed_client_ttl_days', '7'),
    ('ram_warning_threshold', '3'),
    ('pending_action_ttl_days', '7');

INSERT INTO sources (name, base_url, api_url) VALUES
    ('anime-sama', 'https://anime-sama.to', NULL),
    ('franime', 'https://franime.fr', 'https://api.franime.fr');
