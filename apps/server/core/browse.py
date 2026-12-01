"""Plan v3, étape 6 : ce que le site affiche, construit sur les franchises.

- Catalogue : une carte = une franchise visible (pas cachée, au moins une œuvre disponible sur un
  site, c'est-à-dire une saison de site reconnue). Les tags sont calculés sur ses œuvres.
- Fiche d'un anime = la franchise : saisons (TV), OAV / spéciaux, films, chacun par date de sortie.
- Planning : chaque ligne du planning pointe vers une page de site, donc vers sa franchise.

Les clients suivent une franchise ou une œuvre (étape 7) : les ID affichés sont ceux qu'ils gardent.
"""
from __future__ import annotations

import json
import time

from apps.server.core.catalog import (
    ADULT_SQL, DECADES, STATUSES, WEEKDAYS, _streaming_by_number, expand_langs, lang_group,  # noqa: F401
)
from apps.shared.db import Database

RECOGNIZED = "ss.match_state IN ('auto', 'admin')"
# Saisons de site reconnues qui donnent l'œuvre `{w}` (directement, ou épisode par épisode).
# Deux recherches indexées (site_seasons.media_id, episode_map.media_id) plutôt qu'un OR : avec un
# OR, SQLite relisait toutes les saisons de site pour chaque œuvre (catalogue en 6-8 s).
WORK_SEASONS = ("SELECT ss.id FROM site_seasons ss WHERE ss.media_id = {w} AND " + RECOGNIZED +
                " UNION SELECT em.site_season_id FROM episode_map em JOIN site_seasons ss ON ss.id = em.site_season_id "
                "WHERE em.media_id = {w} AND " + RECOGNIZED)
AVAILABLE_WORK = ("(EXISTS (SELECT 1 FROM site_seasons ss WHERE ss.media_id = {w} AND " + RECOGNIZED + ") "
                  "OR EXISTS (SELECT 1 FROM episode_map em JOIN site_seasons ss ON ss.id = em.site_season_id "
                  "WHERE em.media_id = {w} AND " + RECOGNIZED + "))")
VISIBLE = ("{f}.hidden = 0 AND EXISTS (SELECT 1 FROM works vw WHERE vw.franchise_id = {f}.id AND "
           + AVAILABLE_WORK.format(w="vw.media_id") + ")")
KIND_LABELS = {"tv": "Saison", "ova": "OAV", "special": "Spécial", "film": "Film"}
TYPES = {"tv": ("tv", "ova", "special"), "film": ("film",)}


def visible(alias: str = "f") -> str:
    return VISIBLE.format(f=alias)


# --- Catalogue -------------------------------------------------------------------------------------

def _filter(filters: dict, query: str = "") -> tuple[str, list]:
    where, params = visible("f"), []
    query = (query or "").strip()
    if query:
        like = f"%{query}%"
        where += (" AND (f.title LIKE ? OR EXISTS (SELECT 1 FROM works qw JOIN anilist_media qm ON qm.id = qw.media_id "
                  "WHERE qw.franchise_id = f.id AND (qm.title_romaji LIKE ? OR qm.title_english LIKE ? "
                  "OR qm.title_native LIKE ? OR qm.synonyms LIKE ?)))")
        params += [like] * 5
    kinds = [k for t in filters.get("types", ()) for k in TYPES[t]]
    langs = list(expand_langs(filters.get("langs", ())))
    if kinds or langs:
        # Une même œuvre qui a le type ET la langue (« un film en VF »).
        cond = [AVAILABLE_WORK.format(w="tw.media_id")]
        if kinds:
            cond.append(f"tw.kind IN ({','.join('?' * len(kinds))})")
            params += kinds
        if langs:
            cond.append("EXISTS (SELECT 1 FROM site_langs tl WHERE tl.site_season_id IN ("
                        + WORK_SEASONS.format(w="tw.media_id") + f") AND tl.lang IN ({','.join('?' * len(langs))}))")
            params += langs
        where += f" AND EXISTS (SELECT 1 FROM works tw WHERE tw.franchise_id = f.id AND {' AND '.join(cond)})"
    for genre in filters.get("genres", ()):
        where += (" AND EXISTS (SELECT 1 FROM works gw JOIN anilist_media gm ON gm.id = gw.media_id, "
                  "json_each(gm.genres) gj WHERE gw.franchise_id = f.id AND gj.value = ?)")
        params.append(genre)
    statuses = [v for key in filters.get("statuses", ()) for v in STATUSES[key]]
    if statuses:
        where += (" AND EXISTS (SELECT 1 FROM works sw JOIN anilist_media sm ON sm.id = sw.media_id "
                  f"WHERE sw.franchise_id = f.id AND sm.status IN ({','.join('?' * len(statuses))}))")
        params += statuses
    if filters.get("decades"):
        where += " AND (" + " OR ".join("IFNULL(cm.year, 0) BETWEEN ? AND ?" for _ in filters["decades"]) + ")"
        for key in filters["decades"]:
            params += list(DECADES[key])
    if filters.get("sources"):
        where += (" AND EXISTS (SELECT 1 FROM site_pages fp JOIN sources fs ON fs.id = fp.source_id "
                  f"WHERE fp.franchise_id = f.id AND fs.name IN ({','.join('?' * len(filters['sources']))}))")
        params += list(filters["sources"])
    if filters.get("airing"):
        where += (" AND EXISTS (SELECT 1 FROM planning ap JOIN site_pages app ON app.id = ap.site_page_id "
                  "WHERE app.franchise_id = f.id)")
    return where, params


