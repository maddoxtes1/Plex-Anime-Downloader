-- Saisons FrAnime fantômes : avant la correction du 2026-12-01, « OAV 3 » / « Film 1 » avaient le chemin
-- de saison sans marqueur (?s=3). La migration 019 leur a retiré les langues de l'OAV / du film, et le
-- crawler a recréé la bonne saison avec le marqueur (?s=3&k=ova). La vieille, vide, est supprimée
-- (sauf si l'admin l'avait choisie à la main).
DELETE FROM site_seasons
WHERE match_state != 'admin'
  AND NOT EXISTS (SELECT 1 FROM site_langs sl WHERE sl.site_season_id = site_seasons.id)
  AND EXISTS (SELECT 1 FROM site_seasons o WHERE o.site_page_id = site_seasons.site_page_id
              AND o.path LIKE site_seasons.path || '&k=%');
