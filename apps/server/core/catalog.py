"""Catalogue en base (D25) : enregistrement de ce que les scrapers trouvent, et lecture pour le site."""
from __future__ import annotations

import json
import re
import time
import unicodedata

from apps.server.scrapers.base import PlanningItem, SeasonLangPage, SeasonRef, SeriesDetails
from apps.shared.db import Database
from apps.shared.hosts import is_supported_host


# --- Règle « affichable » (D38) ---------------------------------------------------------
# Une saison est affichable si elle est associée à AniList, non masquée, et a au moins un
# épisode avec un lien encore présent sur le site. Une série est affichable si elle est
# indexée, encore présente sur un site, et a au moins une saison affichable.
# C'est LA règle unique : catalogue, recherche, planning et fiche s'en servent tous.
VISIBLE_SEASON_SQL = (
    "{s}.anilist_status IN ('matched', 'manual') AND {s}.hidden = 0 "
    "AND EXISTS (SELECT 1 FROM episodes ve JOIN episode_links vl ON vl.episode_id = ve.id "
    "WHERE ve.season_id = {s}.id AND vl.status != 'stale')"
)


def visible_season(alias: str) -> str:
    return VISIBLE_SEASON_SQL.format(s=alias)


def visible_series(alias: str) -> str:
    return (f"{alias}.anilist_id IS NOT NULL "
            f"AND EXISTS (SELECT 1 FROM source_entries vse WHERE vse.series_id = {alias}.id AND vse.crawl_status != 'gone') "
            f"AND EXISTS (SELECT 1 FROM seasons vs WHERE vs.series_id = {alias}.id AND {visible_season('vs')})")


def hidden_by_rule(db: Database) -> dict:
    """Pour l'admin : combien de séries / saisons sont cachées et pourquoi."""
    return {
        "not_indexed": db.one("SELECT COUNT(*) AS n FROM series WHERE anilist_id IS NULL")["n"],
        "no_visible_season": db.one(
            f"SELECT COUNT(*) AS n FROM series s WHERE s.anilist_id IS NOT NULL AND NOT ({visible_series('s')})")["n"],
        "visible": db.one(f"SELECT COUNT(*) AS n FROM series s WHERE {visible_series('s')}")["n"],
    }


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


KIND_ORDER = "CASE {s}.kind WHEN 'tv' THEN 0 WHEN 'ova' THEN 1 WHEN 'special' THEN 2 ELSE 3 END"
LABELS = {"tv": "Saison", "ova": "OAV", "film": "Film", "special": "Spécial"}


def season_label(kind: str, number: int) -> str:
    return f"{LABELS.get(kind, 'Saison')} {number}"


_LANG_PARAM = re.compile(r"([?&])lang=[^&]*")


def without_lang(path: str) -> str:
    """Chemin d'une saison sans sa langue : `/catalogue/x/saison1/vostfr` -> `/catalogue/x/saison1`,
    `/anime/x?s=1&lang=vf&anime_id=3` -> `/anime/x?s=1&lang=&anime_id=3` (FrAnime)."""
    if "?" in path and "lang=" in path:
        return _LANG_PARAM.sub(r"lang=", path)
    return path.rsplit("/", 1)[0]