FROM = "FROM franchises f LEFT JOIN anilist_media cm ON cm.id = f.cover_media_id"


def search(db: Database, query: str = "", limit: int = 48, offset: int = 0, filters: dict | None = None):
    filters = filters or {}
    where, params = _filter(filters, query)
    order = {"recent": "(SELECT MAX(rw.start_date) FROM works rw WHERE rw.franchise_id = f.id) DESC, f.title",
             "added": "f.id DESC"}.get(filters.get("sort"), "f.title COLLATE NOCASE")
    rows = db.all(
        f"SELECT f.id, f.title, cm.cover_url, cm.year, "
        "(SELECT GROUP_CONCAT(DISTINCT sl.lang) FROM works lw JOIN site_seasons ss ON " + RECOGNIZED + " AND "
        "(ss.media_id = lw.media_id) JOIN site_langs sl ON sl.site_season_id = ss.id WHERE lw.franchise_id = f.id) "
        "AS langs, (SELECT COUNT(*) > 0 FROM works aw JOIN anilist_media am ON am.id = aw.media_id "
        f"WHERE aw.franchise_id = f.id AND {ADULT_SQL}) AS adult "
        f"{FROM} WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?", (*params, limit, offset))
    total = db.one(f"SELECT COUNT(*) AS n {FROM} WHERE {where}", params)["n"]
    return [dict(r) for r in rows], total


def filtered_ids(db: Database, filters: dict, query: str = "") -> set[int] | None:
    """Franchises qui passent les filtres (pour le planning). None = aucun filtre."""
    from apps.server.core.catalog import has_filters
    franchise_filters = {**filters, "langs": (), "airing": False}
    if not (query.strip() or has_filters(franchise_filters)):
        return None
    where, params = _filter(franchise_filters, query)
    return {r["id"] for r in db.all(f"SELECT f.id {FROM} WHERE {where}", params)}


_tags_cache: dict = {"at": 0.0, "value": None}


def tag_counts(db: Database, ttl: int = 600) -> dict:
    """Choix de la colonne des tags, avec le nombre de franchises (en cache 10 min)."""
    if _tags_cache["value"] is not None and time.monotonic() - _tags_cache["at"] < ttl:
        return _tags_cache["value"]
    visible_ids = f"SELECT f.id FROM franchises f WHERE {visible('f')}"
    genres = db.all(
        "SELECT j.value AS name, COUNT(DISTINCT w.franchise_id) AS n FROM works w "
        "JOIN anilist_media m ON m.id = w.media_id, json_each(m.genres) j "
        f"WHERE w.franchise_id IN ({visible_ids}) GROUP BY j.value ORDER BY n DESC, j.value")
    lang_ids: dict[str, set] = {}
    for r in db.all("SELECT DISTINCT sl.lang, w.franchise_id FROM works w JOIN site_seasons ss ON " + RECOGNIZED +
                    f" AND ss.media_id = w.media_id JOIN site_langs sl ON sl.site_season_id = ss.id "
                    f"WHERE w.franchise_id IN ({visible_ids})"):
        lang_ids.setdefault(lang_group(r["lang"]), set()).add(r["franchise_id"])
    langs = [(name, len(ids)) for name, ids in sorted(lang_ids.items(), key=lambda kv: -len(kv[1]))]
    sources = db.all(
        "SELECT so.name AS name, COUNT(DISTINCT sp.franchise_id) AS n FROM site_pages sp "
        f"JOIN sources so ON so.id = sp.source_id WHERE sp.franchise_id IN ({visible_ids}) "
        "GROUP BY so.name ORDER BY n DESC")
    value = {"genres": [(r["name"], r["n"]) for r in genres if r["name"] != "Hentai"], "langs": langs,
             "sources": [(r["name"], r["n"]) for r in sources]}
    _tags_cache.update(at=time.monotonic(), value=value)
    return value


