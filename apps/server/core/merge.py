"""Fusion de séries par ID AniList (D34, revu en D52).

Deux séries sont le même anime vu par deux fiches de site (deux URL Anime-Sama, ou Anime-Sama +
FrAnime) dès qu'une saison indexée (`matched` ou `manual`) de chacune porte **le même ID AniList** :
on les fusionne **automatiquement**, sans rien demander (sauf si l'admin a déjà refusé cette paire).

On demande une vérification à l'admin seulement quand les ID AniList sont **différents** mais que
les noms se ressemblent : l'une des deux associations est sans doute fausse.

OAV / film / spécial seul (FrAnime en fait des fiches à part, D53) : s'il n'a aucune saison TV et
que son œuvre AniList est reliée (parent, suite, histoire annexe…) à une œuvre d'UNE autre série,
il y est rattaché automatiquement, dans sa catégorie (« OAV 1 », « Film 2 »…).

La série gardée est la plus ancienne (plus petit id). Rien n'est perdu : les fiches de site,
les saisons, les épisodes et leurs liens (avec leur note) passent sur la série gardée.
"""
from __future__ import annotations

import json
import time
from difflib import SequenceMatcher

from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("merge")
INDEXED = ("matched", "manual")
SIMILAR = 0.9                      # noms « qui se ressemblent » (0..1)
# Relations AniList qui rattachent un OAV / film à sa série, de la plus forte à la plus faible.
RELATIONS = ("PARENT", "PREQUEL", "SEQUEL", "SIDE_STORY", "SUMMARY", "ALTERNATIVE")


def _indexed(season) -> bool:
    return season["anilist_id"] is not None and season["anilist_status"] in INDEXED


def _rejected(db: Database, keep_id: int, drop_id: int) -> bool:
    return db.one("SELECT 1 FROM series_merges WHERE keep_series_id = ? AND drop_series_id = ? AND status = 'rejected'",
                  (keep_id, drop_id)) is not None


def check_after_match(db: Database, season_id: int) -> str | None:
    """À appeler après une association (auto ou admin). Retourne 'merged', 'proposed' ou None."""
    season = db.one("SELECT * FROM seasons WHERE id = ?", (season_id,))
    if season is None or not _indexed(season):
        return None
    other = db.one(
        "SELECT * FROM seasons WHERE anilist_id = ? AND series_id != ? AND anilist_status IN ('matched', 'manual') "
        "ORDER BY series_id LIMIT 1", (season["anilist_id"], season["series_id"]))
    if other is not None:
        keep_id, drop_id = sorted((season["series_id"], other["series_id"]))
        if _rejected(db, keep_id, drop_id):
            return None  # l'admin a déjà dit non
        merge_series(db, keep_id, drop_id, season["anilist_id"], user_id=None)
        return "merged"
    if season["kind"] != "tv" and attach_by_relation(db, season):
        return "merged"
    return "proposed" if propose_similar(db, season) else None


def attach_by_relation(db: Database, season) -> bool:
    """OAV / film / spécial d'une série sans saison TV -> rattaché à la série de son œuvre parente."""
    if db.one("SELECT 1 FROM seasons WHERE series_id = ? AND kind = 'tv' AND anilist_status IN ('matched', 'manual')",
              (season["series_id"],)):
        return False                       # déjà dans une vraie série (Anime-Sama « OAVs »)
    media = db.one("SELECT relations FROM anilist_media WHERE id = ?", (season["anilist_id"],))
    try:
        relations = json.loads(media["relations"] or "[]") if media else []
    except ValueError:
        relations = []
    for kind in RELATIONS:
        ids = [r["id"] for r in relations if r.get("type") == kind]
        if not ids:
            continue
        rows = db.all(
            f"SELECT DISTINCT series_id FROM seasons WHERE anilist_id IN ({','.join('?' * len(ids))}) "
            "AND anilist_status IN ('matched', 'manual') AND series_id != ?", (*ids, season["series_id"]))
        targets = [r["series_id"] for r in rows]
        if len(targets) != 1:
            continue                       # aucune, ou ambigu (plusieurs séries) : relation suivante
        keep_id, drop_id = sorted((targets[0], season["series_id"]))
        if _rejected(db, keep_id, drop_id):
            return False
        merge_series(db, keep_id, drop_id, season["anilist_id"], user_id=None)
        log.info("%s rattaché à la série %s (relation AniList %s)", season["label"], targets[0], kind)
        return True
    return False


