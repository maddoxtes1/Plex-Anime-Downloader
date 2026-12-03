"""Plan v3 : file de résolution des liens (§ 4 bis).

Une seule place par lien du site. Ordre : les liens jamais résolus (nouveaux épisodes) d'abord,
puis les revérifications, chacun par ordre d'arrivée dans la file. Les liens d'un épisode suivi
par un client passent devant les autres dans chaque groupe.
"""
from __future__ import annotations

import time

from apps.server.core import sites
from apps.shared.db import Database

LOCK_TTL = 10 * 60
MAX_ATTEMPTS = 5
RETRY_BASE = 5 * 60
RETRY_MAX = 24 * 3600


def claim(db: Database, source_id: int, crawler_id: int, now: int | None = None):
    """Réserve le prochain lien de cette source. Retourne une ligne avec les champs dont les
    résolveurs ont besoin (`link_key`, `jeton`, `season_path`, `source_key`, `host`), ou None."""
    now = int(time.time()) if now is None else now
    free = "q.next_try_at <= ? AND (q.locked_by IS NULL OR q.locked_at < ?)"
    with db.transaction():
        # Deux recherches courtes au lieu d'un tri de toute la file : le premier lien d'un épisode
        # suivi (partant des suivis, peu nombreux) et le premier de la file (index par source).
        # Ordre inchangé : jamais résolus d'abord, suivis devant dans chaque groupe, puis l'arrivée.
        followed = db.one(
            "SELECT q.link_key_id, q.first_time FROM client_follows cf "
            "JOIN works w ON (cf.media_id = w.media_id OR cf.franchise_id = w.franchise_id) "
            "JOIN site_seasons ss ON ss.media_id = w.media_id "
            "JOIN site_pages sp ON sp.id = ss.site_page_id AND sp.source_id = ? "
            "JOIN site_langs sl ON sl.site_season_id = ss.id AND sl.lang = cf.lang "
            "JOIN link_keys lk ON lk.site_lang_id = sl.id JOIN resolve_queue q ON q.link_key_id = lk.id "
            f"WHERE {free} ORDER BY q.first_time DESC, q.queued_at, q.link_key_id LIMIT 1",
            (source_id, now, now - LOCK_TTL))
        row = db.one(
            f"SELECT q.link_key_id, q.first_time FROM resolve_queue q WHERE q.source_id = ? AND {free} "
            "ORDER BY q.first_time DESC, q.queued_at, q.link_key_id LIMIT 1",
            (source_id, now, now - LOCK_TTL))
        if followed is not None and (row is None or followed["first_time"] >= row["first_time"]):
            row = followed
        if row is None:
            return None
        db.execute("UPDATE resolve_queue SET locked_by = ?, locked_at = ? WHERE link_key_id = ?",
                   (crawler_id, now, row["link_key_id"]))
    return db.one(
        "SELECT lk.id, lk.key AS link_key, lk.host, lk.url AS previous_url, lk.episode_id, sl.lang, sl.jeton, "
        "sl.path AS season_path, sp.key AS source_key, q.attempts, q.first_time FROM link_keys lk "
        "JOIN resolve_queue q ON q.link_key_id = lk.id JOIN site_langs sl ON sl.id = lk.site_lang_id "
        "JOIN site_seasons ss ON ss.id = sl.site_season_id JOIN site_pages sp ON sp.id = ss.site_page_id "
        "WHERE lk.id = ?", (row["link_key_id"],))


def mark_ok(db: Database, key_id: int, url: str, now: int | None = None) -> str:
    """URL trouvée : ajoutée si nouvelle pour cet épisode (une URL connue garde sa note).
    Retourne 'new' (URL ajoutée), 'same' (déjà connue) ou 'waiting' (saison pas encore reconnue)."""
    now = int(time.time()) if now is None else now
    with db.transaction():
        db.execute("UPDATE link_keys SET url = ?, resolved_at = ? WHERE id = ?", (url, now, key_id))
        db.execute("DELETE FROM resolve_queue WHERE link_key_id = ?", (key_id,))
        key = db.one("SELECT episode_id FROM link_keys WHERE id = ?", (key_id,))
        if key is None or key["episode_id"] is None:
            return "waiting"
        before = db.one("SELECT COUNT(*) AS n FROM player_urls WHERE episode_id = ?", (key["episode_id"],))["n"]
        sites._attach_url(db, key_id, now)
        after = db.one("SELECT COUNT(*) AS n FROM player_urls WHERE episode_id = ?", (key["episode_id"],))["n"]
    return "new" if after > before else "same"


