-- Édition des séries par l'admin et annulation des décisions (D35).

-- État AVANT chaque décision AniList, pour pouvoir l'annuler.
ALTER TABLE anilist_history ADD COLUMN prev_anilist_id INTEGER;
ALTER TABLE anilist_history ADD COLUMN prev_status TEXT;
ALTER TABLE anilist_history ADD COLUMN undone_at INTEGER;

-- Fusion : quelles fiches de site ont été déplacées (pour pouvoir les détacher à nouveau).
ALTER TABLE series_merges ADD COLUMN moved_entry_ids TEXT NOT NULL DEFAULT '[]';
ALTER TABLE series_merges ADD COLUMN undone_at INTEGER;

-- Titre choisi par l'admin : AniList ne l'écrase plus.
ALTER TABLE series ADD COLUMN title_locked INTEGER NOT NULL DEFAULT 0;

-- Saison masquée par l'admin : le crawler la tient à jour, mais elle n'est ni affichée ni téléchargée.
ALTER TABLE seasons ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0;

-- Journal des modifications manuelles (titre, numéro de saison, masquage, détachement…).
CREATE TABLE admin_edits (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    series_id  INTEGER,
    season_id  INTEGER,
    action     TEXT NOT NULL,
    detail     TEXT NOT NULL DEFAULT '{}',
    ts         INTEGER NOT NULL
);
CREATE INDEX idx_admin_edits_ts ON admin_edits(ts);
