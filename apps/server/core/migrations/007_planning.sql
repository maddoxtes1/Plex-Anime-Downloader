-- Planning complet des sources (D36) : tous les animes du planning, même ceux pas encore
-- au catalogue, avec l'heure de sortie et le titre donnés par le site.
DROP TABLE planning;
CREATE TABLE planning (
    id              INTEGER PRIMARY KEY,
    source_id       INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    source_key      TEXT NOT NULL,                  -- slug Anime-Sama / id FrAnime
    source_entry_id INTEGER REFERENCES source_entries(id) ON DELETE SET NULL,
    weekday         INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 7),   -- 0 = lundi, 7 = sans jour
    lang            TEXT NOT NULL,
    title           TEXT NOT NULL,
    season_path     TEXT,
    release_ts      INTEGER,                        -- heure de sortie annoncée (timestamp)
    fetched_at      INTEGER NOT NULL
);
CREATE INDEX idx_planning_day ON planning(weekday, release_ts);
CREATE INDEX idx_planning_source ON planning(source_id, source_key);
