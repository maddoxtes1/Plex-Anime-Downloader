-- D55 : animes déjà présents dans les bibliothèques (scan du client).
-- Un élément = un sous-dossier d'une bibliothèque (une série, ou un film). Reconnu sur AniList par
-- le client lui-même ; le serveur reçoit seulement l'ID AniList pour retrouver la série du catalogue.
CREATE TABLE library_items (
    id              INTEGER PRIMARY KEY,
    library_folder  TEXT NOT NULL,
    folder          TEXT NOT NULL,
    name            TEXT NOT NULL,                  -- nom cherché (titre du .nfo, sinon dossier nettoyé)
    alt_name        TEXT,                           -- 2e essai : titre original du .nfo / nom du dossier
    year            INTEGER,
    files_json      TEXT NOT NULL DEFAULT '[]',     -- [[catégorie, saison, épisode, chemin relatif], ...]
    status          TEXT NOT NULL DEFAULT 'new'
                    CHECK (status IN ('new', 'matched', 'review', 'not_found', 'manual', 'ignored')),
    anilist_id      INTEGER,
    score           INTEGER,
    title           TEXT,                           -- titre AniList choisi
    cover           TEXT,
    candidates_json TEXT NOT NULL DEFAULT '[]',
    series_id       INTEGER,                        -- série du catalogue du serveur (NULL = pas trouvée)
    linked_at       INTEGER,                        -- dernière recherche dans le catalogue
    next_try        INTEGER,
    scanned_at      INTEGER NOT NULL,
    UNIQUE (library_folder, folder)
);
CREATE INDEX idx_library_items_status ON library_items(status);

-- Épisodes du catalogue déjà présents dans une bibliothèque : jamais retéléchargés.
CREATE TABLE library_files (
    episode_id     INTEGER NOT NULL,
    item_id        INTEGER NOT NULL REFERENCES library_items(id) ON DELETE CASCADE,
    path           TEXT NOT NULL,
    PRIMARY KEY (episode_id, item_id)
);
CREATE INDEX idx_library_files_item ON library_files(item_id);
