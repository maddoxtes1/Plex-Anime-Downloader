"""Chiffres du panneau admin (vue d'ensemble, liens, planning, journaux).

Tout est lu en une fois et gardé 30 s : la vue d'ensemble s'ouvre sans attendre, même avec
des centaines de milliers de liens dans la file.
"""
from __future__ import annotations

import os
import re
import time
from collections import deque
from pathlib import Path

from apps.shared.db import Database

CACHE_TTL = 30
_cache: dict[str, tuple[float, object]] = {}


def _cached(key: str, fn, ttl: int = CACHE_TTL):
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    value = fn()
    _cache[key] = (time.monotonic(), value)
    return value


def forget() -> None:
    _cache.clear()


# --- Vue d'ensemble -------------------------------------------------------------------------------

def overview(db: Database, hub=None, db_path: Path | None = None, now: int | None = None) -> dict:
    return _cached("overview", lambda: _overview(db, hub, db_path, int(time.time()) if now is None else now), 60)


def _overview(db: Database, hub, db_path: Path | None, now: int) -> dict:
    from apps.server.core import browse
    from apps.server.core import egress as eg
    day = now - 86400
    one = lambda sql, *p: db.one(sql, p)["n"] or 0
    egresses = eg.list_egresses(db)
    usable = len(eg.usable_egresses(db))
    crawlers = db.all("SELECT c.kind, c.enabled, s.name FROM crawlers c JOIN sources s ON s.id = c.source_id")
    online = hub.online_ids() if hub is not None else set()
    clients = db.all("SELECT id, name, last_seen, client_version FROM clients WHERE revoked = 0 AND claimed = 1")
    hosts = host_stats(db, now)
    kpis = {
        "visible": len(browse.visible_ids(db)),
        "to_index": one("SELECT COUNT(DISTINCT site_page_id) AS n FROM site_seasons WHERE match_state = 'pending' "
                        "AND checked_at IS NOT NULL"),
        "links": one("SELECT COUNT(*) AS n FROM player_urls"),
        "links_day": one("SELECT COUNT(*) AS n FROM player_urls WHERE first_seen >= ?", day),
        "queue": one("SELECT COUNT(*) AS n FROM resolve_queue"),
        "users": one("SELECT COUNT(*) AS n FROM users"),
        "clients": len(clients),
        "online": sum(1 for c in clients if c["id"] in online),
        "hidden": one("SELECT COUNT(*) AS n FROM franchises WHERE hidden = 1"),
        "site_pages": one("SELECT COUNT(*) AS n FROM site_pages"),
        "waiting_pages": one("SELECT COUNT(*) AS n FROM site_pages WHERE franchise_id IS NULL"),
    }
    blocked = [h for h in hosts if h["fails_day"] and h["fails_day"] >= max(3, h["oks_day"])]
    health = [
        {"key": "flaresolverr", "state": "ok" if usable else "bad", "value": f"{usable}/{len(egresses)}"},
        {"key": "crawlers", "state": "ok" if all(c["enabled"] for c in crawlers) else "warn",
         "value": f"{sum(1 for c in crawlers if c['enabled'])}/{len(crawlers)}"},
        {"key": "players", "state": "warn" if blocked else "ok",
         "value": ", ".join(h["short"] for h in blocked[:3]) if blocked else "OK"},
        {"key": "database", "state": "ok", "value": _size(db_path)},
    ]
    todo = []
    if kpis["to_index"]:
        todo.append({"key": "to_index", "n": kpis["to_index"], "url": "admin.recognize"})
    if not usable:
        todo.append({"key": "no_egress", "n": 0, "url": "admin.egresses"})
    for h in blocked[:3]:
        todo.append({"key": "blocked_host", "n": h["fails_day"], "host": h["host"], "url": "admin.players"})
    if kpis["hidden"]:
        todo.append({"key": "hidden", "n": kpis["hidden"], "url": None})
    for c in clients:
        if c["id"] not in online and c["last_seen"] and now - c["last_seen"] > 3 * 86400:
            todo.append({"key": "client_away", "n": (now - c["last_seen"]) // 86400, "name": c["name"],
                         "url": "admin.client_links"})
    activity = {r["actor"]: r["n"] for r in db.all(
        "SELECT actor, COUNT(*) AS n FROM match_history WHERE ts >= ? GROUP BY actor", (day,))}
    recent = db.all(
        "SELECT mh.ts, mh.actor, mh.new_state, ss.label, sp.title AS page_title, f.title AS franchise_title "
        "FROM match_history mh JOIN site_seasons ss ON ss.id = mh.site_season_id "
        "JOIN site_pages sp ON sp.id = ss.site_page_id LEFT JOIN franchises f ON f.id = sp.franchise_id "
        "ORDER BY mh.id DESC LIMIT 8")
    return {"health": health, "kpis": kpis, "hosts": hosts[:8], "todo": todo, "activity": activity,
            "recent": [dict(r) for r in recent], "errors": log_lines(levels=("ERROR",), limit=6),
            "at": now}


