"""Plan v3 : pages des sites, leurs saisons, leurs langues et leurs liens (§ 4 bis).

Ce que le scraper trouve est rangé ici, sans jamais rien supprimer :
- une page (`site_pages`) est retrouvée par son identifiant sur le site, une saison (`site_seasons`)
  par son chemin : la reconnaissance AniList faite une fois est gardée pour toujours ;
- un lien du site (`link_keys`) est ajouté s'il est nouveau, et **mis dans la file de résolution**
  s'il n'y est pas déjà (déjà dans la file = il attend son tour) ; un lien disparu de la page
  passe à `on_site = 0` mais ses URL restent envoyées (ce sont les votes des clients qui décident) ;
- quand la résolution donne une URL (resolve.py), elle est ajoutée à `player_urls` si elle est
  nouvelle pour cet épisode ; une URL déjà connue garde sa note.

Les liens d'une saison pas encore reconnue sont gardés et résolus quand même : leurs URL
rejoignent `player_urls` dès que la saison est reconnue (`rebind_season`).
"""
from __future__ import annotations

import json
import time

from apps.server.scrapers.base import SeasonLangPage, SeasonRef, SeriesDetails
from apps.shared.db import Database
from apps.shared.hosts import host_of, is_supported, is_supported_host


# --- Pages et saisons ---------------------------------------------------------------------------

def store_page(db: Database, source_id: int, details: SeriesDetails, now: int | None = None) -> int:
    now = now or int(time.time())
    info = json.dumps(getattr(details, "info", None) or {}, ensure_ascii=False)
    old = db.one("SELECT id, info FROM site_pages WHERE source_id = ? AND key = ?", (source_id, details.key))
    db.execute(
        "INSERT INTO site_pages (source_id, key, path, title, info, first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(source_id, key) DO UPDATE SET path = excluded.path, title = excluded.title, "
        "info = CASE WHEN excluded.info = '{}' THEN site_pages.info ELSE excluded.info END, "
        "last_seen = excluded.last_seen",
        (source_id, details.key, details.path, details.title, info, now, now))
    page_id = db.one("SELECT id FROM site_pages WHERE source_id = ? AND key = ?", (source_id, details.key))["id"]
    mal = (getattr(details, "info", None) or {}).get("mal")
    if mal and old is not None:
        try:
            before = json.loads(old["info"] or "{}").get("mal")
        except ValueError:
            before = None
        if before != mal:
            # Nouvel indice sûr (id MyAnimeList) : la reconnaissance réessaie sans attendre 3 jours.
            db.execute("UPDATE site_seasons SET checked_at = NULL WHERE site_page_id = ? AND match_state = 'pending'",
                       (page_id,))
    db.execute("UPDATE planning SET site_page_id = ? WHERE source_id = ? AND source_key = ?",
               (page_id, source_id, details.key))
    return page_id


def store_season(db: Database, page_id: int, season: SeasonRef, now: int | None = None) -> int:
    """Saison du site (sans la langue), même encore vide : elle peut être reconnue d'avance. La
    reconnaissance (media_id, match_state) n'est jamais touchée ici."""
    now = now or int(time.time())
    db.execute(
        "INSERT INTO site_seasons (site_page_id, label, path, number, part, kind, announced, variant_hint, "
        "first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(site_page_id, path) DO UPDATE SET "
        "label = excluded.label, number = excluded.number, part = excluded.part, kind = excluded.kind, "
        "announced = excluded.announced, variant_hint = excluded.variant_hint, last_seen = excluded.last_seen",
        (page_id, season.label, season.path, season.number, season.part, season.kind, season.announced,
         season.variant or None, now, now))
    return db.one("SELECT id FROM site_seasons WHERE site_page_id = ? AND path = ?", (page_id, season.path))["id"]


# --- Épisodes ------------------------------------------------------------------------------------