def propose_similar(db: Database, season) -> bool:
    """Même nom (ou presque), même numéro de saison, mais ID AniList différents -> à vérifier."""
    from apps.server.core.anilist import normalize
    series = db.one("SELECT id, title FROM series WHERE id = ?", (season["series_id"],))
    name = normalize(series["title"]) if series else ""
    if not name:
        return False
    proposed = False
    rows = db.all(
        "SELECT sr.id, sr.title, s.anilist_id FROM seasons s JOIN series sr ON sr.id = s.series_id "
        "WHERE s.number = ? AND s.kind = ? AND sr.id != ? AND s.anilist_id IS NOT NULL AND s.anilist_id != ? "
        "AND s.anilist_status IN ('matched', 'manual')",
        (season["number"], season["kind"], season["series_id"], season["anilist_id"]))
    for row in rows:
        matcher = SequenceMatcher(None, name, normalize(row["title"]))
        if matcher.quick_ratio() < SIMILAR or matcher.ratio() < SIMILAR:
            continue
        keep_id, drop_id = sorted((season["series_id"], row["id"]))
        if _rejected(db, keep_id, drop_id):
            continue
        propose(db, keep_id, drop_id, season["anilist_id"],
                f"noms proches, ID AniList différents ({season['anilist_id']} / {row['anilist_id']}) "
                f"pour la saison {season['number']}")
        proposed = True
    return proposed


def sweep(db: Database) -> int:
    """Fusionne tout ce qui porte déjà le même ID AniList (anciennes propositions comprises)."""
    done = 0
    # OAV / films seuls dont la série parente est maintenant connue.
    for row in db.all("SELECT s.id FROM seasons s WHERE s.kind != 'tv' AND s.anilist_status IN ('matched', 'manual') "
                      "AND NOT EXISTS (SELECT 1 FROM seasons t WHERE t.series_id = s.series_id AND t.kind = 'tv' "
                      "AND t.anilist_status IN ('matched', 'manual'))"):
        if db.one("SELECT 1 FROM seasons WHERE id = ?", (row["id"],)) and check_after_match(db, row["id"]) == "merged":
            done += 1
    for row in db.all("SELECT anilist_id FROM seasons WHERE anilist_id IS NOT NULL AND anilist_status IN "
                      "('matched', 'manual') GROUP BY anilist_id HAVING COUNT(DISTINCT series_id) > 1"):
        season = db.one("SELECT id FROM seasons WHERE anilist_id = ? AND anilist_status IN ('matched', 'manual') "
                        "ORDER BY series_id DESC LIMIT 1", (row["anilist_id"],))
        while season is not None and check_after_match(db, season["id"]) == "merged":
            done += 1
            season = db.one("SELECT s.id FROM seasons s WHERE s.anilist_id = ? AND s.anilist_status IN "
                            "('matched', 'manual') AND (SELECT COUNT(DISTINCT series_id) FROM seasons WHERE anilist_id = ? "
                            "AND anilist_status IN ('matched', 'manual')) > 1 ORDER BY s.series_id DESC LIMIT 1",
                            (row["anilist_id"], row["anilist_id"]))
    return done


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
    from apps.server.core.catalog import season_label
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
                # Même numéro, et l'une des deux pas (encore) indexée : c'est la même saison.
                same = db.one("SELECT * FROM seasons WHERE series_id = ? AND number = ? AND kind = ?",
                              (keep_id, season["number"], season["kind"]))
                if same is not None and not (_indexed(same) and _indexed(season)):
                    target = same
                    if _indexed(season) and not _indexed(same):
                        db.execute("UPDATE seasons SET anilist_id = ?, anilist_status = ?, anilist_score = ? WHERE id = ?",
                                   (season["anilist_id"], season["anilist_status"], season["anilist_score"], same["id"]))
            if target is None:
                number = season["number"]
                if db.one("SELECT 1 FROM seasons WHERE series_id = ? AND number = ? AND kind = ?",
                          (keep_id, number, season["kind"])):
                    number = db.one("SELECT MAX(number) + 1 AS n FROM seasons WHERE series_id = ? AND kind = ?",
                                    (keep_id, season["kind"]))["n"]
                db.execute("UPDATE seasons SET series_id = ?, number = ?, label = ? WHERE id = ?",
                           (keep_id, number, season_label(season["kind"], number), season["id"]))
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