def _season_for(db: Database, series_id: int, entry_id: int, season: SeasonRef, path: str) -> int:
    """Saison de la série qui reçoit cette page.

    - Page déjà connue (même chemin) : on garde sa saison. Indispensable après une fusion (D34) :
      la « saison 1 » d'une 2e fiche Anime-Sama peut être la saison 3 de la série.
    - Une autre langue de la même saison de site (même chemin sans la langue) : même saison.
    - Sinon, par numéro. Si ce numéro est déjà pris par une saison venue d'une AUTRE fiche
      (série fusionnée), on prend le prochain numéro libre au lieu de mélanger deux œuvres.
    """
    kind = getattr(season, "kind", "tv")
    label = season_label(kind, season.number)
    known = db.one("SELECT season_id FROM source_seasons WHERE source_entry_id = ? AND path = ?", (entry_id, path))
    if known is not None:
        # Page déjà connue mais rangée dans une autre catégorie (avant D53) : on la reclasse.
        current = db.one("SELECT id, kind, number FROM seasons WHERE id = ?", (known["season_id"],))
        if current is not None and current["kind"] != kind and db.one(
                "SELECT 1 FROM seasons WHERE series_id = ? AND number = ? AND kind = ?",
                (series_id, current["number"], kind)) is None:
            db.execute("UPDATE seasons SET kind = ?, label = ? WHERE id = ?",
                       (kind, season_label(kind, current["number"]), current["id"]))
        return known["season_id"]
    base = without_lang(path)
    for sibling in db.all("SELECT season_id, path FROM source_seasons WHERE source_entry_id = ?", (entry_id,)):
        if without_lang(sibling["path"]) == base:
            return sibling["season_id"]
    existing = db.one("SELECT id FROM seasons WHERE series_id = ? AND number = ? AND kind = ?",
                      (series_id, season.number, kind))
    if existing is None:
        return db.execute("INSERT INTO seasons (series_id, number, kind, label) VALUES (?, ?, ?, ?)",
                          (series_id, season.number, kind, label)).lastrowid
    from_other_entry = db.one(
        "SELECT 1 FROM source_seasons WHERE season_id = ? AND source_entry_id != ?", (existing["id"], entry_id))
    from_this_entry = db.one(
        "SELECT 1 FROM source_seasons WHERE season_id = ? AND source_entry_id = ?", (existing["id"], entry_id))
    if from_other_entry and not from_this_entry:
        number = db.one("SELECT MAX(number) + 1 AS n FROM seasons WHERE series_id = ? AND kind = ?",
                        (series_id, kind))["n"]
        return db.execute("INSERT INTO seasons (series_id, number, kind, label) VALUES (?, ?, ?, ?)",
                          (series_id, number, kind, season_label(kind, number))).lastrowid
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
                if not is_supported_host(ref.host):
                    continue                 # l'ancien catalogue ne garde que les lecteurs lisibles (D5)
                seen.append(ref.link_key)
                db.execute(
                    "INSERT INTO episode_links (episode_id, source_season_id, lang, host, link_key, created_at) "
                    "VALUES (?, ?, ?, ?, ?, CAST(strftime('%s', 'now') AS INTEGER)) ON CONFLICT(source_season_id, link_key) DO UPDATE SET "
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


def old_url_finder(db: Database, entry_id: int, path: str):
    """Plan v3, transition : URL déjà résolue dans l'ancien catalogue pour un lien de cette page
    (évite de redemander au site les liens déjà connus)."""
    def find(link_key: str):
        row = db.one("SELECT el.url FROM episode_links el JOIN source_seasons ss ON ss.id = el.source_season_id "
                     "WHERE ss.source_entry_id = ? AND ss.path = ? AND el.link_key = ? AND el.url IS NOT NULL",
                     (entry_id, path, link_key))
        return row["url"] if row else None
    return find


def mark_old_links_resolved(db: Database, source_id: int, season_path: str, link_key: str, url: str) -> int:
    """Plan v3, transition : une URL trouvée par la nouvelle file sert aussi à l'ancien catalogue."""
    rows = db.all("SELECT el.id FROM episode_links el JOIN source_seasons ss ON ss.id = el.source_season_id "
                  "JOIN source_entries se ON se.id = ss.source_entry_id "
                  "WHERE se.source_id = ? AND ss.path = ? AND el.link_key = ?", (source_id, season_path, link_key))
    from apps.server.core import links
    for row in rows:
        links.mark_ok(db, row["id"], url)
    return len(rows)


def drop_if_empty(db: Database, series_id: int) -> bool:
    """Une série sans aucune saison (films / OAV seulement, ignorés en v1) n'a rien à télécharger :
    on la retire du catalogue. Le crawler la recréera si une vraie saison apparaît sur le site."""
    if db.one("SELECT 1 FROM seasons WHERE series_id = ?", (series_id,)) is not None:
        return False
    db.execute("DELETE FROM series WHERE id = ?", (series_id,))
    return True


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
    """Remplace le planning de la source (tous les animes, connus ou pas, D36).
    Retourne les clés d'animes encore inconnus du catalogue (à crawler en priorité)."""
    now = int(time.time())
    missing = []
    with db.transaction():
        db.execute("DELETE FROM planning WHERE source_id = ?", (source_id,))
        for item in items:
            entry = db.one("SELECT id FROM source_entries WHERE source_id = ? AND source_key = ?",
                           (source_id, item.key))
            if entry is None and item.key not in missing:
                missing.append(item.key)
            db.execute(
                "INSERT INTO planning (source_id, source_key, source_entry_id, weekday, lang, title, season_path, "
                "release_ts, fetched_at, image_url, season_label, episode, site_page_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "(SELECT id FROM site_pages WHERE source_id = ? AND key = ?))",   # plan v3 : page du site
                (source_id, item.key, entry["id"] if entry else None, item.weekday, item.lang, item.title,
                 item.season_path, item.release_ts, now, item.image_url, item.season_label, item.episode,
                 source_id, item.key),
            )
    return missing


def link_planning_entries(db: Database, source_id: int, key: str, entry_id: int) -> None:
    """Un anime du planning vient d'entrer au catalogue : on relie ses lignes de planning."""
    db.execute("UPDATE planning SET source_entry_id = ? WHERE source_id = ? AND source_key = ? "
               "AND source_entry_id IS NULL", (entry_id, source_id, key))


WEEKDAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche", "sans_jour"]


