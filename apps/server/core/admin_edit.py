"""Édition de la base par l'admin et annulation des décisions (D35).

Tout ce qui est fait ici est noté (`admin_edits`, `anilist_history`, `series_merges`) pour
pouvoir voir ce qui vient d'être fait et revenir en arrière après un mauvais clic.
"""
from __future__ import annotations

import json
import re
import time

from apps.server.core import anilist as al
from apps.server.core.catalog import normalize_title
from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("admin_edit")
_SEASON_PATH = re.compile(r"/saison(\d+)(?:-(\d+))?/[^/]+$")


class EditError(Exception):
    def __init__(self, key: str):
        super().__init__(key)
        self.key = key


def _log(db: Database, user_id, action: str, series_id=None, season_id=None, **detail) -> None:
    db.execute("INSERT INTO admin_edits (user_id, series_id, season_id, action, detail, ts) VALUES (?, ?, ?, ?, ?, ?)",
               (user_id, series_id, season_id, action, json.dumps(detail, ensure_ascii=False), int(time.time())))


# --- Lecture --------------------------------------------------------------------------

def list_series(db: Database, query: str = "", limit: int = 50, offset: int = 0):
    params: list = []
    where = "1"
    if query.strip():
        norm = normalize_title(query)
        where = "(s.title_norm LIKE ? OR EXISTS (SELECT 1 FROM source_entries se WHERE se.series_id = s.id AND se.source_key LIKE ?))"
        params += [f"%{norm}%", f"%{query.strip().lower()}%"]
    rows = db.all(
        f"SELECT s.id, s.title, s.cover_url, s.anilist_id, s.title_locked, "
        "(SELECT COUNT(*) FROM source_entries se WHERE se.series_id = s.id) AS entries, "
        "(SELECT COUNT(*) FROM seasons x WHERE x.series_id = s.id) AS seasons, "
        "(SELECT COUNT(*) FROM seasons x WHERE x.series_id = s.id AND x.anilist_status IN ('review', 'not_found')) AS to_check "
        f"FROM series s WHERE {where} ORDER BY s.title_norm LIMIT ? OFFSET ?", (*params, limit, offset))
    total = db.one(f"SELECT COUNT(*) AS n FROM series s WHERE {where}", params)["n"]
    return rows, total


def series_for_edit(db: Database, series_id: int) -> dict | None:
    series = db.one("SELECT * FROM series WHERE id = ?", (series_id,))
    if series is None:
        return None
    entries = db.all("SELECT se.*, so.name AS source_name, so.base_url || se.path AS url FROM source_entries se "
                     "JOIN sources so ON so.id = se.source_id WHERE se.series_id = ? ORDER BY se.id", (series_id,))
    seasons = []
    for season in db.all("SELECT * FROM seasons WHERE series_id = ? ORDER BY number", (series_id,)):
        media = db.one("SELECT * FROM anilist_media WHERE id = ?", (season["anilist_id"],)) if season["anilist_id"] else None
        pages = db.all("SELECT ss.*, so.base_url || ss.path AS url, se.source_key FROM source_seasons ss "
                       "JOIN source_entries se ON se.id = ss.source_entry_id JOIN sources so ON so.id = se.source_id "
                       "WHERE ss.season_id = ? ORDER BY ss.lang, ss.part", (season["id"],))
        episodes = db.one("SELECT COUNT(*) AS n FROM episodes WHERE season_id = ?", (season["id"],))["n"]
        seasons.append({"season": season, "media": media, "media_title": al.best_title(media) if media else None,
                        "pages": pages, "episodes": episodes})
    return {"series": series, "entries": entries, "seasons": seasons}


# --- Série -------------------------------------------------------------------------------

def set_title(db: Database, series_id: int, title: str | None, user_id) -> None:
    """Titre choisi à la main (verrouillé) ; vide = revenir au titre AniList."""
    title = (title or "").strip()
    with db.transaction():
        old = db.one("SELECT title, title_locked FROM series WHERE id = ?", (series_id,))
        if old is None:
            raise EditError("edit.not_found")
        if title:
            if len(title) > 200:
                raise EditError("edit.bad_title")
            db.execute("UPDATE series SET title = ?, title_norm = ?, title_locked = 1 WHERE id = ?",
                       (title, normalize_title(title), series_id))
        else:
            db.execute("UPDATE series SET title_locked = 0 WHERE id = ?", (series_id,))
            al.refresh_series_display(db, series_id)
        _log(db, user_id, "title", series_id, old=old["title"], new=title or None)


