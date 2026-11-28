"""Fusion de séries par ID AniList (D34).

Quand une saison est associée à une œuvre AniList déjà portée par une saison d'une AUTRE
série, ces deux séries sont le même anime vu par deux fiches de site (deux URL Anime-Sama,
ou Anime-Sama + FrAnime). On les fusionne :
- automatiquement si les deux associations sont sûres (choix manuel, ou note >= seuil auto)
  et si aucune autre saison n'entre en collision de numéro ;
- sinon, la fusion est proposée à l'admin (Admin -> Indexation AniList).

La série gardée est la plus ancienne (plus petit id). Rien n'est perdu : les fiches de site,
les saisons, les épisodes et leurs liens (avec leur note) passent sur la série gardée.
"""
from __future__ import annotations

import json
import time

from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("merge")
SURE = ("manual",)


def _auto_threshold(db: Database) -> int:
    from apps.server.core.db import get_setting
    try:
        return int(get_setting(db, "anilist_auto_threshold", "85"))
    except ValueError:
        return 85


def _is_sure(db: Database, season) -> bool:
    return season["anilist_status"] == "manual" or (
        season["anilist_status"] == "matched" and (season["anilist_score"] or 0) >= _auto_threshold(db))


def _collisions(db: Database, keep_id: int, drop_id: int) -> list[int]:
    """Saisons de `drop_id` qu'on ne sait pas où ranger : leur œuvre AniList n'existe pas
    dans `keep_id` (pas de saison à rejoindre) ET leur numéro y est déjà pris."""
    keep_rows = db.all("SELECT number, anilist_id FROM seasons WHERE series_id = ?", (keep_id,))
    keep_numbers = {r["number"] for r in keep_rows}
    keep_works = {r["anilist_id"] for r in keep_rows if r["anilist_id"] is not None}
    clashes = []
    for row in db.all("SELECT number, anilist_id FROM seasons WHERE series_id = ?", (drop_id,)):
        if row["anilist_id"] in keep_works:
            continue                      # rejoint la saison de la même œuvre
        if row["number"] in keep_numbers:
            clashes.append(row["number"])
    return clashes


def check_after_match(db: Database, season_id: int) -> str | None:
    """À appeler après une association (auto ou admin). Retourne 'merged', 'proposed' ou None."""
    season = db.one("SELECT * FROM seasons WHERE id = ?", (season_id,))
    if season is None or season["anilist_id"] is None or season["anilist_status"] not in ("matched", "manual"):
        return None
    other = db.one(
        "SELECT * FROM seasons WHERE anilist_id = ? AND series_id != ? AND anilist_status IN ('matched', 'manual') "
        "ORDER BY series_id LIMIT 1", (season["anilist_id"], season["series_id"]))
    if other is None:
        return None
    keep_id, drop_id = sorted((season["series_id"], other["series_id"]))
    if db.one("SELECT 1 FROM series_merges WHERE keep_series_id = ? AND drop_series_id = ? AND status = 'rejected'",
              (keep_id, drop_id)):
        return None  # l'admin a déjà dit non

    reasons = []
    if not (_is_sure(db, season) and _is_sure(db, other)):
        reasons.append("association pas assez sûre")
    clashes = _collisions(db, keep_id, drop_id)
    if clashes:
        reasons.append("saisons en collision : " + ", ".join(map(str, clashes)))
    if not reasons:
        merge_series(db, keep_id, drop_id, season["anilist_id"], user_id=None)
        return "merged"
    propose(db, keep_id, drop_id, season["anilist_id"], "; ".join(reasons))
    return "proposed"


def propose(db: Database, keep_id: int, drop_id: int, anilist_id: int, reason: str) -> None:
    title = db.one("SELECT title FROM series WHERE id = ?", (drop_id,))["title"]
    db.execute(
        "INSERT INTO series_merges (keep_series_id, drop_series_id, drop_title, anilist_id, reason, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
        (keep_id, drop_id, title, anilist_id, reason, int(time.time())))
    log.info("Fusion proposée : série %s -> %s (%s)", drop_id, keep_id, reason)


