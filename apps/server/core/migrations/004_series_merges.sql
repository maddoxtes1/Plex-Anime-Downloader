-- Fusion de séries par ID AniList (D34) : une série peut regrouper plusieurs fiches
-- Anime-Sama (et plus tard FrAnime). Fusion automatique si sûre, sinon proposée à l'admin.
CREATE TABLE series_merges (
    id             INTEGER PRIMARY KEY,
    keep_series_id INTEGER REFERENCES series(id) ON DELETE SET NULL,
    drop_series_id INTEGER REFERENCES series(id) ON DELETE SET NULL,   -- NULL une fois fusionnée
    drop_title     TEXT NOT NULL,                                       -- pour l'historique
    anilist_id     INTEGER NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'rejected')),
    reason         TEXT,                        -- pourquoi elle n'a pas été faite automatiquement
    created_at     INTEGER NOT NULL,
    decided_by     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    decided_at     INTEGER
);
CREATE UNIQUE INDEX idx_series_merges_pair ON series_merges(keep_series_id, drop_series_id)
    WHERE status = 'pending';
CREATE INDEX idx_series_merges_status ON series_merges(status);
