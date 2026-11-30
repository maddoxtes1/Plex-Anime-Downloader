"""Tests : « reconnaît » les pages de site crawlées, comme le ferait la reconnaissance AniList.

Chaque saison de site devient une fausse œuvre AniList (une « partie 2 » = la même œuvre que la
partie 1, avec un décalage d'épisodes) ; chaque page de site devient une franchise.
"""
import time

from apps.server.core import franchises as fr
from apps.server.core import resolve, sites

MEDIA_BASE = 10000
FORMATS = {"film": "MOVIE", "ova": "OVA", "special": "SPECIAL"}


def recognize_all(db, now: int | None = None) -> dict:
    """{clé de la page du site: id de la franchise}."""
    now = now or int(time.time())
    out = {}
    for page in db.all("SELECT * FROM site_pages ORDER BY id"):
        seasons = db.all(
            "SELECT ss.*, IFNULL((SELECT MAX(episode_count) FROM site_langs WHERE site_season_id = ss.id), 0) AS n "
            "FROM site_seasons ss WHERE ss.site_page_id = ? ORDER BY ss.number, ss.part, ss.id", (page["id"],))
        plan, previous = [], None
        for s in seasons:
            if previous is not None and s["part"] > 1 and s["number"] == previous[0]["number"]:
                media_id, offset = previous[1], previous[2] + previous[0]["n"]
            else:
                media_id, offset = MEDIA_BASE + s["id"], 0
                db.execute("INSERT OR IGNORE INTO anilist_media (id, title_romaji, format, relations, updated_at, "
                           "details_version, start_date) VALUES (?, ?, ?, '[]', ?, 99, ?)",
                           (media_id, page["title"], FORMATS.get(s["kind"], "TV"), now, f"20{10 + s['number']:02d}"))
            plan.append((s, media_id, offset))
            previous = (s, media_id, offset)
        if not plan:
            continue
        franchise_id = fr.place(db, [m for _, m, _ in plan], now)
        for s, media_id, offset in plan:
            db.execute("UPDATE site_seasons SET media_id = ?, match_state = 'auto', episode_offset = ? WHERE id = ?",
                       (media_id, offset, s["id"]))
            sites.rebind_season(db, s["id"], now)
        db.execute("UPDATE site_pages SET franchise_id = ? WHERE id = ?", (franchise_id, page["id"]))
        out[page["key"]] = franchise_id
    from apps.server.core import browse
    browse._tags_cache["value"] = None
    return out


def resolve_all(db, url_for=lambda key: f"https://video.sibnet.ru/shell.php?videoid={key}", now: int | None = None):
    """Résout toute la file (comme un crawler de liens qui réussit tout)."""
    for source in db.all("SELECT id FROM sources"):
        while (link := resolve.claim(db, source["id"], crawler_id=1, now=now)) is not None:
            resolve.mark_ok(db, link["id"], url_for(link["link_key"]), now=now)