def episode_for(db: Database, site_season_id: int, site_episode: int) -> int | None:
    """Épisode de l'œuvre pour l'épisode n du site. None si la saison n'est pas reconnue.
    `episode_map` (panneau qui mélange plusieurs œuvres) passe avant le décalage de la saison."""
    mapped = db.one("SELECT media_id, episode FROM episode_map WHERE site_season_id = ? AND site_episode = ?",
                    (site_season_id, site_episode))
    if mapped:
        media_id, number = mapped["media_id"], mapped["episode"]
    else:
        season = db.one("SELECT media_id, match_state, episode_offset FROM site_seasons WHERE id = ?",
                        (site_season_id,))
        if season is None or season["media_id"] is None or season["match_state"] not in ("auto", "admin"):
            return None
        media_id, number = season["media_id"], site_episode + season["episode_offset"]
        if number < 1:
            return None
    db.execute("INSERT INTO work_episodes (media_id, number) VALUES (?, ?) ON CONFLICT(media_id, number) DO NOTHING",
               (media_id, number))
    return db.one("SELECT id FROM work_episodes WHERE media_id = ? AND number = ?", (media_id, number))["id"]


# --- Langues et liens ----------------------------------------------------------------------------

def store_lang(db: Database, site_season_id: int, page: SeasonLangPage, now: int | None = None) -> dict:
    """Une saison dans une langue et ses liens (règles du § 4 bis). Retourne des compteurs."""
    now = now or int(time.time())
    stats = {"new": 0, "queued": 0, "gone": 0}
    with db.transaction():
        db.execute(
            "INSERT INTO site_langs (site_season_id, lang, path, jeton, episode_count, last_crawl) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(site_season_id, lang) DO UPDATE SET path = excluded.path, "
            "jeton = COALESCE(excluded.jeton, jeton), episode_count = excluded.episode_count, "
            "last_crawl = excluded.last_crawl",
            (site_season_id, page.lang, page.path, page.jeton, page.episode_count, now))
        lang_id = db.one("SELECT id FROM site_langs WHERE site_season_id = ? AND lang = ?",
                         (site_season_id, page.lang))["id"]
        seen = set()
        episodes: dict[int, int | None] = {}
        for index, refs in enumerate(page.episodes):
            site_episode = index + 1
            for ref in refs:
                if ref.link_key in seen:
                    continue
                seen.add(ref.link_key)
                if site_episode not in episodes:
                    episodes[site_episode] = episode_for(db, site_season_id, site_episode)
                existing = db.one("SELECT id FROM link_keys WHERE site_lang_id = ? AND key = ?", (lang_id, ref.link_key))
                if existing is None:
                    stats["new"] += 1
                    key_id = db.execute(
                        "INSERT INTO link_keys (site_lang_id, key, site_episode, episode_id, host, first_seen, "
                        "last_seen) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (lang_id, ref.link_key, site_episode, episodes[site_episode], ref.host or None,
                         now, now)).lastrowid
                else:
                    key_id = existing["id"]
                    db.execute("UPDATE link_keys SET site_episode = ?, episode_id = COALESCE(?, episode_id), "
                               "host = COALESCE(?, host), on_site = 1, last_seen = ? WHERE id = ?",
                               (site_episode, episodes[site_episode], ref.host or None, now, key_id))
                # Déjà dans la file : il attend son tour. Sinon : à la fin de la file.
                # Un lecteur que mp4mdl ne lit pas est gardé mais pas résolu (requêtes inutiles) :
                # il entrera dans la file au premier scan après une version de mp4mdl qui le lit.
                if not is_supported_host(ref.host):
                    continue
                stats["queued"] += db.execute(
                    "INSERT INTO resolve_queue (link_key_id, first_time, queued_at) "
                    "SELECT id, resolved_at IS NULL, ? FROM link_keys WHERE id = ? "
                    "ON CONFLICT(link_key_id) DO NOTHING", (now, key_id)).rowcount
        # Liens disparus de la page : gardés, plus revérifiés, leurs URL restent envoyées.
        gone = [r["id"] for r in db.all("SELECT id, key FROM link_keys WHERE site_lang_id = ? AND on_site = 1",
                                        (lang_id,)) if r["key"] not in seen]
        for key_id in gone:
            db.execute("UPDATE link_keys SET on_site = 0 WHERE id = ?", (key_id,))
            db.execute("DELETE FROM resolve_queue WHERE link_key_id = ? AND locked_by IS NULL", (key_id,))
        stats["gone"] = len(gone)
    return stats


