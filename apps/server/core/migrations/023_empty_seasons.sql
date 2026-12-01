-- Les saisons encore vides sur le site (Anime-Sama « Épisode indisponible », FrAnime sans lecteur)
-- sont gardées et reconnues d'avance. `announced` = épisodes annoncés par le site (FrAnime).
ALTER TABLE site_seasons ADD COLUMN announced INTEGER NOT NULL DEFAULT 0;

-- FrAnime : les rares saisons vides restantes datent d'avant le marqueur `&k=` (fantômes) ; le
-- crawler recrée les vraies, avec le bon chemin. Un choix de l'admin est gardé.
DELETE FROM site_seasons
 WHERE match_state != 'admin'
   AND site_page_id IN (SELECT sp.id FROM site_pages sp JOIN sources s ON s.id = sp.source_id WHERE s.name = 'franime')
   AND NOT EXISTS (SELECT 1 FROM site_langs sl WHERE sl.site_season_id = site_seasons.id);
