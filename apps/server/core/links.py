"""Résolution des liens (étage 2, D13 / D39).

Un lien `pending` (sans `url`) est une tâche. Un crawler de liens en réserve un, appelle le
site pour obtenir l'URL du lecteur, et l'enregistre. La file est partagée par tous les
crawlers de liens d'une source ; une réservation expire si le crawler meurt en route.

Ordre de traitement : séries affichées sur le site d'abord (indexées), parmi elles celles du
planning du jour, puis la priorité explicite (ex. demandée par un client), puis le reste.
"""
from __future__ import annotations

import json
import time

import requests

from apps.server.core.catalog import visible_series
from apps.shared.db import Database
from apps.shared.hosts import host_of, is_supported
from apps.shared.log import get_logger

log = get_logger("links")

LOCK_TTL = 10 * 60                 # une réservation plus vieille est reprise par un autre crawler
RETRY_BASE = 15 * 60               # 15 min, doublé à chaque échec
RETRY_MAX = 24 * 3600
MAX_ATTEMPTS = 6                   # au-delà : `dead` (relancé si le crawler de catalogue le revoit)
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class LinkError(Exception):
    """Échec pour CE lien (réessayé plus tard)."""


class RateLimited(Exception):
    def __init__(self, retry_after: float | None):
        super().__init__(f"limité ({retry_after or '?'} s)")
        self.retry_after = retry_after


class Blocked(Exception):
    """La sortie semble bannie (403 répétés, réponses de ban)."""


class NetworkError(Exception):
    """Réseau en panne : le lien est rendu à la file sans compter d'échec."""


# --- File ------------------------------------------------------------------------------

def claim(db: Database, source_id: int, crawler_id: int, now: int | None = None):
    """Réserve le prochain lien à résoudre pour cette source. Retourne la ligne ou None."""
    now = int(time.time()) if now is None else now
    with db.transaction():
        row = db.one(
            "SELECT el.id FROM episode_links el "
            "JOIN source_seasons ss ON ss.id = el.source_season_id "
            "JOIN source_entries se ON se.id = ss.source_entry_id "
            "JOIN seasons s ON s.id = ss.season_id JOIN series sr ON sr.id = s.series_id "
            "WHERE se.source_id = ? AND el.status = 'pending' AND el.next_try_at <= ? "
            "AND (el.locked_by IS NULL OR el.locked_at < ?) "
            # Suivi par un client (D49) : un épisode demandé passe devant les 50 000 autres.
            "ORDER BY EXISTS (SELECT 1 FROM client_subscriptions cs WHERE cs.series_id = sr.id "
            "AND (cs.season_id IS NULL OR cs.season_id = s.id) AND cs.lang = el.lang) DESC, "
            f"({visible_series('sr')}) DESC, "
            "EXISTS (SELECT 1 FROM planning p WHERE p.source_entry_id = se.id AND p.weekday = ?) DESC, "
            "el.priority DESC, el.id LIMIT 1",
            (source_id, now, now - LOCK_TTL, time.localtime(now).tm_wday))
        if row is None:
            return None
        db.execute("UPDATE episode_links SET locked_by = ?, locked_at = ? WHERE id = ?", (crawler_id, now, row["id"]))
    return db.one(
        "SELECT el.*, ss.jeton, ss.path AS season_path, se.source_key FROM episode_links el "
        "JOIN source_seasons ss ON ss.id = el.source_season_id JOIN source_entries se ON se.id = ss.source_entry_id "
        "WHERE el.id = ?", (row["id"],))


def mark_ok(db: Database, link_id: int, url: str) -> str:
    now = int(time.time())
    if not is_supported(url):
        db.execute("UPDATE episode_links SET status = 'dead', url = ?, last_error = 'lecteur non lu par mp4mdl', "
                   "locked_by = NULL, resolved_at = ? WHERE id = ?", (url, now, link_id))
        return "dead"
    db.execute("UPDATE episode_links SET status = 'ok', url = ?, host = ?, last_error = NULL, locked_by = NULL, "
               "resolved_at = ? WHERE id = ?", (url, host_of(url), now, link_id))
    return "ok"


def mark_failed(db: Database, link_id: int, error: str) -> str:
    row = db.one("SELECT attempts FROM episode_links WHERE id = ?", (link_id,))
    attempts = (row["attempts"] if row else 0) + 1
    if attempts >= MAX_ATTEMPTS:
        db.execute("UPDATE episode_links SET status = 'dead', attempts = ?, last_error = ?, locked_by = NULL "
                   "WHERE id = ?", (attempts, error[:200], link_id))
        return "dead"
    wait = min(RETRY_BASE * 2 ** (attempts - 1), RETRY_MAX)
    db.execute("UPDATE episode_links SET attempts = ?, next_try_at = ?, last_error = ?, locked_by = NULL WHERE id = ?",
               (attempts, int(time.time()) + wait, error[:200], link_id))
    return "retry"


