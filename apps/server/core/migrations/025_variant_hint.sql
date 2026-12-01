-- Saison que le site présente comme une autre version (Anime-Sama « Kai », « Sans fillers ») : rangée
-- d'office comme variante de la saison d'origine, jamais comme une saison normale.
ALTER TABLE site_seasons ADD COLUMN variant_hint TEXT;
