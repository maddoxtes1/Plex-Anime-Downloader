-- Variantes d'une saison (mini-épisodes, version Kai, version censurée…) : une œuvre à part (ses
-- épisodes ne se mélangent pas), rattachée à la saison d'origine. Sur la page de l'anime, elle se
-- choisit dans une seconde ligne « Version » ; « tout l'anime » ne la télécharge jamais d'office.
ALTER TABLE works ADD COLUMN variant_of INTEGER REFERENCES works(media_id) ON DELETE SET NULL;
ALTER TABLE works ADD COLUMN variant_label TEXT;     -- « Mini-épisodes », « Version Kai »…
ALTER TABLE works ADD COLUMN variant_note TEXT;      -- texte libre : « ép. 100 à 300 »
