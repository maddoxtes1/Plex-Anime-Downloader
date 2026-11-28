-- Infos AniList en plus pour la fiche « façon Emby » : note, studio, vignettes d'épisodes.
ALTER TABLE anilist_media ADD COLUMN average_score INTEGER;          -- sur 100
ALTER TABLE anilist_media ADD COLUMN studio TEXT;
ALTER TABLE anilist_media ADD COLUMN streaming_episodes TEXT NOT NULL DEFAULT '[]';  -- [{title, thumbnail}]
-- Version des champs récupérés : les fiches plus anciennes sont re-téléchargées par lots.
ALTER TABLE anilist_media ADD COLUMN details_version INTEGER NOT NULL DEFAULT 1;
