-- Plan v3 : ce que le site dit d'une fiche (format, dates, autres titres, lien Kitsu…), pour aider
-- l'admin à reconnaître une saison (JSON, rempli au scan).
ALTER TABLE site_pages ADD COLUMN info TEXT NOT NULL DEFAULT '{}';
