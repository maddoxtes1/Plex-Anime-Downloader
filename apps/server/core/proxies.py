"""Proxys HTTP (Gluetun `HTTPPROXY=on`), séparés des sorties Flaresolverr (D46).

lien.php d'Anime-Sama refuse Flaresolverr ; les crawlers de liens font donc des requêtes HTTP
normales, en direct ou à travers un de ces proxys (une IP VPN par Gluetun). Un proxy a le même
cycle de vie qu'une sortie : testé régulièrement, hors ligne s'il ne répond pas, en pause
(délai croissant) si le site le bannit.
"""
from __future__ import annotations

import time
from urllib.parse import urlparse

import requests

from apps.server.core.egress import DEFAULT_IP_CHECK_URL, EgressError, extract_ip, pause_seconds, validate_name
from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("proxies")


def normalize_proxy(url) -> str:
    """http://hôte:port, sans chemin ni identifiants."""
    if not isinstance(url, str) or not url.strip():
        raise EgressError("proxy.bad_url")
    parsed = urlparse(url.strip().rstrip("/"))
    if parsed.scheme != "http" or not parsed.hostname or not parsed.port:
        raise EgressError("proxy.bad_url")
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise EgressError("proxy.bad_url")
    return f"http://{parsed.netloc}"


def list_proxies(db: Database):
    return db.all("SELECT p.*, (SELECT COUNT(*) FROM crawlers c WHERE c.proxy_id = p.id) AS crawler_count "
                  "FROM proxies p ORDER BY p.name")


def add_proxy(db: Database, name, url) -> int:
    name, url = validate_name(name), normalize_proxy(url)
    if db.one("SELECT 1 FROM proxies WHERE name = ? OR url = ?", (name, url)):
        raise EgressError("proxy.duplicate")
    return db.execute("INSERT INTO proxies (name, url) VALUES (?, ?)", (name, url)).lastrowid


def delete_proxy(db: Database, proxy_id: int) -> None:
    db.execute("UPDATE crawlers SET proxy_id = NULL WHERE proxy_id = ?", (proxy_id,))   # repassent en direct
    db.execute("DELETE FROM proxies WHERE id = ?", (proxy_id,))


def record_ok(db: Database, proxy_id: int, ip: str | None) -> None:
    db.execute("UPDATE proxies SET status = 'ok', fail_streak = 0, paused_until = NULL, "
               "last_ip = COALESCE(?, last_ip), last_check = ? WHERE id = ?", (ip, int(time.time()), proxy_id))


def record_failure(db: Database, proxy_id: int, banned: bool = False) -> int:
    row = db.one("SELECT fail_streak FROM proxies WHERE id = ?", (proxy_id,))
    if row is None:
        return 0
    streak, now = row["fail_streak"] + 1, int(time.time())
    if banned:
        pause = pause_seconds(streak)
        db.execute("UPDATE proxies SET status = 'paused', fail_streak = ?, paused_until = ?, last_check = ? WHERE id = ?",
                   (streak, now + pause, now, proxy_id))
        log.warning("Proxy %s en pause %d min (échec n°%d)", proxy_id, pause // 60, streak)
        return pause
    db.execute("UPDATE proxies SET status = 'offline', fail_streak = ?, last_check = ? WHERE id = ?",
               (streak, now, proxy_id))
    return 0


def is_usable(db: Database, proxy_id: int, now: int | None = None) -> bool:
    now = int(time.time()) if now is None else now
    return db.one("SELECT 1 FROM proxies WHERE id = ? AND status = 'ok' AND (paused_until IS NULL OR paused_until <= ?)",
                  (proxy_id, now)) is not None


def public_ip(url: str, ip_check_url: str = DEFAULT_IP_CHECK_URL, session=None) -> str | None:
    """IP publique vue à travers le proxy, None s'il ne répond pas."""
    try:
        response = (session or requests).get(ip_check_url, proxies={"http": url, "https": url}, timeout=(5, 15))
        return extract_ip(response.text) if response.ok else None
    except (requests.RequestException, EgressError):
        return None


def check_proxy(db: Database, proxy, ip_check_url: str = DEFAULT_IP_CHECK_URL, ip_lookup=public_ip) -> dict:
    now = int(time.time())
    if proxy["status"] == "paused" and proxy["paused_until"] and proxy["paused_until"] > now:
        return {"ok": False, "status": "paused", "ip": proxy["last_ip"]}
    ip = ip_lookup(proxy["url"], ip_check_url)
    if ip is None:
        record_failure(db, proxy["id"])
        return {"ok": False, "status": "offline", "ip": proxy["last_ip"]}
    record_ok(db, proxy["id"], ip)
    return {"ok": True, "status": "ok", "ip": ip}