def mark_failed(db: Database, key_id: int, error: str, now: int | None = None) -> str:
    """Le lien ne se résout pas. Après MAX_ATTEMPTS, il sort de la file (il reviendra au prochain
    scan) ; ses URL déjà trouvées restent envoyées."""
    now = int(time.time()) if now is None else now
    row = db.one("SELECT attempts FROM resolve_queue WHERE link_key_id = ?", (key_id,))
    attempts = (row["attempts"] if row else 0) + 1
    if attempts >= MAX_ATTEMPTS:
        db.execute("DELETE FROM resolve_queue WHERE link_key_id = ?", (key_id,))
        return "dropped"
    wait = min(RETRY_BASE * 2 ** (attempts - 1), RETRY_MAX)
    db.execute("UPDATE resolve_queue SET attempts = ?, next_try_at = ?, last_error = ?, locked_by = NULL "
               "WHERE link_key_id = ?", (attempts, now + wait, error[:200], key_id))
    return "retry"


def release(db: Database, key_id: int, delay: int = 0, now: int | None = None) -> None:
    now = int(time.time()) if now is None else now
    db.execute("UPDATE resolve_queue SET locked_by = NULL, next_try_at = ? WHERE link_key_id = ?",
               (now + delay, key_id))


EMPTY_PROGRESS = {"ok": 0, "dead": 0, "pending": 0, "new": 0, "recheck": 0, "last_hour": 0, "per_min": 0,
                  "eta_hours": None, "last_host": None, "last_at": None}


def progress(db: Database, source_id: int | None = None) -> dict:
    """Pour la page Crawlers : URL envoyables / mortes, file (nouveaux + revérifications), débit."""
    now = int(time.time())
    pages = ("SELECT sp.id FROM site_pages sp" + (" WHERE sp.source_id = ?" if source_id is not None else ""))
    params = (source_id,) if source_id is not None else ()
    keys = ("SELECT lk.id FROM link_keys lk JOIN site_langs sl ON sl.id = lk.site_lang_id "
            f"JOIN site_seasons ss ON ss.id = sl.site_season_id WHERE ss.site_page_id IN ({pages})")
    queue = db.one(f"SELECT COUNT(*) AS n, IFNULL(SUM(first_time), 0) AS new FROM resolve_queue "
                   f"WHERE link_key_id IN ({keys})", params)
    urls = {r["status"]: r["n"] for r in db.all(
        f"SELECT pu.status, COUNT(DISTINCT pu.id) AS n FROM player_urls pu JOIN link_keys lk ON lk.url_id = pu.id "
        f"WHERE lk.id IN ({keys}) GROUP BY pu.status", params)}
    last_hour = db.one(f"SELECT COUNT(*) AS n FROM link_keys WHERE id IN ({keys}) AND resolved_at > ?",
                       (*params, now - 3600))["n"]
    last_5min = db.one(f"SELECT COUNT(*) AS n FROM link_keys WHERE id IN ({keys}) AND resolved_at > ?",
                       (*params, now - 300))["n"]
    last = db.one(f"SELECT host, resolved_at FROM link_keys WHERE id IN ({keys}) AND resolved_at IS NOT NULL "
                  "ORDER BY resolved_at DESC LIMIT 1", params)
    per_min = round(last_5min / 5, 1)
    return {"ok": urls.get("ok", 0), "dead": urls.get("dead", 0), "pending": queue["n"], "new": queue["new"],
            "recheck": queue["n"] - queue["new"], "last_hour": last_hour, "per_min": per_min,
            "eta_hours": round(queue["n"] / per_min / 60, 1) if per_min else None,
            "last_host": last["host"] if last else None, "last_at": last["resolved_at"] if last else None}