def planning_week(db: Database, indexed_only: bool = True, langs=(), series_ids: set[int] | None = None
                  ) -> dict[int, list]:
    """Planning groupé par jour (0 = lundi … 6 = dimanche, 7 = sans jour), trié par heure.
    Un même anime (même série, même langue, même jour) n'apparaît qu'une fois, toutes sources confondues."""
    rows = db.all(
        "SELECT p.*, so.name AS source_name, so.base_url, "
        f"CASE WHEN {visible_series('s')} THEN se.series_id END AS series_id, "   # seulement si affichable (D38)
        f"CASE WHEN {visible_series('s')} THEN s.title END AS series_title, s.cover_url, "
        "(SELECT COUNT(*) > 0 FROM seasons ak JOIN anilist_media am ON am.id = ak.anilist_id "
        f" WHERE ak.series_id = s.id AND {ADULT_SQL}) AS adult "
        "FROM planning p JOIN sources so ON so.id = p.source_id "
        "LEFT JOIN source_entries se ON se.id = p.source_entry_id LEFT JOIN series s ON s.id = se.series_id "
        "ORDER BY p.weekday, p.release_ts IS NULL, p.release_ts, p.title")
    days: dict[int, list] = {d: [] for d in range(8)}
    cards: dict[tuple, dict] = {}
    for r in rows:
        if indexed_only and r["series_id"] is None:
            continue          # pas encore indexé : gardé en base, affiché dès qu'il l'est (D37)
        if langs and r["lang"] not in expand_langs(langs):
            continue
        if series_ids is not None and r["series_id"] not in series_ids:
            continue
        # Une carte par anime et par jour : VF et VOSTFR (et les sources) regroupées.
        key = (r["weekday"], r["series_id"] or f"{r['source_name']}:{r['source_key']}")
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



# --- Lecture (site) -------------------------------------------------------------------

# --- Catalogue et planning : filtres (refonte de l'interface) ---------------------------------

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


def _series_filter(filters: dict, query: str = "") -> tuple[str, list]:
    where, params = visible_series("s"), []
    norm = normalize_title(query)
    if norm:
        where += " AND s.title_norm LIKE ?"
        params.append(f"%{norm}%")
    kinds = [k for t in filters.get("types", ()) for k in TYPES[t]]
    langs = list(expand_langs(filters.get("langs", ())))
    if kinds or langs:
        # Une même saison qui a la catégorie ET la langue (« un film en VF »).
        cond = [visible_season("fk")]
        if kinds:
            cond.append(f"fk.kind IN ({','.join('?' * len(kinds))})")
            params.extend(kinds)
        if langs:
            cond.append(f"EXISTS (SELECT 1 FROM source_seasons fl WHERE fl.season_id = fk.id "
                        f"AND fl.lang IN ({','.join('?' * len(langs))}))")
            params.extend(langs)
        where += f" AND EXISTS (SELECT 1 FROM seasons fk WHERE fk.series_id = s.id AND {' AND '.join(cond)})"
    for genre in filters.get("genres", ()):
        where += (" AND EXISTS (SELECT 1 FROM seasons fg JOIN anilist_media fm ON fm.id = fg.anilist_id, "
                  "json_each(fm.genres) fj WHERE fg.series_id = s.id AND fj.value = ?)")
        params.append(genre)
    statuses = [v for key in filters.get("statuses", ()) for v in STATUSES[key]]
    if statuses:
        where += (" AND EXISTS (SELECT 1 FROM seasons fs JOIN anilist_media fsm ON fsm.id = fs.anilist_id "
                  f"WHERE fs.series_id = s.id AND fsm.status IN ({','.join('?' * len(statuses))}))")
        params.extend(statuses)
    if filters.get("decades"):
        where += " AND (" + " OR ".join("s.year BETWEEN ? AND ?" for _ in filters["decades"]) + ")"
        for key in filters["decades"]:
            params.extend(DECADES[key])
    if filters.get("sources"):
        where += (" AND EXISTS (SELECT 1 FROM source_entries fe JOIN sources fso ON fso.id = fe.source_id "
                  f"WHERE fe.series_id = s.id AND fe.crawl_status != 'gone' "
                  f"AND fso.name IN ({','.join('?' * len(filters['sources']))}))")
        params.extend(filters["sources"])
    if filters.get("airing"):
        where += (" AND EXISTS (SELECT 1 FROM planning fp JOIN source_entries fe ON fe.id = fp.source_entry_id "
                  "WHERE fe.series_id = s.id)")
    return where, params