def release(db: Database, link_id: int, delay: int = 0) -> None:
    db.execute("UPDATE episode_links SET locked_by = NULL, next_try_at = ? WHERE id = ?",
               (int(time.time()) + delay, link_id))


def progress(db: Database, source_id: int | None = None) -> dict:
    where, params = "", ()
    if source_id is not None:
        where = ("WHERE el.source_season_id IN (SELECT ss.id FROM source_seasons ss JOIN source_entries se "
                 "ON se.id = ss.source_entry_id WHERE se.source_id = ?)")
        params = (source_id,)
    rows = db.all(f"SELECT el.status, COUNT(*) AS n FROM episode_links el {where} GROUP BY el.status", params)
    counts = {r["status"]: r["n"] for r in rows}
    resolved_last_hour = db.one(
        f"SELECT COUNT(*) AS n FROM episode_links el {where} {'AND' if where else 'WHERE'} el.resolved_at > ?",
        (*params, int(time.time()) - 3600))["n"]
    and_ = "AND" if where else "WHERE"
    last_5min = db.one(f"SELECT COUNT(*) AS n FROM episode_links el {where} {and_} el.resolved_at > ?",
                       (*params, int(time.time()) - 300))["n"]
    last = db.one(f"SELECT el.host, el.resolved_at FROM episode_links el {where} {and_} el.resolved_at IS NOT NULL "
                  "ORDER BY el.resolved_at DESC LIMIT 1", params)
    per_min = round(last_5min / 5, 1)
    pending = counts.get("pending", 0)
    return {**counts, "last_hour": resolved_last_hour, "per_min": per_min,
            "eta_hours": round(pending / per_min / 60, 1) if per_min else None,
            "last_host": last["host"] if last else None, "last_at": last["resolved_at"] if last else None}


# --- Résolveur Anime-Sama ------------------------------------------------------------------

def fetch_headers(base_url: str, referer: str) -> dict:
    """Les en-têtes d'un appel JavaScript (fetch) fait par la page de la saison, comme le fait le site.
    lien.php répond « origine » aux requêtes marquées `Sec-Fetch-Site: none` (URL ouverte
    directement) — c'est ce qu'envoie le Chrome de Flaresolverr, d'où le passage en direct ou par
    un proxy HTTP Gluetun (D45 / D46)."""
    return {"Referer": referer, "Origin": base_url, "Accept": "*/*", "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin"}


class AnimeSamaResolver:
    """`GET /api/lien.php?j=<epsJeton>&l=<ID>` -> {"u": "https://…"} (D22)."""

    def __init__(self, base_url: str, proxy_url: str | None = None, session: requests.Session | None = None):
        self.base_url = base_url.rstrip("/")
        self.session = session or requests.Session()
        if proxy_url:
            self.session.proxies.update({"http": proxy_url, "https": proxy_url})
        self.session.headers.update({"User-Agent": BROWSER_UA, "Accept": "*/*"})

    def resolve(self, link) -> str:
        if not link["jeton"]:
            raise LinkError("jeton manquant (saison à recrawler)")
        url = f"{self.base_url}/api/lien.php"
        referer = f"{self.base_url}{link['season_path']}/"
        try:
            response = self.session.get(url, params={"j": link["jeton"], "l": link["link_key"]},
                                        headers=fetch_headers(self.base_url, referer), timeout=(10, 30))
        except (requests.exceptions.ProxyError, requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            raise NetworkError(str(exc)[:200]) from exc
        except requests.RequestException as exc:
            raise NetworkError(str(exc)[:200]) from exc

        retry_after = response.headers.get("Retry-After")
        body = response.text.strip()
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        error = data.get("erreur") if isinstance(data, dict) else None
        if response.status_code == 429 or error == "trop":
            try:
                raise RateLimited(float(retry_after) if retry_after else None)
            except ValueError:
                raise RateLimited(None) from None
        if response.status_code == 403:
            raise Blocked("HTTP 403")
        if response.status_code >= 500:
            raise NetworkError(f"HTTP {response.status_code}")
        if error:
            raise LinkError(f"lien.php : {error}")
        if response.status_code >= 400:
            raise LinkError(f"HTTP {response.status_code}")
        if isinstance(data, dict):
            for key in ("u", "url", "lien", "link"):
                value = data.get(key)
                if isinstance(value, str) and value.startswith("http"):
                    return value.strip()
        raise LinkError(f"réponse inattendue : {body[:80]}")


RESOLVERS = {"anime-sama": AnimeSamaResolver}
