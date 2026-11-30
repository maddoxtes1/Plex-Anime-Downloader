-- Contenu 18+ (refonte du catalogue) : indicateur isAdult d'AniList. Les fiches sont relues par lots
-- (DETAILS_VERSION 6) ; en attendant, le genre « Hentai » suffit.
ALTER TABLE anilist_media ADD COLUMN is_adult INTEGER NOT NULL DEFAULT 0;
UPDATE anilist_media SET is_adult = 1 WHERE genres LIKE '%"Hentai"%';