def _attach_url(db: Database, key_id: int, now: int) -> int | None:
    """Range l'URL d'un lien du site dans `player_urls` (une seule ligne par épisode, langue et URL)."""
    key = db.one("SELECT lk.episode_id, lk.url, sl.lang FROM link_keys lk JOIN site_langs sl ON sl.id = lk.site_lang_id "
                 "WHERE lk.id = ?", (key_id,))
    if key is None or key["episode_id"] is None or not key["url"]:
        return None
    db.execute(
        "INSERT INTO player_urls (episode_id, lang, url, host, status, first_seen) VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(episode_id, lang, url) DO NOTHING",
        (key["episode_id"], key["lang"], key["url"], host_of(key["url"]),
         "ok" if is_supported(key["url"]) else "dead", now))
    url_id = db.one("SELECT id FROM player_urls WHERE episode_id = ? AND lang = ? AND url = ?",
                    (key["episode_id"], key["lang"], key["url"]))["id"]
    db.execute("UPDATE link_keys SET url_id = ? WHERE id = ?", (url_id, key_id))
    return url_id


def rebind_season(db: Database, site_season_id: int, now: int | None = None) -> int:
    """Après une (re)connaissance de la saison : recalcule l'épisode de chaque lien et range leurs
    URL déjà résolues. Retourne le nombre de liens rattachés à un épisode."""
    now = now or int(time.time())
    count = 0
    with db.transaction():
        keys = db.all("SELECT lk.id, lk.site_episode FROM link_keys lk JOIN site_langs sl ON sl.id = lk.site_lang_id "
                      "WHERE sl.site_season_id = ?", (site_season_id,))
        old_urls = {r["url_id"] for r in db.all(
            "SELECT lk.url_id FROM link_keys lk JOIN site_langs sl ON sl.id = lk.site_lang_id "
            "WHERE sl.site_season_id = ? AND lk.url_id IS NOT NULL", (site_season_id,))}
        cache: dict[int, int | None] = {}
        for key in keys:
            if key["site_episode"] not in cache:
                cache[key["site_episode"]] = episode_for(db, site_season_id, key["site_episode"])
            episode_id = cache[key["site_episode"]]
            db.execute("UPDATE link_keys SET episode_id = ?, url_id = NULL WHERE id = ?", (episode_id, key["id"]))
            if episode_id is not None:
                count += 1
                _attach_url(db, key["id"], now)
        # URL rangées sous l'ancienne œuvre que plus aucun lien ne donne : retirées (mauvais épisode).
        for url_id in old_urls:
            if db.one("SELECT 1 FROM link_keys WHERE url_id = ?", (url_id,)) is None:
                db.execute("DELETE FROM player_urls WHERE id = ?", (url_id,))
    return count


# --- Ce qu'on envoie aux clients -------------------------------------------------------------------

def urls_for_episode(db: Database, episode_id: int, lang: str, limit: int = 10):
    """URL à envoyer pour un épisode : lisibles, note > 0 ; la note d'abord, puis « encore sur le
    site », puis le dernier succès. Les URL disparues du site restent envoyées."""
    return db.all(
        "SELECT pu.id, pu.url, pu.host, pu.score, "
        "EXISTS (SELECT 1 FROM link_keys lk WHERE lk.url_id = pu.id AND lk.on_site = 1) AS on_site "
        "FROM player_urls pu WHERE pu.episode_id = ? AND pu.lang = ? AND pu.status = 'ok' AND pu.score > 0 "
        "ORDER BY pu.score DESC, on_site DESC, IFNULL(pu.last_ok, 0) DESC, pu.id LIMIT ?",
        (episode_id, lang, limit))


def unreadable_hosts(db: Database, limit: int = 50):
    """Lecteurs vus sur les sites mais que mp4mdl ne sait pas lire, avec leur nombre de liens (admin)."""
    rows = db.all("SELECT host, COUNT(*) AS links FROM link_keys WHERE host IS NOT NULL GROUP BY host "
                  "ORDER BY links DESC")
    return [dict(r) for r in rows if not is_supported(f"https://{r['host']}/")][:limit]