def search_series(db: Database, query: str = "", limit: int = 48, offset: int = 0, filters: dict | None = None):
    # Seulement les séries indexées : au moins une saison associée à AniList (D37).
    # Le reste attend dans Admin -> Indexation AniList (« à vérifier »).
    filters = filters or {}
    where, params = _series_filter(filters, query)
    order = {"recent": "s.year IS NULL, s.year DESC, s.title_norm", "added": "s.id DESC"}.get(
        filters.get("sort"), "s.title_norm")
    rows = db.all(
        f"SELECT s.id, s.title, s.cover_url, s.year, "
        f"(SELECT GROUP_CONCAT(DISTINCT ll.lang) FROM seasons lk JOIN source_seasons ll ON ll.season_id = lk.id "
        f" WHERE lk.series_id = s.id AND {visible_season('lk')}) AS langs, "
        "(SELECT COUNT(*) > 0 FROM seasons ak JOIN anilist_media am ON am.id = ak.anilist_id "
        f" WHERE ak.series_id = s.id AND {ADULT_SQL}) AS adult "
        f"FROM series s WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    total = db.one(f"SELECT COUNT(*) AS n FROM series s WHERE {where}", params)["n"]
    return rows, total


def filtered_series_ids(db: Database, filters: dict, query: str = "") -> set[int] | None:
    """Séries qui passent les filtres (pour le planning). None = aucun filtre de série."""
    series_filters = {**filters, "langs": (), "airing": False}
    if not (query.strip() or has_filters(series_filters)):
        return None
    where, params = _series_filter(series_filters, query)
    return {r["id"] for r in db.all(f"SELECT s.id FROM series s WHERE {where}", params)}


_tags_cache: dict = {"at": 0.0, "value": None}


def tag_counts(db: Database, ttl: int = 600) -> dict:
    """Choix proposés dans la colonne des tags, avec le nombre de séries (en cache 10 min) :
    langues et sources présentes, genres AniList (sans Hentai)."""
    import time as _time
    if _tags_cache["value"] is not None and _time.monotonic() - _tags_cache["at"] < ttl:
        return _tags_cache["value"]
    visible = f"SELECT s.id FROM series s WHERE {visible_series('s')}"
    genres = db.all(
        "SELECT j.value AS name, COUNT(DISTINCT g.series_id) AS n FROM seasons g "
        "JOIN anilist_media m ON m.id = g.anilist_id, json_each(m.genres) j "
        f"WHERE {visible_season('g')} AND g.series_id IN ({visible}) GROUP BY j.value ORDER BY n DESC, j.value")
    lang_series: dict[str, set] = {}
    for r in db.all("SELECT DISTINCT ss.lang, k.series_id FROM seasons k JOIN source_seasons ss ON ss.season_id = k.id "
                    f"WHERE {visible_season('k')} AND k.series_id IN ({visible})"):
        lang_series.setdefault(lang_group(r["lang"]), set()).add(r["series_id"])   # VF1 / VF2 comptent en VF
    langs = [{"name": name, "n": len(ids)} for name, ids in sorted(lang_series.items(), key=lambda kv: -len(kv[1]))]
    sources = db.all(
        "SELECT so.name AS name, COUNT(DISTINCT se.series_id) AS n FROM source_entries se "
        f"JOIN sources so ON so.id = se.source_id WHERE se.crawl_status != 'gone' AND se.series_id IN ({visible}) "
        "GROUP BY so.name ORDER BY n DESC")
    value = {"genres": [(r["name"], r["n"]) for r in genres if r["name"] != "Hentai"],
             "langs": [(r["name"], r["n"]) for r in langs],
             "sources": [(r["name"], r["n"]) for r in sources]}
    _tags_cache.update(at=_time.monotonic(), value=value)
    return value


def airing_season_ids(db: Database, series_id: int) -> set[int]:
    """Saisons de la série qui sont au planning (de nouveaux épisodes sortent)."""
    return {r["season_id"] for r in db.all(
        "SELECT DISTINCT ss.season_id FROM planning p JOIN source_seasons ss "
        "ON ss.source_entry_id = p.source_entry_id AND ss.path = p.season_path "
        "JOIN seasons s ON s.id = ss.season_id WHERE s.series_id = ?", (series_id,))}


def series_detail(db: Database, series_id: int, indexed_only: bool = True) -> dict | None:
    """`indexed_only` : seulement les saisons associées à AniList (page publique, D37).
    Les autres attendent dans Admin -> Indexation AniList."""
    series = db.one("SELECT * FROM series WHERE id = ?", (series_id,))
    if series is None:
        return None
    sources = db.all(
        "SELECT se.*, so.name AS source_name, so.base_url FROM source_entries se "
        "JOIN sources so ON so.id = se.source_id WHERE se.series_id = ?", (series_id,))
    seasons = []
    rule = f" AND {visible_season('seasons')}" if indexed_only else " AND hidden = 0"
    order = KIND_ORDER.format(s="seasons")
    for season in db.all(f"SELECT * FROM seasons WHERE series_id = ?{rule} ORDER BY {order}, number", (series_id,)):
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
