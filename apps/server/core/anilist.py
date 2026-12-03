"""AniList côté serveur : client (fiches complètes), cache des fiches et des recherches, seuils.

Plan v3 : les franchises sont dans franchises.py, la reconnaissance des pages de site dans
recognize.py (qui note les candidats avec score_candidate : note sur 100, seuil auto / seuil de
vérification réglables dans l'admin).

Débit : AniList limite à ≈ 30-90 requêtes/min. Une requête toutes les 2,5 s, Retry-After
respecté, recherches en cache.
"""
from __future__ import annotations

import html
import json
import re
import time

from apps.shared.anilist import (  # noqa: F401  (réexportés : anciens imports du serveur)
    API_URL, KIND_FORMATS, MIN_INTERVAL, AniListError, RateLimited, base_name, media_titles, normalize,
    query_for, score_candidate, sequel_number, strip_sequel,
)
from apps.shared.anilist import AniListClient as _BaseClient
from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("anilist")

SEARCH_CACHE_TTL = 7 * 24 * 3600
DEFAULT_AUTO_THRESHOLD = 85
DEFAULT_REVIEW_THRESHOLD = 55

MEDIA_FIELDS = """
  id
  title { romaji english native }
  synonyms
  coverImage { extraLarge large }
  bannerImage
  description(asHtml: false)
  seasonYear
  startDate { year month day }
  format
  episodes
  status
  genres
  isAdult
  siteUrl
  averageScore
  studios(isMain: true) { nodes { name } }
  streamingEpisodes { title thumbnail }
  relations { edges { relationType(version: 2) node { id type format } } }
"""
DETAILS_VERSION = 7          # à augmenter quand MEDIA_FIELDS change : les fiches seront rafraîchies


class AniListClient(_BaseClient):
    """Client du serveur : fiches complètes (images, résumé, studios, relations…)."""
    fields = MEDIA_FIELDS


# --- Base ------------------------------------------------------------------------

def save_media(db: Database, media: dict, now: int | None = None) -> int:
    title = media.get("title") or {}
    cover = media.get("coverImage") or {}
    year = media.get("seasonYear") or (media.get("startDate") or {}).get("year")
    description = media.get("description")
    if description:
        description = re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", "\n", description))
        description = html.unescape(description).strip() or None   # &rsquo; &quot; …
    studios = [n.get("name") for n in ((media.get("studios") or {}).get("nodes") or []) if n.get("name")]
    streaming = [{"title": e.get("title"), "thumbnail": e.get("thumbnail")}
                 for e in (media.get("streamingEpisodes") or []) if e.get("title")]
    relations = [{"type": e.get("relationType"), "id": (e.get("node") or {}).get("id"),
                  "format": (e.get("node") or {}).get("format")}
                 for e in ((media.get("relations") or {}).get("edges") or [])
                 if (e.get("node") or {}).get("type") == "ANIME" and (e.get("node") or {}).get("id")]
    db.execute(
        "INSERT INTO anilist_media (id, title_romaji, title_english, title_native, synonyms, cover_url, banner_url, "
        "description, year, format, episodes, status, genres, site_url, average_score, studio, streaming_episodes, "
        "details_version, mal_id, updated_at, relations, is_adult, start_date) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
        "title_romaji = excluded.title_romaji, title_english = excluded.title_english, "
        "title_native = excluded.title_native, synonyms = excluded.synonyms, cover_url = excluded.cover_url, "
        "banner_url = excluded.banner_url, description = excluded.description, year = excluded.year, "
        "format = excluded.format, episodes = excluded.episodes, status = excluded.status, "
        "genres = excluded.genres, site_url = excluded.site_url, average_score = excluded.average_score, "
        "studio = excluded.studio, streaming_episodes = excluded.streaming_episodes, "
        "details_version = excluded.details_version, mal_id = excluded.mal_id, updated_at = excluded.updated_at, "
        "relations = excluded.relations, is_adult = excluded.is_adult, "
        "start_date = COALESCE(excluded.start_date, start_date)",
        (media["id"], title.get("romaji"), title.get("english"), title.get("native"),
         json.dumps(media.get("synonyms") or [], ensure_ascii=False),
         cover.get("extraLarge") or cover.get("large"), media.get("bannerImage"), description, year,
         media.get("format"), media.get("episodes"), media.get("status"),
         json.dumps(media.get("genres") or [], ensure_ascii=False), media.get("siteUrl"),
         media.get("averageScore"), ", ".join(studios) or None, json.dumps(streaming, ensure_ascii=False),
         DETAILS_VERSION, None, now or int(time.time()),   # mal_id : plus utilisé (AniList seulement)
         json.dumps(relations) if "relations" in media else None,
         1 if media.get("isAdult") or "Hentai" in (media.get("genres") or []) else 0,
         start_date(media.get("startDate"))),
    )
    return media["id"]


def start_date(date: dict | None) -> str | None:
    """startDate AniList -> « 2013-04-06 », « 2013-04 » ou « 2013 » (trie bien comme du texte)."""
    date = date or {}
    if not date.get("year"):
        return None
    text = f"{date['year']:04d}"
    if date.get("month"):
        text += f"-{date['month']:02d}"
        if date.get("day"):
            text += f"-{date['day']:02d}"
    return text


def cached_search(db: Database, client: AniListClient, text: str) -> list[int]:
    row = db.one("SELECT result_ids, fetched_at FROM anilist_searches WHERE query = ?", (text,))
    if row is not None and time.time() - row["fetched_at"] < SEARCH_CACHE_TTL:
        return json.loads(row["result_ids"])
    ids = [save_media(db, media) for media in client.search(text)]
    db.execute("INSERT INTO anilist_searches (query, result_ids, fetched_at) VALUES (?, ?, ?) "
               "ON CONFLICT(query) DO UPDATE SET result_ids = excluded.result_ids, fetched_at = excluded.fetched_at",
               (text, json.dumps(ids), int(time.time())))
    return ids


def cached_mal(db: Database, client: AniListClient, mal_id: int) -> int | None:
    """Fiche AniList (id) d'un id MyAnimeList, en cache comme les recherches (clé `mal:<id>`)."""
    key = f"mal:{int(mal_id)}"
    row = db.one("SELECT result_ids, fetched_at FROM anilist_searches WHERE query = ?", (key,))
    if row is not None and time.time() - row["fetched_at"] < SEARCH_CACHE_TTL:
        ids = json.loads(row["result_ids"])
        return ids[0] if ids else None
    media = client.media_by_mal(int(mal_id))
    ids = [save_media(db, media)] if media else []
    db.execute("INSERT INTO anilist_searches (query, result_ids, fetched_at) VALUES (?, ?, ?) "
               "ON CONFLICT(query) DO UPDATE SET result_ids = excluded.result_ids, fetched_at = excluded.fetched_at",
               (key, json.dumps(ids), int(time.time())))
    return ids[0] if ids else None


def best_title(media) -> str | None:
    return media["title_english"] or media["title_romaji"] or media["title_native"]


def _thresholds(db: Database) -> tuple[int, int]:
    from apps.server.core.db import get_setting
    try:
        return (int(get_setting(db, "anilist_auto_threshold", str(DEFAULT_AUTO_THRESHOLD))),
                int(get_setting(db, "anilist_review_threshold", str(DEFAULT_REVIEW_THRESHOLD))))
    except ValueError:
        return DEFAULT_AUTO_THRESHOLD, DEFAULT_REVIEW_THRESHOLD


