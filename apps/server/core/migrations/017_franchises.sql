-- Plan v3 : catalogue construit sur AniList (œuvres, franchises) ; les sites disent où regarder.
-- Les nouvelles tables vivent à côté de l'ancien catalogue (series, seasons, episodes,
-- episode_links…) tant que le code n'est pas passé dessus. L'ancien catalogue sera supprimé
-- par une migration à la fin du plan v3.

-- Date de début AniList (« 2013-04-06 », « 2013-04 », « 2013 ») : ordre des œuvres d'une franchise.
ALTER TABLE anilist_media ADD COLUMN start_date TEXT;

-- ---------------------------------------------------------------------------
-- Œuvres et franchises
-- ---------------------------------------------------------------------------

-- Une franchise = tout ce qui est relié par les relations AniList qui fusionnent (plan v3 § 2).
CREATE TABLE franchises (
    id             INTEGER PRIMARY KEY,
    title          TEXT NOT NULL,                  -- première saison TV, sinon première œuvre
    cover_media_id INTEGER,                        -- œuvre dont on prend l'affiche
    title_locked   INTEGER NOT NULL DEFAULT 0 CHECK (title_locked IN (0, 1)),   -- choisi à la main
    hidden         INTEGER NOT NULL DEFAULT 0 CHECK (hidden IN (0, 1)),
    created_at     INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL
);

-- Une œuvre = une fiche AniList (saison, film, OAV, spécial). ID négatif = créée à la main.
CREATE TABLE works (
    media_id          INTEGER PRIMARY KEY,          -- ID AniList (ou < 0 : œuvre manuelle)
    franchise_id      INTEGER NOT NULL REFERENCES franchises(id),
    kind              TEXT NOT NULL CHECK (kind IN ('tv', 'film', 'ova', 'special')),
    start_date        TEXT,                         -- ordre dans la franchise
    episodes_expected INTEGER,                      -- NULL si inconnu / en cours
    detached          INTEGER NOT NULL DEFAULT 0 CHECK (detached IN (0, 1)),   -- ne suit plus les relations
    manual_title      TEXT,                         -- titre d'une œuvre manuelle (sinon AniList)
    created_at        INTEGER NOT NULL,
    updated_at        INTEGER NOT NULL
);
CREATE INDEX idx_works_franchise ON works(franchise_id, kind, start_date);

CREATE TABLE work_episodes (
    id       INTEGER PRIMARY KEY,
    media_id INTEGER NOT NULL REFERENCES works(media_id) ON DELETE CASCADE,
    number   INTEGER NOT NULL CHECK (number >= 1),
    title    TEXT,
    UNIQUE (media_id, number)
);

-- ---------------------------------------------------------------------------
-- Pages des sites (jamais supprimées : une page garde toujours sa reconnaissance)
-- ---------------------------------------------------------------------------

CREATE TABLE site_pages (
    id           INTEGER PRIMARY KEY,
    source_id    INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    key          TEXT NOT NULL,                     -- slug Anime-Sama, ID FrAnime
    path         TEXT NOT NULL,
    title        TEXT NOT NULL,                     -- titre du site (pour chercher sur AniList)
    franchise_id INTEGER REFERENCES franchises(id) ON DELETE SET NULL,
    first_seen   INTEGER NOT NULL,
    last_seen    INTEGER NOT NULL,
    UNIQUE (source_id, key)
);
CREATE INDEX idx_site_pages_franchise ON site_pages(franchise_id);