# --- Planning ----------------------------------------------------------------------------------------

def planning_week(db: Database, langs=(), franchise_ids: set[int] | None = None) -> dict[int, list]:
    """Planning par jour (0 = lundi … 7 = sans jour). Une carte par franchise et par jour, toutes
    langues et sources confondues. Les animes pas encore reconnus ne sont pas affichés."""
    rows = db.all(
        "SELECT p.*, so.name AS source_name, so.base_url, "
        f"CASE WHEN {visible('f')} THEN f.id END AS franchise_id, f.title AS franchise_title, cm.cover_url, "
        "(SELECT COUNT(*) > 0 FROM works aw JOIN anilist_media am ON am.id = aw.media_id "
        f" WHERE aw.franchise_id = f.id AND {ADULT_SQL}) AS adult "
        "FROM planning p JOIN sources so ON so.id = p.source_id "
        "LEFT JOIN site_pages sp ON sp.id = p.site_page_id LEFT JOIN franchises f ON f.id = sp.franchise_id "
        "LEFT JOIN anilist_media cm ON cm.id = f.cover_media_id "
        "ORDER BY p.weekday, p.release_ts IS NULL, p.release_ts, p.title")
    days: dict[int, list] = {d: [] for d in range(8)}
    cards: dict[tuple, dict] = {}
    for r in rows:
        if r["franchise_id"] is None:
            continue
        if langs and r["lang"] not in expand_langs(langs):
            continue
        if franchise_ids is not None and r["franchise_id"] not in franchise_ids:
            continue
        key = (r["weekday"], r["franchise_id"])
        card = cards.get(key)
        if card is None:
            card = {**dict(r), "langs": [], "sources": [], "slots": []}
            cards[key] = card
            days[r["weekday"]].append(card)
        if not card["image_url"] and r["image_url"]:
            card["image_url"] = r["image_url"]
        if r["lang"] not in card["langs"]:
            card["langs"].append(r["lang"])
            card["slots"].append({"lang": r["lang"], "release_ts": r["release_ts"]})
        if r["source_name"] not in card["sources"]:
            card["sources"].append(r["source_name"])
    return days


# --- Fiche d'un anime (la franchise) -------------------------------------------------------------------

def _work_langs(db: Database, media_id: int):
    """Langues d'une œuvre : épisodes connus, épisodes prêts (au moins une URL envoyable), URL."""
    return db.all(
        "SELECT sl.lang, COUNT(DISTINCT lk.episode_id) AS episodes, "
        "COUNT(DISTINCT CASE WHEN pu.status = 'ok' AND pu.score > 0 THEN lk.episode_id END) AS ready, "
        "COUNT(DISTINCT pu.id) AS links FROM link_keys lk JOIN site_langs sl ON sl.id = lk.site_lang_id "
        "JOIN work_episodes we ON we.id = lk.episode_id LEFT JOIN player_urls pu ON pu.id = lk.url_id "
        "WHERE we.media_id = ? GROUP BY sl.lang ORDER BY sl.lang", (media_id,))


