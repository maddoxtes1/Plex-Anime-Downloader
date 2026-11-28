-- Infos des animes par AniList + indexation adaptée de anime_indexation_system.md (D32, D33).
-- Les sites ne donnent plus que les URL ; chaque saison est associée à une œuvre AniList.

-- Fiches AniList connues (une ligne par œuvre AniList).
CREATE TABLE anilist_media (
    id            INTEGER PRIMARY KEY,           -- ID AniList
    title_romaji  TEXT,
    title_english TEXT,
    title_native  TEXT,
    synonyms      TEXT NOT NULL DEFAULT '[]',
    cover_url     TEXT,
    banner_url    TEXT,
    description   TEXT,
    year          INTEGER,
    format        TEXT,                          -- TV, MOVIE, OVA, ONA…
    episodes      INTEGER,
    status        TEXT,                          -- FINISHED, RELEASING…
    genres        TEXT NOT NULL DEFAULT '[]',
    site_url      TEXT,
    updated_at    INTEGER NOT NULL
);

-- Association saison -> œuvre AniList (ce sont les saisons qui portent l'ID, pas les séries).
--   pending   : pas encore cherché
--   matched   : associé automatiquement (note >= seuil auto, sans conflit)
--   review    : candidat trouvé mais pas assez sûr, ou conflit -> validation par l'admin
--   not_found : rien de crédible, nouvel essai plus tard
--   manual    : choisi par l'admin, JAMAIS écrasé par une recherche automatique
ALTER TABLE seasons ADD COLUMN anilist_id INTEGER REFERENCES anilist_media(id) ON DELETE SET NULL;
ALTER TABLE seasons ADD COLUMN anilist_status TEXT NOT NULL DEFAULT 'pending'
    CHECK (anilist_status IN ('pending', 'matched', 'review', 'not_found', 'manual'));
ALTER TABLE seasons ADD COLUMN anilist_score INTEGER;
ALTER TABLE seasons ADD COLUMN anilist_query TEXT;
ALTER TABLE seasons ADD COLUMN anilist_candidates TEXT NOT NULL DEFAULT '[]';   -- [[id, note], …]
ALTER TABLE seasons ADD COLUMN anilist_checked_at INTEGER;
CREATE INDEX idx_seasons_anilist_status ON seasons(anilist_status);

-- Cache des recherches (évite de redemander la même chose à AniList).
CREATE TABLE anilist_searches (
    query      TEXT PRIMARY KEY,
    result_ids TEXT NOT NULL,                    -- JSON : IDs dans l'ordre d'AniList
    fetched_at INTEGER NOT NULL
);

-- Historique de chaque décision (automatique ou admin).
CREATE TABLE anilist_history (
    id         INTEGER PRIMARY KEY,
    season_id  INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    action     TEXT NOT NULL,                    -- auto_match | to_review | not_found | approve | manual | reject
    anilist_id INTEGER,
    score      INTEGER,
    user_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    ts         INTEGER NOT NULL
);
CREATE INDEX idx_anilist_history_season ON anilist_history(season_id, ts);

INSERT INTO settings (key, value) VALUES
    ('anilist_auto_threshold', '85'),
    ('anilist_review_threshold', '55');