# --- Saisons -----------------------------------------------------------------------------

def update_season(db: Database, season_id: int, number: int, label: str, user_id) -> None:
    label = (label or "").strip() or f"Saison {number}"
    if not 0 <= number <= 999 or len(label) > 80:
        raise EditError("edit.bad_season")
    with db.transaction():
        season = db.one("SELECT * FROM seasons WHERE id = ?", (season_id,))
        if season is None:
            raise EditError("edit.not_found")
        if number != season["number"] and db.one(
                "SELECT 1 FROM seasons WHERE series_id = ? AND number = ? AND kind = ? AND id != ?",
                (season["series_id"], number, season["kind"], season_id)):
            raise EditError("edit.number_taken")
        db.execute("UPDATE seasons SET number = ?, label = ? WHERE id = ?", (number, label, season_id))
        _log(db, user_id, "season", season["series_id"], season_id,
             old={"number": season["number"], "label": season["label"]}, new={"number": number, "label": label})
        al.refresh_series_display(db, season["series_id"])


def set_hidden(db: Database, season_id: int, hidden: bool, user_id) -> None:
    with db.transaction():
        season = db.one("SELECT series_id FROM seasons WHERE id = ?", (season_id,))
        if season is None:
            raise EditError("edit.not_found")
        db.execute("UPDATE seasons SET hidden = ? WHERE id = ?", (int(hidden), season_id))
        _log(db, user_id, "hide" if hidden else "show", season["series_id"], season_id)
        al.refresh_series_display(db, season["series_id"])


def reset_season(db: Database, season_id: int, user_id) -> None:
    """Oublie l'association AniList : la saison repart en recherche automatique."""
    with db.transaction():
        prev = db.one("SELECT series_id, anilist_id, anilist_status FROM seasons WHERE id = ?", (season_id,))
        if prev is None:
            raise EditError("edit.not_found")
        db.execute("UPDATE seasons SET anilist_id = NULL, anilist_status = 'pending', anilist_score = NULL, "
                   "anilist_checked_at = NULL WHERE id = ?", (season_id,))
        al._history(db, season_id, "reset", user_id=user_id, prev=prev)
        al.refresh_series_display(db, prev["series_id"])


# --- Détacher une fiche (défaire une fusion) ----------------------------------------------------