def merge_series(db: Database, keep_id: int, drop_id: int, anilist_id: int, user_id: int | None) -> None:
    """Déplace tout de `drop_id` vers `keep_id`, puis supprime `drop_id`.

    Saisons avec la même œuvre AniList : fusionnées (épisodes rapprochés par numéro).
    Autres saisons : déplacées ; en cas de collision de numéro (fusion validée par l'admin),
    elles prennent le prochain numéro libre.
    """
    from apps.server.core.anilist import refresh_series_display
    now = int(time.time())
    drop_title = db.one("SELECT title FROM series WHERE id = ?", (drop_id,))["title"]
    with db.transaction():
        moved = [r["id"] for r in db.all("SELECT id FROM source_entries WHERE series_id = ?", (drop_id,))]
        db.execute("UPDATE source_entries SET series_id = ? WHERE series_id = ?", (keep_id, drop_id))
        for season in db.all("SELECT * FROM seasons WHERE series_id = ? ORDER BY number", (drop_id,)):
            target = None
            if season["anilist_id"] is not None:
                target = db.one("SELECT id FROM seasons WHERE series_id = ? AND anilist_id = ?", (keep_id, season["anilist_id"]))
            if target is None:
                number = season["number"]
                if db.one("SELECT 1 FROM seasons WHERE series_id = ? AND number = ? AND kind = ?",
                          (keep_id, number, season["kind"])):
                    number = db.one("SELECT MAX(number) + 1 AS n FROM seasons WHERE series_id = ?", (keep_id,))["n"]
                db.execute("UPDATE seasons SET series_id = ?, number = ?, label = ? WHERE id = ?",
                           (keep_id, number, f"Saison {number}", season["id"]))
                continue
            target_id = target["id"]
            db.execute("UPDATE source_seasons SET season_id = ? WHERE season_id = ?", (target_id, season["id"]))
            for episode in db.all("SELECT id, number, title FROM episodes WHERE season_id = ?", (season["id"],)):
                db.execute("INSERT INTO episodes (season_id, number, title) VALUES (?, ?, ?) "
                           "ON CONFLICT(season_id, number) DO NOTHING", (target_id, episode["number"], episode["title"]))
                new_id = db.one("SELECT id FROM episodes WHERE season_id = ? AND number = ?",
                                (target_id, episode["number"]))["id"]
                db.execute("UPDATE episode_links SET episode_id = ? WHERE episode_id = ?", (new_id, episode["id"]))
            db.execute("DELETE FROM seasons WHERE id = ?", (season["id"],))
        db.execute("UPDATE client_subscriptions SET series_id = ? WHERE series_id = ? AND NOT EXISTS "
                   "(SELECT 1 FROM client_subscriptions c2 WHERE c2.client_id = client_subscriptions.client_id "
                   "AND c2.series_id = ? AND IFNULL(c2.season_id, 0) = IFNULL(client_subscriptions.season_id, 0) "
                   "AND c2.lang = client_subscriptions.lang)", (keep_id, drop_id, keep_id))
        db.execute("UPDATE series_merges SET status = 'done', decided_by = ?, decided_at = ?, drop_series_id = NULL, "
                   "moved_entry_ids = ? WHERE keep_series_id = ? AND drop_series_id = ? AND status = 'pending'",
                   (user_id, now, json.dumps(moved), keep_id, drop_id))
        if user_id is None:
            db.execute("INSERT INTO series_merges (keep_series_id, drop_series_id, drop_title, anilist_id, status, "
                       "reason, created_at, decided_at, moved_entry_ids) VALUES (?, NULL, ?, ?, 'done', 'automatique', ?, ?, ?)",
                       (keep_id, drop_title, anilist_id, now, now, json.dumps(moved)))
        db.execute("DELETE FROM series WHERE id = ?", (drop_id,))
        refresh_series_display(db, keep_id)
    log.info("Séries fusionnées : « %s » (%s) -> %s", drop_title, drop_id, keep_id)


def approve(db: Database, merge_id: int, user_id: int) -> None:
    row = db.one("SELECT * FROM series_merges WHERE id = ? AND status = 'pending'", (merge_id,))
    if row is None or row["keep_series_id"] is None or row["drop_series_id"] is None:
        return
    merge_series(db, row["keep_series_id"], row["drop_series_id"], row["anilist_id"], user_id)


def reject(db: Database, merge_id: int, user_id: int) -> None:
    db.execute("UPDATE series_merges SET status = 'rejected', decided_by = ?, decided_at = ? WHERE id = ? AND status = 'pending'",
               (user_id, int(time.time()), merge_id))


def pending(db: Database):
    rows = db.all("SELECT * FROM series_merges WHERE status = 'pending' AND keep_series_id IS NOT NULL "
                  "AND drop_series_id IS NOT NULL ORDER BY created_at")
    items = []
    for row in rows:
        sides = []
        for series_id in (row["keep_series_id"], row["drop_series_id"]):
            series = db.one("SELECT id, title, cover_url FROM series WHERE id = ?", (series_id,))
            links = db.all("SELECT so.name AS source, so.base_url || se.path AS url FROM source_entries se "
                           "JOIN sources so ON so.id = se.source_id WHERE se.series_id = ?", (series_id,))
            seasons = db.all("SELECT number, anilist_id, anilist_status FROM seasons WHERE series_id = ? ORDER BY number",
                             (series_id,))
            sides.append({"series": series, "links": links, "seasons": seasons})
        items.append({"merge": row, "sides": sides})
    return items
