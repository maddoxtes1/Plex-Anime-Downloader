-- Nettoyage (D37) :
-- 1. séries sans aucune saison (films / OAV seulement, ignorés en v1) : retirées ;
-- 2. séries qui gardaient l'affiche AniList alors qu'aucune saison n'est plus associée : remises à zéro.
DELETE FROM series WHERE NOT EXISTS (SELECT 1 FROM seasons s WHERE s.series_id = series.id);
UPDATE series SET anilist_id = NULL, cover_url = NULL, description = NULL, year = NULL
 WHERE anilist_id IS NOT NULL
   AND NOT EXISTS (SELECT 1 FROM seasons s WHERE s.series_id = series.id
                   AND s.anilist_status IN ('matched', 'manual') AND s.hidden = 0);