def detach_entry(db: Database, entry_id: int, user_id) -> int:
    """Sort une fiche de site de sa série et en fait une série à part. Retourne le nouvel id.

    Les saisons de cette fiche sont recréées dans la nouvelle série (numéro tiré de l'URL
    `saisonN`), avec leurs épisodes et leurs liens (note gardée). Les saisons de l'ancienne
    série qui n'ont plus aucune page sont supprimées.
    """
    with db.transaction():
        entry = db.one("SELECT * FROM source_entries WHERE id = ?", (entry_id,))
        if entry is None:
            raise EditError("edit.not_found")
        old_series = entry["series_id"]
        if db.one("SELECT COUNT(*) AS n FROM source_entries WHERE series_id = ?", (old_series,))["n"] < 2:
            raise EditError("edit.only_entry")
        new_series = db.execute("INSERT INTO series (title, title_norm, updated_at) VALUES (?, ?, ?)",
                                (entry["title"], normalize_title(entry["title"]), int(time.time()))).lastrowid
        db.execute("UPDATE source_entries SET series_id = ? WHERE id = ?", (new_series, entry_id))

        touched = set()
        for page in db.all("SELECT ss.*, s.anilist_id, s.anilist_status, s.anilist_score FROM source_seasons ss "
                           "JOIN seasons s ON s.id = ss.season_id WHERE ss.source_entry_id = ?", (entry_id,)):
            match = _SEASON_PATH.search(page["path"])
            number = int(match.group(1)) if match else 1
            target = db.one("SELECT id FROM seasons WHERE series_id = ? AND number = ? AND kind = 'tv'", (new_series, number))
            if target is None:
                target_id = db.execute(
                    "INSERT INTO seasons (series_id, number, label, anilist_id, anilist_status, anilist_score) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (new_series, number, f"Saison {number}", page["anilist_id"],
                     page["anilist_status"] if page["anilist_id"] else "pending", page["anilist_score"])).lastrowid
            else:
                target_id = target["id"]
            touched.add(page["season_id"])
            db.execute("UPDATE source_seasons SET season_id = ? WHERE id = ?", (target_id, page["id"]))
            for link in db.all("SELECT el.id, e.number FROM episode_links el JOIN episodes e ON e.id = el.episode_id "
                               "WHERE el.source_season_id = ?", (page["id"],)):
                db.execute("INSERT INTO episodes (season_id, number) VALUES (?, ?) ON CONFLICT(season_id, number) DO NOTHING",
                           (target_id, link["number"]))
                episode = db.one("SELECT id FROM episodes WHERE season_id = ? AND number = ?", (target_id, link["number"]))
                db.execute("UPDATE episode_links SET episode_id = ? WHERE id = ?", (episode["id"], link["id"]))

        for season_id in touched:
            if db.one("SELECT 1 FROM source_seasons WHERE season_id = ?", (season_id,)) is None:
                db.execute("DELETE FROM seasons WHERE id = ?", (season_id,))
            else:
                db.execute("DELETE FROM episodes WHERE season_id = ? AND NOT EXISTS "
                           "(SELECT 1 FROM episode_links el WHERE el.episode_id = episodes.id)", (season_id,))
        # Ne pas les refusionner automatiquement : l'admin vient de les séparer.
        db.execute("INSERT INTO series_merges (keep_series_id, drop_series_id, drop_title, anilist_id, status, reason, "
                   "created_at, decided_by, decided_at) VALUES (?, ?, ?, 0, 'rejected', 'séparées par l''admin', ?, ?, ?)",
                   (min(old_series, new_series), max(old_series, new_series), entry["title"], int(time.time()),
                    user_id, int(time.time())))
        _log(db, user_id, "detach", old_series, entry=entry["source_key"], new_series=new_series)
        al.refresh_series_display(db, old_series)
        al.refresh_series_display(db, new_series)
    log.info("Fiche %s détachée de la série %s -> nouvelle série %s", entry["source_key"], old_series, new_series)
    return new_series


# --- Historique et annulation --------------------------------------------------------------

UNDOABLE_ANILIST = ("manual", "reject", "auto_match", "reset")


def undo_anilist(db: Database, history_id: int, user_id) -> None:
    with db.transaction():
        row = db.one("SELECT * FROM anilist_history WHERE id = ?", (history_id,))
        if row is None or row["undone_at"] or row["action"] not in UNDOABLE_ANILIST:
            raise EditError("edit.cannot_undo")
        season = db.one("SELECT * FROM seasons WHERE id = ?", (row["season_id"],))
        if season is None:
            raise EditError("edit.not_found")
        newer = db.one("SELECT 1 FROM anilist_history WHERE season_id = ? AND id > ? AND undone_at IS NULL "
                       "AND action != 'undo'", (row["season_id"], history_id))
        if newer is not None:
            raise EditError("edit.changed_since")     # annuler d'abord la décision la plus récente
        if row["action"] == "auto_match":
            # Revenir à « en attente » referait la même association : on la met à valider à la place.
            anilist_id, status = row["anilist_id"], "review"
        else:
            anilist_id, status = row["prev_anilist_id"], row["prev_status"] or "pending"
        db.execute("UPDATE seasons SET anilist_id = ?, anilist_status = ?, anilist_checked_at = ? WHERE id = ?",
                   (anilist_id, status, None if status == "pending" else int(time.time()), row["season_id"]))
        db.execute("UPDATE anilist_history SET undone_at = ? WHERE id = ?", (int(time.time()), history_id))
        al._history(db, row["season_id"], "undo", row["prev_anilist_id"], user_id=user_id, prev=season)
        al.refresh_series_display(db, season["series_id"])