def _size(path: Path | None) -> str:
    try:
        size = os.path.getsize(path) if path else 0
    except OSError:
        size = 0
    return f"{size / 1024 / 1024:.0f} Mo" if size else "?"


# --- Sources : avancement de la résolution des liens ---------------------------------------------------

PROGRESS_TTL = 300
_LINK_SOURCE = ("JOIN site_langs sl ON sl.id = lk.site_lang_id JOIN site_seasons ss ON ss.id = sl.site_season_id "
                "JOIN site_pages sp ON sp.id = ss.site_page_id")


def sources_progress(db: Database, now: int | None = None) -> dict[int, dict]:
    """Par source : URL envoyables / mortes, file (nouveaux + revérifications), débit. Coûte quelques
    secondes sur une grosse base : calculé en fond (voir start_warmer) et gardé 5 minutes."""
    return _cached("progress", lambda: _progress(db, int(time.time()) if now is None else now), PROGRESS_TTL)


def cached_progress() -> tuple[dict[int, dict] | None, float | None]:
    """L'avancement déjà calculé (sans attendre), et son âge en secondes ; (None, None) au démarrage."""
    hit = _cache.get("progress")
    return (hit[1], time.monotonic() - hit[0]) if hit else (None, None)


def _progress(db: Database, now: int) -> dict[int, dict]:
    out: dict[int, dict] = {}
    blank = lambda: {"ok": 0, "dead": 0, "pending": 0, "new": 0, "recheck": 0, "last_hour": 0, "per_min": 0,
                     "eta_hours": None, "last_host": None, "last_at": None}
    for r in db.all(f"SELECT sp.source_id AS s, COUNT(*) AS n, IFNULL(SUM(rq.first_time), 0) AS new "
                    f"FROM resolve_queue rq JOIN link_keys lk ON lk.id = rq.link_key_id {_LINK_SOURCE} GROUP BY sp.source_id"):
        p = out.setdefault(r["s"], blank())
        p.update(pending=r["n"], new=r["new"], recheck=r["n"] - r["new"])
    for r in db.all(f"SELECT sp.source_id AS s, pu.status, COUNT(DISTINCT pu.id) AS n FROM link_keys lk "
                    f"JOIN player_urls pu ON pu.id = lk.url_id {_LINK_SOURCE} GROUP BY sp.source_id, pu.status"):
        p = out.setdefault(r["s"], blank())
        if r["status"] in ("ok", "dead"):
            p[r["status"]] = r["n"]
    for r in db.all(f"SELECT sp.source_id AS s, SUM(lk.resolved_at > ?) AS hour, SUM(lk.resolved_at > ?) AS five "
                    f"FROM link_keys lk {_LINK_SOURCE} WHERE lk.resolved_at > ? GROUP BY sp.source_id",
                    (now - 3600, now - 300, now - 3600)):
        p = out.setdefault(r["s"], blank())
        p["last_hour"] = r["hour"] or 0
        p["per_min"] = round((r["five"] or 0) / 5, 1)
    for source_id, p in out.items():
        last = db.one(f"SELECT lk.host, lk.resolved_at FROM link_keys lk {_LINK_SOURCE} "
                      "WHERE sp.source_id = ? AND lk.resolved_at IS NOT NULL ORDER BY lk.resolved_at DESC LIMIT 1",
                      (source_id,))
        if last:
            p.update(last_host=last["host"], last_at=last["resolved_at"])
        if p["per_min"]:
            p["eta_hours"] = round(p["pending"] / p["per_min"] / 60, 1)
    return out


