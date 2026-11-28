"""Catalogue en base (D25) : enregistrement de ce que les scrapers trouvent, et lecture pour le site."""
from __future__ import annotations

import json
import re
import time
import unicodedata

from apps.server.scrapers.base import PlanningItem, SeasonLangPage, SeasonRef, SeriesDetails
from apps.shared.db import Database


def normalize_title(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def source_row(db: Database, name: str):
    return db.one("SELECT * FROM sources WHERE name = ?", (name,))


# --- Écriture -------------------------------------------------------------------

def upsert_series(db: Database, source_id: int, details: SeriesDetails) -> tuple[int, int]:
    """Une fiche de source = une série (v1, sans fusion). Retourne (series_id, source_entry_id).

    Le titre de la source n'est qu'un nom provisoire : il n'écrase jamais celui d'AniList (D32).
    """
    now = int(time.time())
    with db.transaction():
        entry = db.one("SELECT id, series_id FROM source_entries WHERE source_id = ? AND source_key = ?",
                       (source_id, details.key))
        if entry is None:
            series_id = db.execute(
                "INSERT INTO series (title, title_norm, updated_at) VALUES (?, ?, ?)",
                (details.title, normalize_title(details.title), now),
            ).lastrowid
            entry_id = db.execute(
                "INSERT INTO source_entries (source_id, series_id, source_key, title, path, last_crawled, crawl_status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'ok')",
                (source_id, series_id, details.key, details.title, details.path, now),
            ).lastrowid
        else:
            series_id, entry_id = entry["series_id"], entry["id"]
            db.execute(
                "UPDATE series SET title = ?, title_norm = ?, updated_at = ? WHERE id = ? AND anilist_id IS NULL",
                (details.title, normalize_title(details.title), now, series_id),
            )
            db.execute("UPDATE source_entries SET title = ?, path = ?, last_crawled = ?, crawl_status = 'ok' WHERE id = ?",
                       (details.title, details.path, now, entry_id))
    return series_id, entry_id


def mark_entry_gone(db: Database, source_id: int, key: str) -> None:
    db.execute("UPDATE source_entries SET crawl_status = 'gone', last_crawled = ? "
               "WHERE source_id = ? AND source_key = ?", (int(time.time()), source_id, key))


def _season_for(db: Database, series_id: int, entry_id: int, season: SeasonRef, path: str) -> int:
    """Saison de la série qui reçoit cette page.

    - Page déjà connue (même chemin) : on garde sa saison. Indispensable après une fusion (D34) :
      la « saison 1 » d'une 2e fiche Anime-Sama peut être la saison 3 de la série.
    - Une autre langue de la même saison de site (même chemin sans la langue) : même saison.
    - Sinon, par numéro. Si ce numéro est déjà pris par une saison venue d'une AUTRE fiche
      (série fusionnée), on prend le prochain numéro libre au lieu de mélanger deux œuvres.
    """
    known = db.one("SELECT season_id FROM source_seasons WHERE source_entry_id = ? AND path = ?", (entry_id, path))
    if known is not None:
        return known["season_id"]
    sibling = db.one("SELECT season_id FROM source_seasons WHERE source_entry_id = ? AND path LIKE ?",
                     (entry_id, path.rsplit("/", 1)[0] + "/%"))
    if sibling is not None:
        return sibling["season_id"]
    existing = db.one("SELECT id FROM seasons WHERE series_id = ? AND number = ? AND kind = 'tv'",
                      (series_id, season.number))
    if existing is None:
        return db.execute("INSERT INTO seasons (series_id, number, kind, label) VALUES (?, ?, 'tv', ?)",
                          (series_id, season.number, f"Saison {season.number}")).lastrowid
    from_other_entry = db.one(
        "SELECT 1 FROM source_seasons WHERE season_id = ? AND source_entry_id != ?", (existing["id"], entry_id))
    from_this_entry = db.one(
        "SELECT 1 FROM source_seasons WHERE season_id = ? AND source_entry_id = ?", (existing["id"], entry_id))
    if from_other_entry and not from_this_entry:
        number = db.one("SELECT MAX(number) + 1 AS n FROM seasons WHERE series_id = ?", (series_id,))["n"]
        return db.execute("INSERT INTO seasons (series_id, number, kind, label) VALUES (?, ?, 'tv', ?)",
                          (series_id, number, f"Saison {number}")).lastrowid
    return existing["id"]


def store_season_lang(db: Database, series_id: int, entry_id: int, season: SeasonRef,
                      page: SeasonLangPage, offset: int) -> dict:
    """Enregistre une saison × langue et ses liens à résoudre.

    - Liens nouveaux : `pending`, note 5 (D29).
    - Liens déjà connus : gardent leur note et leur URL ; s'ils étaient `stale`, ils reviennent.
    - Liens qui ont disparu de la page : `stale` (envoyés en dernier, pas supprimés) — D21.
    """
    now = int(time.time())
    stats = {"episodes": page.episode_count, "new_links": 0, "stale_links": 0}
    with db.transaction():
        season_id = _season_for(db, series_id, entry_id, season, page.path)
        db.execute(
            "INSERT INTO source_seasons (source_entry_id, season_id, lang, path, part, episode_offset, jeton, "
            "episode_count, last_crawled) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(source_entry_id, path) DO UPDATE SET season_id = excluded.season_id, "
            "lang = excluded.lang, part = excluded.part, episode_offset = excluded.episode_offset, "
            "jeton = COALESCE(excluded.jeton, jeton), episode_count = excluded.episode_count, "
            "last_crawled = excluded.last_crawled",
            (entry_id, season_id, page.lang, page.path, season.part, offset, page.jeton,
             page.episode_count, now),
        )
        source_season_id = db.one("SELECT id FROM source_seasons WHERE source_entry_id = ? AND path = ?",
                                  (entry_id, page.path))["id"]

        seen = []
        for index, refs in enumerate(page.episodes):
            number = offset + index + 1
            db.execute("INSERT INTO episodes (season_id, number) VALUES (?, ?) "
                       "ON CONFLICT(season_id, number) DO NOTHING", (season_id, number))
            episode_id = db.one("SELECT id FROM episodes WHERE season_id = ? AND number = ?",
                                (season_id, number))["id"]
            for ref in refs:
                seen.append(ref.link_key)
                db.execute(
                    "INSERT INTO episode_links (episode_id, source_season_id, lang, host, link_key) "
                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT(source_season_id, link_key) DO UPDATE SET "
                    "episode_id = excluded.episode_id, host = excluded.host, "
                    "status = CASE WHEN status = 'stale' THEN (CASE WHEN url IS NULL THEN 'pending' ELSE 'ok' END) "
                    "ELSE status END",
                    (episode_id, source_season_id, page.lang, ref.host, ref.link_key),
                )
        stats["new_links"] = db.one(
            "SELECT COUNT(*) AS n FROM episode_links WHERE source_season_id = ? AND attempts = 0 "
            "AND status = 'pending'", (source_season_id,))["n"]
        if seen:
            placeholders = ",".join("?" * len(seen))
            stats["stale_links"] = db.execute(
                f"UPDATE episode_links SET status = 'stale' WHERE source_season_id = ? AND status != 'stale' "
                f"AND link_key NOT IN ({placeholders})",
                (source_season_id, *seen),
            ).rowcount
        else:
            stats["stale_links"] = db.execute(
                "UPDATE episode_links SET status = 'stale' WHERE source_season_id = ? AND status != 'stale'",
                (source_season_id,),
            ).rowcount
    return stats


def prune_seasons(db: Database, entry_id: int, kept_paths: set[str]) -> int:
    """Supprime les saisons × langues de cette fiche qui n'existent plus sur le site
    (saison retirée ou masquée), puis les saisons qui n'ont plus aucune source."""
    removed = 0
    with db.transaction():
        touched = set()
        for row in db.all("SELECT id, path, season_id FROM source_seasons WHERE source_entry_id = ?", (entry_id,)):
            if row["path"] not in kept_paths:
                db.execute("DELETE FROM source_seasons WHERE id = ?", (row["id"],))
                touched.add(row["season_id"])
                removed += 1
        for season_id in touched:
            if db.one("SELECT 1 FROM source_seasons WHERE season_id = ?", (season_id,)) is None:
                db.execute("DELETE FROM seasons WHERE id = ?", (season_id,))
    return removed


def store_planning(db: Database, source_id: int, items: list[PlanningItem]) -> list[str]:
    """Remplace le planning de la source. Retourne les clés d'animes encore inconnus du catalogue."""
    now = int(time.time())
    missing = []
    with db.transaction():
        db.execute("DELETE FROM planning WHERE source_id = ?", (source_id,))
        for item in items:
            entry = db.one("SELECT id FROM source_entries WHERE source_id = ? AND source_key = ?",
                           (source_id, item.key))
            if entry is None:
                if item.key not in missing:
                    missing.append(item.key)
                continue
            label = item.season_path.rstrip("/").split("/")[-2] if item.season_path.count("/") >= 3 else ""
            db.execute(
                "INSERT OR IGNORE INTO planning (source_id, source_entry_id, weekday, lang, label, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (source_id, entry["id"], item.weekday, item.lang, label, now),
            )
    return missing


# --- Lecture (site) -------------------------------------------------------------------

def search_series(db: Database, query: str = "", limit: int = 48, offset: int = 0):
    norm = normalize_title(query)
    params: list = []
    where = "EXISTS (SELECT 1 FROM source_entries se WHERE se.series_id = s.id AND se.crawl_status != 'gone')"
    if norm:
        where += " AND s.title_norm LIKE ?"
        params.append(f"%{norm}%")
    rows = db.all(
        f"SELECT s.id, s.title, s.cover_url, s.year FROM series s WHERE {where} "
        "ORDER BY s.title_norm LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    total = db.one(f"SELECT COUNT(*) AS n FROM series s WHERE {where}", params)["n"]
    return rows, total


def series_detail(db: Database, series_id: int) -> dict | None:
    series = db.one("SELECT * FROM series WHERE id = ?", (series_id,))
    if series is None:
        return None
    sources = db.all(
        "SELECT se.*, so.name AS source_name, so.base_url FROM source_entries se "
        "JOIN sources so ON so.id = se.source_id WHERE se.series_id = ?", (series_id,))
    seasons = []
    for season in db.all("SELECT * FROM seasons WHERE series_id = ? AND kind = 'tv' AND hidden = 0 ORDER BY number",
                         (series_id,)):
        langs = db.all(
            "SELECT el.lang, COUNT(DISTINCT e.id) AS episodes, "
            "COUNT(DISTINCT CASE WHEN el.status = 'ok' AND el.score > 0 THEN e.id END) AS ready, "
            "COUNT(el.id) AS links FROM episodes e JOIN episode_links el ON el.episode_id = e.id "
            "WHERE e.season_id = ? AND el.status != 'stale' GROUP BY el.lang ORDER BY el.lang",
            (season["id"],),
        )
        count = db.one("SELECT COUNT(*) AS n FROM episodes WHERE season_id = ?", (season["id"],))["n"]
        media = None
        if season["anilist_id"] and season["anilist_status"] in ("matched", "manual"):
            media = db.one("SELECT * FROM anilist_media WHERE id = ?", (season["anilist_id"],))
        seasons.append({"season": season, "langs": langs, "episode_count": count, "media": media,
                        "media_title": (media["title_english"] or media["title_romaji"]) if media else None})
    main_media = db.one("SELECT * FROM anilist_media WHERE id = ?", (series["anilist_id"],)) if series["anilist_id"] else None
    genres = json.loads(main_media["genres"]) if main_media else []
    return {"series": series, "sources": sources, "seasons": seasons, "main_media": main_media, "genres": genres}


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


def episodes_for(db: Database, season_id: int, lang: str) -> list[dict]:
    """Épisodes d'une saison dans une langue, avec l'état de leurs liens et les vignettes AniList."""
    season = db.one("SELECT * FROM seasons WHERE id = ?", (season_id,))
    if season is None:
        return []
    media = db.one("SELECT * FROM anilist_media WHERE id = ?", (season["anilist_id"],)) \
        if season["anilist_id"] and season["anilist_status"] in ("matched", "manual") else None
    extra = _streaming_by_number(media)
    rows = db.all(
        "SELECT e.id, e.number, e.title, COUNT(el.id) AS links, "
        "SUM(CASE WHEN el.status = 'ok' AND el.score > 0 THEN 1 ELSE 0 END) AS ready "
        "FROM episodes e JOIN episode_links el ON el.episode_id = e.id AND el.lang = ? AND el.status != 'stale' "
        "WHERE e.season_id = ? GROUP BY e.id ORDER BY e.number", (lang, season_id))
    return [{
        "id": r["id"], "number": r["number"], "links": r["links"], "ready": r["ready"] or 0,
        "title": r["title"] or (extra.get(r["number"]) or {}).get("title"),
        "thumbnail": (extra.get(r["number"]) or {}).get("thumbnail"),
    } for r in rows]
