-- Plan v3 : le client suit une franchise (ses saisons TV, + films / OAV si les cases sont cochées)
-- ou une seule œuvre AniList. Les ID du serveur changent (franchises, œuvres, épisodes des œuvres) :
-- on repart de zéro (décidé : base de dev). La bibliothèque est rescannée et reliée de nouveau.
DELETE FROM watchlist;
DELETE FROM requests;
DELETE FROM jobs;
DELETE FROM downloads;
DELETE FROM library_files;

ALTER TABLE watchlist RENAME COLUMN series_id TO franchise_id;
ALTER TABLE watchlist RENAME COLUMN season_id TO media_id;        -- NULL = toute la franchise
ALTER TABLE watchlist ADD COLUMN include_films INTEGER NOT NULL DEFAULT 0;
ALTER TABLE watchlist ADD COLUMN include_ova INTEGER NOT NULL DEFAULT 0;
ALTER TABLE requests RENAME COLUMN series_id TO franchise_id;
ALTER TABLE requests RENAME COLUMN season_id TO media_id;
ALTER TABLE requests ADD COLUMN include_films INTEGER NOT NULL DEFAULT 0;
ALTER TABLE requests ADD COLUMN include_ova INTEGER NOT NULL DEFAULT 0;
ALTER TABLE jobs RENAME COLUMN series_id TO franchise_id;
ALTER TABLE jobs ADD COLUMN percent REAL;                          -- avancement (mp4mdl 0.2.0)
ALTER TABLE library_items RENAME COLUMN series_id TO franchise_id;
UPDATE library_items SET franchise_id = NULL, linked_at = NULL;