def live_progress(db: Database, now: int | None = None) -> dict[int, dict]:
    """Ce qui bouge (file, débit, dernier lien), lu en quelques ms grâce aux index : pour la page
    Crawlers rafraîchie en direct. Les URL bonnes / mortes (plus chères) viennent du calcul en fond."""
    now = int(time.time()) if now is None else now
    every, _ = cached_progress()
    out = {k: dict(v) for k, v in (every or {}).items()}
    blank = lambda: {"ok": 0, "dead": 0, "pending": 0, "new": 0, "recheck": 0, "last_hour": 0, "per_min": 0,
                     "eta_hours": None, "last_host": None, "last_at": None}
    for p in out.values():
        p.update(pending=0, new=0, recheck=0, last_hour=0, per_min=0, eta_hours=None)
    # Compter la file (des centaines de milliers de lignes) coûte ~1 s : refait toutes les 30 s seulement.
    queue = _cached("queue", lambda: db.all("SELECT source_id AS s, COUNT(*) AS n, IFNULL(SUM(first_time), 0) AS new "
                                            "FROM resolve_queue WHERE source_id IS NOT NULL GROUP BY source_id"), 30)
    for r in queue:
        out.setdefault(r["s"], blank()).update(pending=r["n"], new=r["new"], recheck=r["n"] - r["new"])
    for r in db.all(f"SELECT sp.source_id AS s, COUNT(*) AS hour, SUM(lk.resolved_at > ?) AS five, "
                    f"MAX(lk.resolved_at) AS last FROM link_keys lk {_LINK_SOURCE} WHERE lk.resolved_at > ? "
                    f"GROUP BY sp.source_id", (now - 300, now - 3600)):
        p = out.setdefault(r["s"], blank())
        p.update(last_hour=r["hour"], per_min=round((r["five"] or 0) / 5, 1))
        last = db.one(f"SELECT lk.host FROM link_keys lk {_LINK_SOURCE} WHERE lk.resolved_at = ? AND sp.source_id = ? "
                      "LIMIT 1", (r["last"], r["s"]))
        p.update(last_at=r["last"], last_host=last["host"] if last else p.get("last_host"))
    for p in out.values():
        if p["per_min"]:
            p["eta_hours"] = round(p["pending"] / p["per_min"] / 60, 1)
    return out


def start_warmer(db: Database, hub=None, db_path: Path | None = None, every: int = 25) -> None:
    """Chiffres de l'admin préparés en fond : la vue d'ensemble et les pages s'ouvrent sans attendre."""
    import threading

    def loop():
        stop, tick = threading.Event(), 0
        stop.wait(15)                                   # laisser le serveur démarrer
        while True:
            try:
                now = int(time.time())
                _cache["overview"] = (time.monotonic(), _overview(db, hub, db_path, now))
                if tick % 2 == 0:
                    _cache["links"] = (time.monotonic(), _links(db, now))
                if tick % 5 == 0:
                    _cache["progress"] = (time.monotonic(), _progress(db, now))
            except Exception:                           # base occupée : au prochain tour
                pass
            tick += 1
            stop.wait(every)
    threading.Thread(target=loop, name="admin-stats", daemon=True).start()


# --- Liens et lecteurs ------------------------------------------------------------------------------