def franchise_detail(db: Database, franchise_id: int) -> dict | None:
    franchise = db.one(f"SELECT f.* FROM franchises f WHERE f.id = ? AND {visible('f')}", (franchise_id,))
    if franchise is None:
        return None
    cover = db.one("SELECT * FROM anilist_media WHERE id = ?", (franchise["cover_media_id"],)) \
        if franchise["cover_media_id"] else None
    works = db.all(
        "SELECT w.*, m.title_english, m.title_romaji, m.title_native, m.format, m.year, m.episodes, m.cover_url, "
        "m.banner_url, m.status FROM works w LEFT JOIN anilist_media m ON m.id = w.media_id "
        f"WHERE w.franchise_id = ? AND {AVAILABLE_WORK.format(w='w.media_id')} "
        "ORDER BY CASE w.kind WHEN 'tv' THEN 0 WHEN 'ova' THEN 1 WHEN 'special' THEN 2 ELSE 3 END, "
        "w.start_date IS NULL, w.start_date, w.media_id", (franchise_id,))
    counters: dict[str, int] = {}
    entries = []
    variants: dict[int, list] = {}           # œuvre d'origine -> ses variantes (mini-épisodes, Kai…)
    # Deux œuvres avec le même titre anglais (Date A Bullet : « Dead or Bullet & Nightmare or Queen »
    # pour les deux films) : on prend leur titre romaji pour les distinguer.
    english = [w["title_english"] for w in works if w["title_english"]]
    for w in works:
        media = db.one("SELECT * FROM anilist_media WHERE id = ?", (w["media_id"],))
        if w["variant_of"]:
            langs = _work_langs(db, w["media_id"])
            variants.setdefault(w["variant_of"], []).append({
                "season": {"id": w["media_id"], "label": w["variant_label"] or "Variante", "kind": w["kind"],
                           "variant": True},
                "note": w["variant_note"], "parent_id": w["variant_of"], "langs": langs, "variants": [],
                "episode_count": max((l["episodes"] for l in langs), default=0), "media": media,
                "media_title": w["manual_title"] or (media["title_english"] or media["title_romaji"] if media else None)})
            continue
        counters[w["kind"]] = counters.get(w["kind"], 0) + 1
        if media is None:
            title = w["manual_title"]
        elif media["title_english"] and english.count(media["title_english"]) == 1:
            title = media["title_english"]
        else:
            title = media["title_romaji"] or media["title_english"]
        label = title if w["kind"] == "film" else f"{KIND_LABELS[w['kind']]} {counters[w['kind']]}"
        langs = _work_langs(db, w["media_id"])
        entries.append({"season": {"id": w["media_id"], "label": label, "kind": w["kind"]},
                        "langs": langs, "episode_count": max((l["episodes"] for l in langs), default=0),
                        "media": media, "media_title": title, "variants": []})
    by_id = {e["season"]["id"]: e for e in entries}
    variant_entries = []
    for parent_id, found in variants.items():
        parent = by_id.get(parent_id)
        for v in found:
            v["add_label"] = f"{parent['season']['label']} · {v['season']['label']}" if parent else v["season"]["label"]
            variant_entries.append(v)
        if parent is not None:
            parent["variants"] = found
        else:                                # saison d'origine pas (encore) sur un site : montrée seule
            entries.extend(found)
    sources = db.all(
        "SELECT sp.*, so.name AS source_name, so.base_url FROM site_pages sp JOIN sources so ON so.id = sp.source_id "
        "WHERE sp.franchise_id = ? ORDER BY so.name, sp.id", (franchise_id,))
    genres = []
    for w in works:
        media = db.one("SELECT genres FROM anilist_media WHERE id = ?", (w["media_id"],))
        for g in json.loads(media["genres"] or "[]") if media else []:
            if g not in genres:
                genres.append(g)
    series = {"id": franchise["id"], "title": franchise["title"],
              "cover_url": cover["cover_url"] if cover else None, "year": cover["year"] if cover else None,
              "description": cover["description"] if cover else None}
    # 18+ : même règle que le badge du catalogue (une œuvre adulte ou ecchi dans la franchise).
    adult = bool(db.one(f"SELECT EXISTS (SELECT 1 FROM works aw JOIN anilist_media am ON am.id = aw.media_id "
                        f"WHERE aw.franchise_id = ? AND {ADULT_SQL}) AS a", (franchise_id,))["a"])
    return {"series": series, "franchise": franchise, "sources": sources, "seasons": entries, "adult": adult,
            "variant_entries": variant_entries,
            "main_media": cover, "genres": genres}


def episodes_for(db: Database, media_id: int, lang: str) -> list[dict]:
    """Épisodes d'une œuvre dans une langue, l'état de leurs URL et les vignettes AniList."""
    media = db.one("SELECT * FROM anilist_media WHERE id = ?", (media_id,))
    extra = _streaming_by_number(media)
    rows = db.all(
        "SELECT we.id, we.number, we.title, COUNT(DISTINCT pu.id) AS links, "
        "COUNT(DISTINCT CASE WHEN pu.status = 'ok' AND pu.score > 0 THEN pu.id END) AS ready "
        "FROM work_episodes we JOIN link_keys lk ON lk.episode_id = we.id "
        "JOIN site_langs sl ON sl.id = lk.site_lang_id AND sl.lang = ? "
        "LEFT JOIN player_urls pu ON pu.episode_id = we.id AND pu.lang = sl.lang "
        "WHERE we.media_id = ? GROUP BY we.id ORDER BY we.number", (lang, media_id))
    return [{"id": r["id"], "number": r["number"], "links": r["links"], "ready": r["ready"] or 0,
             "title": r["title"] or (extra.get(r["number"]) or {}).get("title"),
             "thumbnail": (extra.get(r["number"]) or {}).get("thumbnail")} for r in rows]


def airing_works(db: Database, franchise_id: int) -> set[int]:
    """Œuvres de la franchise au planning (de nouveaux épisodes sortent)."""
    return {r["media_id"] for r in db.all(
        "SELECT DISTINCT ss.media_id FROM planning p JOIN site_pages sp ON sp.id = p.site_page_id "
        "JOIN site_seasons ss ON ss.site_page_id = sp.id JOIN site_langs sl ON sl.site_season_id = ss.id "
        "AND sl.path = p.season_path WHERE sp.franchise_id = ? AND ss.media_id IS NOT NULL", (franchise_id,))}
