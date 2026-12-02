-- Page Approbation : répartition d'un dossier à la main, par tranches d'épisodes
-- [{kind, season, from, to, media_id, start}] (œuvre du catalogue, version Kai comprise).
ALTER TABLE library_items ADD COLUMN mapping_json TEXT;