def host_stats(db: Database, now: int | None = None) -> list[dict]:
    """Par lecteur : liens, bons (envoyables), morts, et réussites / échecs des clients sur 24 h."""
    now = int(time.time()) if now is None else now
    day = now - 86400
    rows = db.all(
        "SELECT host, COUNT(*) AS total, SUM(status = 'ok' AND score > 0) AS good, "
        "SUM(status != 'ok' OR score <= 0) AS dead, SUM(IFNULL(last_ok, 0) >= ?) AS oks_day, "
        "SUM(IFNULL(last_fail, 0) >= ?) AS fails_day FROM player_urls GROUP BY host ORDER BY total DESC",
        (day, day))
    top = max((r["total"] for r in rows), default=1) or 1
    return [{"host": r["host"], "short": r["host"].split(".")[-2] if r["host"].count(".") else r["host"],
             "total": r["total"], "good": r["good"] or 0, "dead": r["dead"] or 0,
             "oks_day": r["oks_day"] or 0, "fails_day": r["fails_day"] or 0,
             "pct": round(100 * r["total"] / top)} for r in rows]


def links_page(db: Database, now: int | None = None) -> dict:
    now = int(time.time()) if now is None else now
    return _cached("links", lambda: _links(db, now), 60)


def _links(db: Database, now: int) -> dict:
    return {
        "hosts": host_stats(db, now),
        "queue": dict(db.one(
            "SELECT COUNT(*) AS total, SUM(attempts > 0) AS retried, SUM(last_error IS NOT NULL) AS errors, "
            "SUM(next_try_at IS NOT NULL AND next_try_at > ?) AS waiting, MIN(queued_at) AS oldest "
            "FROM resolve_queue", (now,))),
        "by_lang": [dict(r) for r in db.all(
            "SELECT lang, COUNT(*) AS n FROM player_urls GROUP BY lang ORDER BY n DESC")],
        "errors": [dict(r) for r in db.all(
            "SELECT last_error, COUNT(*) AS n FROM resolve_queue WHERE last_error IS NOT NULL "
            "GROUP BY last_error ORDER BY n DESC LIMIT 8")],
        "day": [dict(r) for r in db.all(
            "SELECT (first_seen / 3600) * 3600 AS hour, COUNT(*) AS n FROM player_urls WHERE first_seen >= ? "
            "GROUP BY hour ORDER BY hour", (now - 86400,))],
        "at": now,
    }


# --- Planning ---------------------------------------------------------------------------------------

def planning_page(db: Database) -> dict:
    rows = db.all(
        "SELECT p.weekday, p.lang, p.title, p.release_ts, p.episode, p.season_label, p.fetched_at, "
        "so.name AS source, sp.franchise_id, f.title AS franchise_title FROM planning p "
        "JOIN sources so ON so.id = p.source_id LEFT JOIN site_pages sp ON sp.id = p.site_page_id "
        "LEFT JOIN franchises f ON f.id = sp.franchise_id ORDER BY p.weekday, p.release_ts IS NULL, p.release_ts, p.title")
    days: dict[int, list] = {}
    for r in rows:
        days.setdefault(r["weekday"], []).append(dict(r))
    sources = [dict(r) for r in db.all(
        "SELECT so.name AS source, COUNT(*) AS n, MAX(p.fetched_at) AS fetched_at, "
        "SUM(sp.franchise_id IS NULL) AS unknown FROM planning p JOIN sources so ON so.id = p.source_id "
        "LEFT JOIN site_pages sp ON sp.id = p.site_page_id GROUP BY so.name")]
    return {"days": days, "sources": sources, "total": len(rows)}


# --- Journaux ---------------------------------------------------------------------------------------

LOG_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ (\w+)\s+\[([^\]]+)\] (.*)$")
LOG_DIR: Path | None = None


def log_lines(levels=("INFO", "WARNING", "ERROR"), limit: int = 300, search: str = "") -> list[dict]:
    """Dernières lignes de server.log (les plus récentes d'abord), filtrées par niveau et texte."""
    if LOG_DIR is None:
        return []
    path = LOG_DIR / "server.log"
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            tail = deque(handle, maxlen=20000)
    except OSError:
        return []
    search = (search or "").lower()
    out = []
    for raw in reversed(tail):
        match = LOG_LINE.match(raw.rstrip("\n"))
        if not match:
            continue
        when, level, name, text = match.groups()
        if level not in levels or (search and search not in raw.lower()):
            continue
        out.append({"when": when, "level": level, "name": name, "text": text[:600]})
        if len(out) >= limit:
            break
    return out
