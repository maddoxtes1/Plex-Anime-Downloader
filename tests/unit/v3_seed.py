"""Tests : recopie l'ancien catalogue (séries, saisons indexées, liens) dans les tables du plan v3
(franchises, œuvres, pages de site reconnues, liens, URL), comme si la reconnaissance était passée.
Une série de l'ancien catalogue = une franchise. Retourne {id de série: id de franchise}."""
import time

from apps.server.core import franchises as fr
from apps.server.core import sites
from apps.server.core.catalog import without_lang


def _season_path(lang_path: str, lang: str) -> str:
    if "lang=" in lang_path:
        return without_lang(lang_path)
    return lang_path[: -len(lang) - 1] if lang_path.endswith("/" + lang) else lang_path


def mirror_old_catalogue(db) -> dict:
    now = int(time.time())
    mapping = {}
    for series in db.all("SELECT id FROM series"):
        seasons = db.all("SELECT * FROM seasons WHERE series_id = ? AND anilist_id IS NOT NULL "
                         "AND anilist_status IN ('matched', 'manual') ORDER BY number, id", (series["id"],))
        if not seasons:
            continue
        for s in seasons:
            fmt = {"film": "MOVIE", "ova": "OVA", "special": "SPECIAL"}.get(s["kind"], "TV")
            db.execute("UPDATE anilist_media SET format = COALESCE(format, ?), relations = COALESCE(relations, '[]') "
                       "WHERE id = ?", (fmt, s["anilist_id"]))
        franchise_id = fr.place(db, [s["anilist_id"] for s in seasons], now)
        mapping[series["id"]] = franchise_id
        for s in seasons:
            for ss in db.all("SELECT ss.*, se.source_id, se.source_key, se.title AS entry_title, se.path AS entry_path "
                             "FROM source_seasons ss JOIN source_entries se ON se.id = ss.source_entry_id "
                             "WHERE ss.season_id = ?", (s["id"],)):
                page = db.one("SELECT id FROM site_pages WHERE source_id = ? AND key = ?", (ss["source_id"], ss["source_key"]))
                if page is None:
                    page_id = db.execute(
                        "INSERT INTO site_pages (source_id, key, path, title, first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?)",
                        (ss["source_id"], ss["source_key"], ss["entry_path"], ss["entry_title"], now, now)).lastrowid
                else:
                    page_id = page["id"]
                lang_row = db.one("SELECT sl.site_season_id FROM site_langs sl JOIN site_seasons x ON x.id = sl.site_season_id "
                                  "WHERE x.site_page_id = ? AND sl.path = ?", (page_id, ss["path"]))
                if lang_row:
                    site_season_id = lang_row["site_season_id"]
                else:
                    path = _season_path(ss["path"], ss["lang"])
                    found = db.one("SELECT id FROM site_seasons WHERE site_page_id = ? AND path = ?", (page_id, path))
                    site_season_id = found["id"] if found else db.execute(
                        "INSERT INTO site_seasons (site_page_id, label, path, number, part, kind, first_seen, last_seen) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (page_id, s["label"], path, s["number"], ss["part"], s["kind"], now, now)).lastrowid
                    db.execute("INSERT OR IGNORE INTO site_langs (site_season_id, lang, path, jeton, episode_count) "
                               "VALUES (?, ?, ?, ?, ?)", (site_season_id, ss["lang"], ss["path"], ss["jeton"],
                                                          ss["episode_count"] or 0))
                lang_id = db.one("SELECT id FROM site_langs WHERE site_season_id = ? AND lang = ?",
                                 (site_season_id, ss["lang"]))["id"]
                for link in db.all("SELECT el.*, e.number FROM episode_links el JOIN episodes e ON e.id = el.episode_id "
                                   "WHERE el.source_season_id = ?", (ss["id"],)):
                    db.execute(
                        "INSERT INTO link_keys (site_lang_id, key, site_episode, host, url, resolved_at, on_site, "
                        "first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(site_lang_id, key) DO UPDATE "
                        "SET url = COALESCE(excluded.url, url), on_site = excluded.on_site",
                        (lang_id, link["link_key"], max(1, link["number"] - (ss["episode_offset"] or 0)), link["host"],
                         link["url"], link["resolved_at"], 0 if link["status"] == "stale" else 1, now, now))
                db.execute("UPDATE site_seasons SET media_id = ?, match_state = 'auto', episode_offset = ? WHERE id = ?",
                           (s["anilist_id"], ss["episode_offset"] or 0, site_season_id))
                db.execute("UPDATE site_pages SET franchise_id = ? WHERE id = ?", (franchise_id, page_id))
                sites.rebind_season(db, site_season_id, now)
                # Note et état de l'ancienne URL recopiés.
                for link in db.all("SELECT el.url, el.score, el.status FROM episode_links el WHERE el.source_season_id = ? "
                                   "AND el.url IS NOT NULL", (ss["id"],)):
                    db.execute("UPDATE player_urls SET score = ?, status = ? WHERE url = ?",
                               (link["score"], "dead" if link["status"] == "dead" else "ok", link["url"]))
    from apps.server.core import browse
    browse._tags_cache["value"] = None
    return mapping