def undo_merge(db: Database, merge_id: int, user_id) -> list[int]:
    row = db.one("SELECT * FROM series_merges WHERE id = ? AND status = 'done' AND undone_at IS NULL", (merge_id,))
    if row is None:
        raise EditError("edit.cannot_undo")
    created = []
    for entry_id in json.loads(row["moved_entry_ids"] or "[]"):
        entry = db.one("SELECT series_id FROM source_entries WHERE id = ?", (entry_id,))
        if entry is not None and entry["series_id"] == row["keep_series_id"]:
            created.append(detach_entry(db, entry_id, user_id))
    if not created:
        raise EditError("edit.cannot_undo")
    db.execute("UPDATE series_merges SET undone_at = ? WHERE id = ?", (int(time.time()), merge_id))
    return created


ACTION_LABELS = {
    "manual": "history.manual", "reject": "history.reject", "auto_match": "history.auto_match",
    "reset": "history.reset", "undo": "history.undo", "to_review": "history.to_review", "not_found": "history.not_found",
}


def recent_activity(db: Database, limit: int = 100, include_auto: bool = False) -> list[dict]:
    items = []
    actions = "('manual', 'reject', 'reset', 'undo', 'auto_match', 'to_review', 'not_found')" if include_auto \
        else "('manual', 'reject', 'reset', 'undo')"
    for r in db.all(
            "SELECT h.*, s.series_id, s.label, s.anilist_id AS current_anilist_id, sr.title AS series_title, u.username, "
            "m.title_english, m.title_romaji FROM anilist_history h LEFT JOIN seasons s ON s.id = h.season_id "
            "LEFT JOIN series sr ON sr.id = s.series_id LEFT JOIN users u ON u.id = h.user_id "
            f"LEFT JOIN anilist_media m ON m.id = h.anilist_id WHERE h.action IN {actions} ORDER BY h.id DESC LIMIT ?",
            (limit,)):
        items.append({
            "kind": "anilist", "id": r["id"], "ts": r["ts"], "action": r["action"], "label_key": ACTION_LABELS[r["action"]],
            "series_id": r["series_id"], "series_title": r["series_title"], "season_label": r["label"],
            "anilist_id": r["anilist_id"], "anilist_title": r["title_english"] or r["title_romaji"],
            "user": r["username"], "undone": bool(r["undone_at"]),
            "can_undo": r["action"] in UNDOABLE_ANILIST and not r["undone_at"] and r["series_id"] is not None,
        })
    for r in db.all("SELECT m.*, s.title AS keep_title, u.username FROM series_merges m "
                    "LEFT JOIN series s ON s.id = m.keep_series_id LEFT JOIN users u ON u.id = m.decided_by "
                    "WHERE m.status = 'done' ORDER BY m.decided_at DESC LIMIT ?", (limit,)):
        items.append({
            "kind": "merge", "id": r["id"], "ts": r["decided_at"] or r["created_at"], "action": "merge",
            "label_key": "history.merge", "series_id": r["keep_series_id"], "series_title": r["keep_title"],
            "season_label": None, "anilist_id": r["anilist_id"], "anilist_title": r["drop_title"],
            "user": r["username"] or "auto", "undone": bool(r["undone_at"]),
            "can_undo": not r["undone_at"] and r["keep_series_id"] is not None,
        })
    for r in db.all("SELECT e.*, s.title AS series_title, u.username FROM admin_edits e LEFT JOIN series s ON s.id = e.series_id "
                    "LEFT JOIN users u ON u.id = e.user_id ORDER BY e.id DESC LIMIT ?", (limit,)):
        items.append({
            "kind": "edit", "id": r["id"], "ts": r["ts"], "action": r["action"], "label_key": f"history.edit.{r['action']}",
            "series_id": r["series_id"], "series_title": r["series_title"], "season_label": None,
            "anilist_id": None, "anilist_title": None, "user": r["username"], "undone": False, "can_undo": False,
            "detail": json.loads(r["detail"] or "{}"),
        })
    items.sort(key=lambda i: i["ts"] or 0, reverse=True)
    return items[:limit]
