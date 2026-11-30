-- Plan v3, étape 8 : l'ancien catalogue (séries / saisons / épisodes / liens par saison de site) n'est
-- plus utilisé. Le catalogue est maintenant : franchises, works, work_episodes, site_pages,
-- site_seasons, site_langs, link_keys, resolve_queue, player_urls (migration 017).

-- Le planning pointait aussi vers l'ancien catalogue (source_entry_id) : table refaite sans.
CREATE TABLE planning_v3 (
    id           INTEGER PRIMARY KEY,
    source_id    INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    source_key   TEXT NOT NULL,                  -- slug Anime-Sama / id FrAnime
    site_page_id INTEGER REFERENCES site_pages(id) ON DELETE SET NULL,
    weekday      INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 7),   -- 0 = lundi, 7 = sans jour
    lang         TEXT NOT NULL,
    title        TEXT NOT NULL,
    season_path  TEXT,
    release_ts   INTEGER,                        -- heure de sortie annoncée (timestamp)
    fetched_at   INTEGER NOT NULL,
    image_url    TEXT,
    season_label TEXT,                           -- « S1 », « OAV », « Film »
    episode      INTEGER                         -- prochain épisode, si le site le donne
);
INSERT INTO planning_v3 (id, source_id, source_key, site_page_id, weekday, lang, title, season_path, release_ts,
                         fetched_at, image_url, season_label, episode)
    SELECT id, source_id, source_key, site_page_id, weekday, lang, title, season_path, release_ts,
           fetched_at, image_url, season_label, episode FROM planning;
DROP TABLE planning;
ALTER TABLE planning_v3 RENAME TO planning;
CREATE INDEX idx_planning_day ON planning(weekday, release_ts);
CREATE INDEX idx_planning_source ON planning(source_id, source_key);
CREATE INDEX idx_planning_page ON planning(site_page_id);

-- Anciennes tables, des feuilles vers la racine (clés étrangères).
DROP TABLE IF EXISTS link_votes;
DROP TABLE IF EXISTS episode_links;
DROP TABLE IF EXISTS client_subscriptions;
DROP TABLE IF EXISTS anilist_history;
DROP TABLE IF EXISTS admin_edits;
DROP TABLE IF EXISTS series_merges;
DROP TABLE IF EXISTS episodes;
DROP TABLE IF EXISTS source_seasons;
DROP TABLE IF EXISTS seasons;
DROP TABLE IF EXISTS source_entries;
DROP TABLE IF EXISTS series;
DROP TABLE IF EXISTS client_member_lists;   -- ancienne forme, vide (D19 : la liste signée vit sur le client)

-- Correction FrAnime : « Film 1 » / « OAV 1 » et « Saison 1 » avaient le même chemin de saison (?s=1)
-- et étaient confondus en une seule saison de site. Leurs langues (chemin avec &k=…) sont retirées de
-- la saison mélangée, qui repart en reconnaissance (sauf choix de l'admin) ; le prochain passage du
-- crawler recrée le film / l'OAV à part (chemin avec &k=…).
CREATE TEMP TABLE mixed_seasons AS
    SELECT DISTINCT site_season_id AS id FROM site_langs
    WHERE path LIKE '%&k=%' AND site_season_id IN (SELECT id FROM site_seasons WHERE path NOT LIKE '%&k=%');
DELETE FROM site_langs WHERE path LIKE '%&k=%' AND site_season_id IN (SELECT id FROM mixed_seasons);
UPDATE link_keys SET episode_id = NULL, url_id = NULL
    WHERE site_lang_id IN (SELECT id FROM site_langs WHERE site_season_id IN (SELECT id FROM mixed_seasons));
UPDATE site_seasons SET media_id = NULL, match_state = 'pending', match_score = NULL, candidates = '[]',
    checked_at = NULL, episode_offset = 0
    WHERE id IN (SELECT id FROM mixed_seasons) AND match_state != 'admin';
DROP TABLE mixed_seasons;
-- URL qui ne sont plus données par aucun lien (rangées sous la mauvaise œuvre) : retirées.
DELETE FROM player_urls WHERE id NOT IN (SELECT url_id FROM link_keys WHERE url_id IS NOT NULL);
