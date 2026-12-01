-- FrAnime annonce souvent la VF sans aucun lecteur (`"vf": {"lecteurs": []}`) : ces langues
-- vides avaient été enregistrées (VF affichée partout, zéro lien). Le scraper ne les garde plus ;
-- on retire celles déjà en base (aucun lien : rien d'autre n'en dépend).
DELETE FROM site_langs
 WHERE site_season_id IN (SELECT ss.id FROM site_seasons ss
                            JOIN site_pages sp ON sp.id = ss.site_page_id
                            JOIN sources s ON s.id = sp.source_id
                           WHERE s.name = 'franime')
   AND NOT EXISTS (SELECT 1 FROM link_keys lk WHERE lk.site_lang_id = site_langs.id);
