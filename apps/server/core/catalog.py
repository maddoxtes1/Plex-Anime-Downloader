"""Catalogue (plan v3) : ce qui reste commun une fois l'ancien catalogue (séries / saisons) retiré.

- le planning des sites (chaque ligne pointe vers sa page de site, donc sa franchise) ;
- les filtres du catalogue (lus dans l'URL), communs au catalogue et au planning ;
- le curseur des crawlers, les vignettes d'épisodes AniList.
Le catalogue lui-même : sites.py (pages des sites), franchises.py, recognize.py, browse.py.
"""
from __future__ import annotations

import json
import re
import time

from apps.server.scrapers.base import PlanningItem
from apps.shared.db import Database


_LANG_PARAM = re.compile(r"([?&])lang=[^&]*")


def without_lang(path: str) -> str:
    """Chemin d'une saison sans sa langue : `/catalogue/x/saison1/vostfr` -> `/catalogue/x/saison1`,
    `/anime/x?s=1&lang=vf&anime_id=3` -> `/anime/x?s=1&lang=&anime_id=3` (FrAnime)."""
    if "?" in path and "lang=" in path:
        return _LANG_PARAM.sub(r"lang=", path)
    return path.rsplit("/", 1)[0]



def store_planning(db: Database, source_id: int, items: list[PlanningItem]) -> list[str]:
    """Remplace le planning de la source (tous les animes, connus ou pas, D36). Chaque ligne pointe
    vers sa page de site (donc sa franchise). Retourne les clés d'animes encore inconnus (à crawler
    en priorité)."""
    now = int(time.time())
    missing = []
    with db.transaction():
        db.execute("DELETE FROM planning WHERE source_id = ?", (source_id,))
        for item in items:
            page = db.one("SELECT id FROM site_pages WHERE source_id = ? AND key = ?", (source_id, item.key))
            if page is None and item.key not in missing:
                missing.append(item.key)
            db.execute(
                "INSERT INTO planning (source_id, source_key, weekday, lang, title, season_path, release_ts, "
                "fetched_at, image_url, season_label, episode, site_page_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (source_id, item.key, item.weekday, item.lang, item.title, item.season_path, item.release_ts, now,
                 item.image_url, item.season_label, item.episode, page["id"] if page else None),
            )
    return missing


WEEKDAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche", "sans_jour"]


# --- Catalogue et planning : filtres ---------------------------------------------------------

TYPES = {"tv": ("tv", "ova", "special"), "film": ("film",)}   # tag du site -> catégories de saison
SORTS = ("title", "recent", "added")
STATUSES = {"releasing": ("RELEASING",), "finished": ("FINISHED",), "upcoming": ("NOT_YET_RELEASED",)}
DECADES = {"2020": (2020, 2029), "2010": (2010, 2019), "2000": (2000, 2009), "1990": (1990, 1999),
           "older": (0, 1989)}
MAX_GENRES = 8
# Affiche floutée : 18+ d'AniList (isAdult / Hentai) ou genre Ecchi (contenu limite).
ADULT_SQL = "(am.is_adult = 1 OR am.genres LIKE '%\"Ecchi\"%')"
# Un seul tag pour les variantes d'une langue : VF1 / VF2 = autre doublage, mais toujours de la VF.
LANG_GROUPS = {"vf": ("vf", "vf1", "vf2")}


def lang_group(lang: str) -> str:
    return next((root for root, members in LANG_GROUPS.items() if lang in members), lang)


def expand_langs(langs) -> tuple[str, ...]:
    return tuple(dict.fromkeys(m for lang in langs for m in LANG_GROUPS.get(lang, (lang,))))
_LANG = re.compile(r"^[a-z0-9]{1,8}$")


def clean_filters(args) -> dict:
    """Filtres lus dans l'URL (`type=film&lang=vf&genre=Action&status=releasing&decade=2010&source=franime`).
    Les valeurs inconnues sont ignorées."""
    def many(name, allowed=None, limit=10):
        values = [v for v in args.getlist(name) if isinstance(v, str) and v][:limit]
        return tuple(dict.fromkeys(v for v in values if allowed is None or v in allowed))
    sort = args.get("sort") or "title"
    return {"types": many("type", TYPES), "langs": tuple(v for v in many("lang") if _LANG.match(v)),
            "genres": tuple(g[:40] for g in many("genre", limit=MAX_GENRES)),
            "statuses": many("status", STATUSES), "decades": many("decade", DECADES),
            "sources": tuple(v[:40] for v in many("source", limit=5)),
            "airing": args.get("airing") == "1", "sort": sort if sort in SORTS else "title"}


def has_filters(filters: dict) -> bool:
    return any(filters.get(k) for k in ("types", "langs", "genres", "statuses", "decades", "sources", "airing"))


def crawler_cursor(row) -> dict:
    try:
        data = json.loads(row["cursor_json"] or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


_EPISODE_NUMBER = re.compile(r"(?:episode|épisode|ep\.?)\s*(\d+)", re.I)


def _streaming_by_number(media) -> dict[int, dict]:
    """Vignettes AniList (`streamingEpisodes`, souvent « Episode 3 - Titre ») rangées par numéro."""
    if media is None:
        return {}
    try:
        items = json.loads(media["streaming_episodes"] or "[]")
    except (ValueError, IndexError, KeyError):
        return {}
    found = {}
    for index, item in enumerate(items):
        match = _EPISODE_NUMBER.search(item.get("title") or "")
        number = int(match.group(1)) if match else index + 1
        title = re.sub(r"^(?:episode|épisode)\s*\d+\s*[-:–]\s*", "", item.get("title") or "", flags=re.I).strip()
        found.setdefault(number, {"title": title or None, "thumbnail": item.get("thumbnail")})
    return found