-- Une saison / un film / un OAV tel que le site le découpe, et l'œuvre AniList reconnue.
CREATE TABLE site_seasons (
    id             INTEGER PRIMARY KEY,
    site_page_id   INTEGER NOT NULL REFERENCES site_pages(id) ON DELETE CASCADE,
    label          TEXT NOT NULL,                   -- « Saison 2 », « Film »
    path           TEXT NOT NULL,                   -- sans la langue
    number         INTEGER NOT NULL DEFAULT 1,
    part           INTEGER NOT NULL DEFAULT 1,
    kind           TEXT NOT NULL DEFAULT 'tv' CHECK (kind IN ('tv', 'film', 'ova', 'special')),   -- ce que dit le site
    media_id       INTEGER REFERENCES works(media_id) ON DELETE SET NULL,
    --   pending : pas encore reconnue (ou pas assez sûr : candidats dans `candidates`)
    --   auto    : reconnue automatiquement   admin : choisie à la main (jamais écrasée)
    --   unknown : pas sur AniList            ignored : à ignorer
    match_state    TEXT NOT NULL DEFAULT 'pending'
                   CHECK (match_state IN ('pending', 'auto', 'admin', 'unknown', 'ignored')),
    match_score    REAL,
    candidates     TEXT NOT NULL DEFAULT '[]',      -- [[media_id, score], …]
    checked_at     INTEGER,                         -- dernière recherche
    episode_offset INTEGER NOT NULL DEFAULT 0,      -- épisode (offset + 1) du site = épisode 1 de l'œuvre
    first_seen     INTEGER NOT NULL,
    last_seen      INTEGER NOT NULL,
    UNIQUE (site_page_id, path),
    CHECK (match_state NOT IN ('auto', 'admin') OR media_id IS NOT NULL)
);
CREATE INDEX idx_site_seasons_media ON site_seasons(media_id);
CREATE INDEX idx_site_seasons_state ON site_seasons(match_state, checked_at);

-- Une disponibilité : une saison d'un site dans une langue.
CREATE TABLE site_langs (
    id             INTEGER PRIMARY KEY,
    site_season_id INTEGER NOT NULL REFERENCES site_seasons(id) ON DELETE CASCADE,
    lang           TEXT NOT NULL,                   -- vostfr, vf, vf1…
    path           TEXT NOT NULL,
    jeton          TEXT,
    episode_count  INTEGER NOT NULL DEFAULT 0,
    last_crawl     INTEGER,
    UNIQUE (site_season_id, lang)
);

-- Exceptions : épisode du site -> une autre œuvre (panneau « Films » qui mélange plusieurs films).
CREATE TABLE episode_map (
    site_season_id INTEGER NOT NULL REFERENCES site_seasons(id) ON DELETE CASCADE,
    site_episode   INTEGER NOT NULL CHECK (site_episode >= 1),
    media_id       INTEGER NOT NULL REFERENCES works(media_id) ON DELETE CASCADE,
    episode        INTEGER NOT NULL CHECK (episode >= 1),
    PRIMARY KEY (site_season_id, site_episode)
);

-- ---------------------------------------------------------------------------
-- Liens (plan v3 § 4 bis) : on ajoute toujours, on ne supprime jamais
-- ---------------------------------------------------------------------------

-- URL de lecteur résolue, ce qu'on envoie aux clients. Unique par épisode et langue.
CREATE TABLE player_urls (
    id         INTEGER PRIMARY KEY,
    episode_id INTEGER NOT NULL REFERENCES work_episodes(id) ON DELETE CASCADE,
    lang       TEXT NOT NULL,
    url        TEXT NOT NULL,
    host       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'ok' CHECK (status IN ('ok', 'dead')),   -- dead : mp4mdl ne sait pas lire
    score      INTEGER NOT NULL DEFAULT 5 CHECK (score BETWEEN 0 AND 10),     -- D29
    first_seen INTEGER NOT NULL,
    last_ok    INTEGER,
    last_fail  INTEGER,
    UNIQUE (episode_id, lang, url)
);
CREATE INDEX idx_player_urls_send ON player_urls(episode_id, lang, status, score DESC);

