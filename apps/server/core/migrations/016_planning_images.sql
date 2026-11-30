-- Refonte du planning : image donnée par le site, saison et prochain épisode annoncés.
ALTER TABLE planning ADD COLUMN image_url TEXT;
ALTER TABLE planning ADD COLUMN season_label TEXT;     -- « S1 », « OAV », « Film »
ALTER TABLE planning ADD COLUMN episode INTEGER;       -- prochain épisode, si le site le donne
