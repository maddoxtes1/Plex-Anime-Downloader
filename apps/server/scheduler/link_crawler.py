"""Crawler de liens (étage 2, D13 / D39) : un thread par ligne `crawlers` de type `links`.

lien.php d'Anime-Sama refuse Flaresolverr (erreur « origine ») : les crawlers de liens font des
requêtes HTTP normales, en direct (IP du serveur) ou à travers un proxy HTTP Gluetun
(HTTPPROXY=on), choisi par crawler parmi les proxys de l'admin (séparés des sorties) — D45 / D46.
"""
from __future__ import annotations

import random
import threading
import time
from typing import Callable

from apps.server.core import egress as eg
from apps.server.core import catalog, links, resolve
from apps.server.core import proxies
from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("crawler.links")

IDLE_WAIT = 30
RATE_LIMIT_WAIT = 30            # si le site ne donne pas de Retry-After
MAX_SLOWDOWN = 8                # délai normal x8 au plus après des limites
BANNED_AFTER = 3                # 403 ou limites d'affilée avant une longue pause
BANNED_PAUSE = 30 * 60


class LinkCrawler:
    def __init__(self, db: Database, crawler_id: int, stop: threading.Event | None = None,
                 sleep: Callable[[float], None] | None = None, resolver_factory=None):
        self.db = db
        self.crawler_id = crawler_id
        self.stop = stop or threading.Event()
        self._sleep = sleep or (lambda s: self.stop.wait(s))
        self.resolver_factory = resolver_factory or self._default_resolver
        self.slowdown = 1.0
        self.strikes = 0

    def _row(self):
        return self.db.one(
            "SELECT c.*, s.name AS source_name, s.base_url, s.api_url, s.enabled AS source_enabled, "
            "p.url AS proxy_url, p.name AS proxy_name FROM crawlers c JOIN sources s ON s.id = c.source_id "
            "LEFT JOIN proxies p ON p.id = c.proxy_id WHERE c.id = ?", (self.crawler_id,))

    def _solver_egress(self, row):
        """FrAnime : sortie Flaresolverr pour la page watch2. Celle choisie dans l'admin (on l'attend
        si elle est en pause, pour garder son IP), sinon la première OK. None = aucune utilisable."""
        usable = eg.usable_egresses(self.db)
        if row["egress_id"] is not None:
            return next((e for e in usable if e["id"] == row["egress_id"]), None)
        return usable[0] if usable else None

    def _default_resolver(self, row):
        cls = links.RESOLVERS.get(row["source_name"])
        if cls is None:
            return None
        if not getattr(cls, "needs_flaresolverr", False):
            return cls(row["base_url"], proxy_url=row["proxy_url"])
        chosen = self._solver_egress(row)
        return cls(row["base_url"], proxy_url=row["proxy_url"], api_url=row["api_url"],
                   flaresolverr_url=chosen["flaresolverr_url"] if chosen else None)

    def _pause(self) -> None:
        row = self.db.one("SELECT delay_ms FROM crawlers WHERE id = ?", (self.crawler_id,))
        delay = (row["delay_ms"] if row else 1500) / 1000 * self.slowdown
        self._sleep(delay * random.uniform(0.8, 1.3))

    def _banned(self, row) -> None:
        """IP bannie : le proxy passe en pause, ou longue pause en direct."""
        self.strikes = 0
        if row["proxy_id"] is not None:
            proxies.record_failure(self.db, row["proxy_id"], banned=True)
        else:
            self._sleep(BANNED_PAUSE)

    def step(self) -> str:
        row = self._row()
        if row is None:
            return "deleted"
        if not row["enabled"] or not row["source_enabled"]:
            return "disabled"
        if not eg.usable_egresses(self.db):
            return "no_egress"                       # D11 : sans sortie OK, les scrapers sont en pause
        if row["proxy_id"] is not None and not proxies.is_usable(self.db, row["proxy_id"]):
            return "proxy_unavailable"               # son proxy est en pause / hors ligne
        cls = links.RESOLVERS.get(row["source_name"])
        if getattr(cls, "needs_flaresolverr", False) and self._solver_egress(row) is None:
            return "egress_unavailable"              # FrAnime sans Flaresolverr : rien ne marche, on attend
        resolver = self.resolver_factory(row)
        if resolver is None:
            return "unsupported"

        # Plan v3 : la nouvelle file d'abord ; l'ancienne seulement quand la nouvelle est vide
        # (pendant la transition, chaque URL trouvée sert aussi à l'ancien catalogue).
        link = resolve.claim(self.db, row["source_id"], self.crawler_id)
        new_queue = link is not None
        if link is None:
            link = links.claim(self.db, row["source_id"], self.crawler_id)
        if link is None:
            return "idle"
        queue = _NewQueue(self.db, row["source_id"], link) if new_queue else _OldQueue(self.db, link)
        try:
            url = resolver.resolve(link)
        except links.RateLimited as exc:
            queue.release()
            self.slowdown = min(self.slowdown * 2, MAX_SLOWDOWN)
            self.strikes += 1
            log.warning("[%s] limité par le site, pause %s s (ralenti x%g)", row["source_name"],
                        exc.retry_after or RATE_LIMIT_WAIT, self.slowdown)
            if self.strikes >= BANNED_AFTER:
                self._banned(row)
            self._sleep(min(exc.retry_after or RATE_LIMIT_WAIT, 300))
            return "rate_limited"
        except links.SolverBlocked as exc:
            # Cloudflare pas passé sur watch2 : c'est la sortie Flaresolverr qui est en cause.
            queue.release()
            chosen = self._solver_egress(row)
            if chosen is not None:
                eg.record_failure(self.db, chosen["id"], banned=True)
            log.warning("[%s] sortie Flaresolverr bloquée (%s)", row["source_name"], exc)
            self._sleep(RATE_LIMIT_WAIT)
            return "egress_blocked"
        except links.Blocked as exc:
            queue.release()
            self.strikes += 1
            log.warning("[%s] bloqué (%s)", row["source_name"], exc)
            if self.strikes >= BANNED_AFTER:
                self._banned(row)
            self._sleep(RATE_LIMIT_WAIT)
            return "blocked"
        except links.NetworkError as exc:
            queue.release(delay=60)
            log.warning("[%s] réseau : %s", row["source_name"], exc)
            self._sleep(RATE_LIMIT_WAIT)
            return "network"
        except links.LinkError as exc:
            result = queue.failed(str(exc))
            self.strikes = 0
            self._pause()
            return f"failed_{result}"
        result = queue.ok(url)
        self.strikes = 0
        self.slowdown = max(1.0, self.slowdown * 0.9)   # on réaccélère doucement
        self._pause()
        return result

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                result = self.step()
            except Exception:
                log.exception("Erreur inattendue dans le crawler de liens %s", self.crawler_id)
                result = "error"
                self._sleep(IDLE_WAIT)
            if result == "deleted":
                return
            if result in ("disabled", "no_egress", "proxy_unavailable", "egress_unavailable", "unsupported", "idle"):
                self._sleep(IDLE_WAIT)


class _OldQueue:
    """Ancienne file (`episode_links`), le temps de la transition vers le plan v3."""

    def __init__(self, db: Database, link):
        self.db, self.id = db, link["id"]

    def release(self, delay: int = 0) -> None:
        links.release(self.db, self.id, delay=delay)

    def failed(self, error: str) -> str:
        return links.mark_failed(self.db, self.id, error)

    def ok(self, url: str) -> str:
        return links.mark_ok(self.db, self.id, url)


class _NewQueue:
    """File du plan v3 (`resolve_queue`). Une URL trouvée sert aussi à l'ancien catalogue."""

    def __init__(self, db: Database, source_id: int, link):
        self.db, self.source_id, self.link = db, source_id, link

    def release(self, delay: int = 0) -> None:
        resolve.release(self.db, self.link["id"], delay=delay)

    def failed(self, error: str) -> str:
        return resolve.mark_failed(self.db, self.link["id"], error)

    def ok(self, url: str) -> str:
        result = resolve.mark_ok(self.db, self.link["id"], url)
        catalog.mark_old_links_resolved(self.db, self.source_id, self.link["season_path"], self.link["link_key"], url)
        return result
