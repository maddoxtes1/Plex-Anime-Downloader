-- Catalogue : l'empreinte des caches lit la dernière mise à jour des fiches AniList (MAX(updated_at)).
-- Sans index, SQLite relisait toute la table (~0,5 s à chaque page du catalogue).
CREATE INDEX IF NOT EXISTS idx_anilist_media_updated ON anilist_media(updated_at);