-- Un lien tel que le site le donne (ID lien.php, URL d'API FrAnime).
CREATE TABLE link_keys (
    id           INTEGER PRIMARY KEY,
    site_lang_id INTEGER NOT NULL REFERENCES site_langs(id) ON DELETE CASCADE,
    key          TEXT NOT NULL,
    site_episode INTEGER NOT NULL CHECK (site_episode >= 1),   -- numéro sur le site
    episode_id   INTEGER REFERENCES work_episodes(id) ON DELETE SET NULL,   -- NULL tant que la saison n'est pas reconnue
    host         TEXT,                              -- lecteur annoncé par le site
    on_site      INTEGER NOT NULL DEFAULT 1 CHECK (on_site IN (0, 1)),   -- vu au dernier scan
    url          TEXT,                              -- dernière URL donnée (gardée même sans épisode)
    url_id       INTEGER REFERENCES player_urls(id) ON DELETE SET NULL,
    resolved_at  INTEGER,
    first_seen   INTEGER NOT NULL,
    last_seen    INTEGER NOT NULL,
    UNIQUE (site_lang_id, key)
);
CREATE INDEX idx_link_keys_episode ON link_keys(episode_id);
CREATE INDEX idx_link_keys_url ON link_keys(url_id);

-- File de résolution : une seule place par lien. Les jamais résolus passent en premier.
CREATE TABLE resolve_queue (
    link_key_id INTEGER PRIMARY KEY REFERENCES link_keys(id) ON DELETE CASCADE,
    first_time  INTEGER NOT NULL DEFAULT 1 CHECK (first_time IN (0, 1)),
    queued_at   INTEGER NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    next_try_at INTEGER NOT NULL DEFAULT 0,
    locked_by   INTEGER,
    locked_at   INTEGER,
    last_error  TEXT
);
CREATE INDEX idx_resolve_queue_order ON resolve_queue(first_time DESC, queued_at, next_try_at);

CREATE TABLE player_votes (
    url_id    INTEGER NOT NULL REFERENCES player_urls(id) ON DELETE CASCADE,
    client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    vote      INTEGER NOT NULL CHECK (vote IN (-1, 1)),
    ts        INTEGER NOT NULL,
    PRIMARY KEY (url_id, client_id)
);

-- ---------------------------------------------------------------------------
-- Historique (tout s'annule)
-- ---------------------------------------------------------------------------

CREATE TABLE match_history (
    id             INTEGER PRIMARY KEY,
    site_season_id INTEGER NOT NULL REFERENCES site_seasons(id) ON DELETE CASCADE,
    actor          TEXT NOT NULL CHECK (actor IN ('auto', 'admin', 'undo')),
    user_id        INTEGER REFERENCES users(id) ON DELETE SET NULL,
    old_media_id   INTEGER,
    new_media_id   INTEGER,
    old_state      TEXT,
    new_state      TEXT NOT NULL,
    score          REAL,
    ts             INTEGER NOT NULL
);
CREATE INDEX idx_match_history_season ON match_history(site_season_id, ts);

CREATE TABLE franchise_edits (
    id           INTEGER PRIMARY KEY,
    action       TEXT NOT NULL CHECK (action IN ('detach', 'attach', 'rename', 'cover', 'hide', 'unhide',
                                                 'create_work', 'merge')),
    franchise_id INTEGER,
    media_id     INTEGER,
    old_value    TEXT,                              -- JSON
    new_value    TEXT,                              -- JSON
    user_id      INTEGER REFERENCES users(id) ON DELETE SET NULL,
    ts           INTEGER NOT NULL,
    undone_at    INTEGER
);
CREATE INDEX idx_franchise_edits_franchise ON franchise_edits(franchise_id, ts);

-- ---------------------------------------------------------------------------
-- Clients : suivre une franchise (saisons TV + cases films / OAV) ou une seule œuvre
-- ---------------------------------------------------------------------------

CREATE TABLE client_follows (
    id            INTEGER PRIMARY KEY,
    client_id     INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    franchise_id  INTEGER REFERENCES franchises(id) ON DELETE CASCADE,
    media_id      INTEGER REFERENCES works(media_id) ON DELETE CASCADE,
    lang          TEXT NOT NULL,
    mode          TEXT NOT NULL DEFAULT 'auto' CHECK (mode IN ('auto', 'once')),
    include_films INTEGER NOT NULL DEFAULT 0 CHECK (include_films IN (0, 1)),
    include_ova   INTEGER NOT NULL DEFAULT 0 CHECK (include_ova IN (0, 1)),
    since         INTEGER NOT NULL,
    CHECK ((franchise_id IS NULL) != (media_id IS NULL))   -- l'un ou l'autre
);
CREATE UNIQUE INDEX idx_client_follows_unique
    ON client_follows(client_id, IFNULL(franchise_id, 0), IFNULL(media_id, 0), lang);

-- Planning : la page du site (donc la franchise), à la place de source_entries.
ALTER TABLE planning ADD COLUMN site_page_id INTEGER REFERENCES site_pages(id) ON DELETE SET NULL;
