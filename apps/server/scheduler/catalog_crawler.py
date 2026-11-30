"""Crawler de catalogue (étage 1, D12/D13) : un thread par source.

Boucle :
- toutes les heures, le planning passe en premier (animes du jour et sans jour) ;
- un anime du jour est revérifié peu après son heure de sortie, puis toutes les 15 min pendant
  3 h (D49) : le nouvel épisode est vu vite, ses liens passent en tête, le client le reçoit ;
- sinon, le catalogue complet, page par page, anime par anime, puis on recommence.
La position (page, index) est sauvée en base après chaque anime : un redémarrage reprend
là où on s'était arrêté.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Callable

from apps.server.core import catalog
from apps.server.core import egress as eg
from apps.server.core import sites
from apps.server.scrapers.base import (
    BlockedError, CatalogItem, DirectFetcher, FetchError, FlaresolverrFetcher, NotFoundError, Pacer,
    SeasonLangPage, SeriesDetails, Source,
)
from apps.server.scrapers.registry import SOURCES
from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("crawler.catalog")

PLANNING_INTERVAL = 3600
IDLE_WAIT = 30
ERROR_WAIT = 60
DIRECT_BLOCK_WAIT = 30 * 60
RELEASE_DELAY = 5 * 60          # première vérification 5 min après l'heure annoncée
RELEASE_WINDOW = 3 * 3600       # puis pendant 3 h
RELEASE_EVERY = 15 * 60


def release_today(release_ts: int, now: float) -> int:
    """Heure de sortie d'aujourd'hui : même heure que `release_ts` (le planning garde la date de la
    semaine où il a été lu)."""
    release, today = time.localtime(release_ts), time.localtime(now)
    return int(time.mktime((today.tm_year, today.tm_mon, today.tm_mday, release.tm_hour, release.tm_min, 0, 0, 0, -1)))


def due_rechecks(db: Database, source_id: int, now: float, last: dict) -> list:
    """Animes du jour dont l'heure de sortie vient de passer et pas revérifiés depuis 15 min."""
    weekday = time.localtime(now).tm_wday
    due = []
    for row in db.all("SELECT DISTINCT source_key, release_ts FROM planning WHERE source_id = ? AND weekday = ? "
                      "AND release_ts IS NOT NULL", (source_id, weekday)):
        start = release_today(row["release_ts"], now) + RELEASE_DELAY
        if start <= now <= start + RELEASE_WINDOW and now - last.get(row["source_key"], 0) >= RELEASE_EVERY \
                and row["source_key"] not in due:
            due.append(row["source_key"])
    return due


class CatalogCrawler:
    def __init__(self, db: Database, crawler_id: int, stop: threading.Event | None = None,
                 sleep: Callable[[float], None] | None = None,
                 fetcher_factory: Callable[[object], object] | None = None,
                 now: Callable[[], float] = time.time):
        self.db = db
        self.crawler_id = crawler_id
        self.stop = stop or threading.Event()
        self._sleep = sleep or (lambda s: self.stop.wait(s))
        self.fetcher_factory = fetcher_factory or self._default_fetcher
        self.now = now
        self._queue: list[str] = []        # clés prioritaires (planning)
        self._rechecked: dict[str, float] = {}   # clé -> dernière vérification après sa sortie

    # --- état en base ------------------------------------------------------
    def _row(self):
        return self.db.one(
            "SELECT c.*, s.name AS source_name, s.base_url, s.api_url, s.enabled AS source_enabled "
            "FROM crawlers c JOIN sources s ON s.id = c.source_id WHERE c.id = ?", (self.crawler_id,))

    def _save_cursor(self, cursor: dict) -> None:
        self.db.execute("UPDATE crawlers SET cursor_json = ? WHERE id = ?", (json.dumps(cursor), self.crawler_id))

    @staticmethod
    def _default_fetcher(row):
        if row["egress_id"] is None:
            return DirectFetcher()
        return FlaresolverrFetcher(eg.FlaresolverrClient(row["flaresolverr_url"]))

    def _source(self, row) -> Source | None:
        cls = SOURCES.get(row["source_name"])
        if cls is None:
            return None
        egress_row = None
        if row["egress_id"] is not None:
            egress_row = self.db.one("SELECT * FROM egresses WHERE id = ?", (row["egress_id"],))
            usable = {r["id"] for r in eg.usable_egresses(self.db)}
            if egress_row is None or egress_row["id"] not in usable:
                return None
        fetch_row = {"egress_id": row["egress_id"],
                     "flaresolverr_url": egress_row["flaresolverr_url"] if egress_row else None}
        return cls(row["base_url"], self.fetcher_factory(fetch_row), Pacer(row["delay_ms"]), api_url=row["api_url"])

    # --- un pas de travail ------------------------------------------------------
    def step(self) -> str:
        """Fait une unité de travail. Retourne ce qui a été fait (utile pour les tests et les logs)."""
        row = self._row()
        if row is None:
            return "deleted"
        if not row["enabled"] or not row["source_enabled"]:
            return "disabled"
        if not eg.usable_egresses(self.db):
            return "no_egress"            # D11 : sans sortie Flaresolverr OK, les scrapers sont en pause
        source = self._source(row)
        if source is None:
            return "egress_unavailable"

        cursor = catalog.crawler_cursor(row)
        try:
            for key in due_rechecks(self.db, row["source_id"], self.now(), self._rechecked):
                self._rechecked[key] = self.now()
                if key in self._queue:
                    self._queue.remove(key)
                self._queue.insert(0, key)           # sortie du jour : avant tout le reste
                log.info("[%s] %s : heure de sortie passée, revérification", row["source_name"], key)
            if self._queue:
                self._crawl_item(source, row, source.item(self._queue.pop(0)))
                return "priority"
            if self.now() - cursor.get("last_planning", 0) >= PLANNING_INTERVAL:
                self._planning(source, row, cursor)
                return "planning"
            return self._catalog_step(source, row, cursor)
        except BlockedError as exc:
            log.warning("[%s] bloqué : %s", row["source_name"], exc)
            cursor["last_error"] = f"blocked: {exc}"
            self._save_cursor(cursor)
            if row["egress_id"] is not None:
                eg.record_failure(self.db, row["egress_id"], banned=True)
            else:
                self._sleep(exc.retry_after or DIRECT_BLOCK_WAIT)
            return "blocked"
        except FetchError as exc:
            log.warning("[%s] erreur réseau : %s", row["source_name"], exc)
            cursor["last_error"] = str(exc)[:200]
            self._save_cursor(cursor)
            self._sleep(ERROR_WAIT)
            return "error"

    def _planning(self, source: Source, row, cursor: dict) -> None:
        items = source.planning()
        missing = catalog.store_planning(self.db, row["source_id"], items)
        weekday = time.localtime(self.now()).tm_wday
        today = [i.key for i in items if i.weekday in (weekday, 7)]
        # Les animes du jour d'abord (nouveaux épisodes), puis ceux qu'on ne connaît pas encore.
        for key in today + missing:
            if key not in self._queue:
                self._queue.append(key)
        cursor["last_planning"] = int(self.now())
        cursor.pop("last_error", None)
        self._save_cursor(cursor)
        log.info("[%s] planning : %d animes, %d à rafraîchir en priorité", row["source_name"], len(items), len(self._queue))

    def _catalog_step(self, source: Source, row, cursor: dict) -> str:
        if self.now() < cursor.get("next_lap_at", 0):
            return "lap_wait"                    # tour complet fini, pause de la source (FrAnime)
        page_number = cursor.get("page", 1)
        index = cursor.get("index", 0)
        page = source.catalog_page(page_number)
        if index >= len(page.items):
            next_page = page_number + 1
            if next_page > page.last_page:
                log.info("[%s] tour complet du catalogue terminé (%d pages)", row["source_name"], page.last_page)
                next_page = 1
                cursor["laps"] = cursor.get("laps", 0) + 1
                if source.lap_pause:
                    cursor["next_lap_at"] = int(self.now() + source.lap_pause)
            cursor.update(page=next_page, index=0, last_page=page.last_page)
            self._save_cursor(cursor)
            return "next_page"
        item = page.items[index]
        self._crawl_item(source, row, item)
        cursor.update(page=page_number, index=index + 1, last_page=page.last_page, last_item=item.key,
                      last_activity=int(self.now()))
        cursor.pop("last_error", None)
        self._save_cursor(cursor)
        return "item"

    def _crawl_item(self, source: Source, row, item: CatalogItem) -> None:
        try:
            details: SeriesDetails = source.series(item)
        except NotFoundError:
            catalog.mark_entry_gone(self.db, row["source_id"], item.key)
            return
        series_id, entry_id = catalog.upsert_series(self.db, row["source_id"], details)
        catalog.link_planning_entries(self.db, row["source_id"], details.key, entry_id)
        # Plan v3 : on range aussi la page dans les nouvelles tables (à côté de l'ancien catalogue).
        page_id = sites.store_page(self.db, row["source_id"], details)

        offsets: dict[tuple[int, str], int] = {}   # (saison, langue) -> épisodes des parties précédentes
        total_links = 0
        kept_paths: set[str] = set()
        for season in details.seasons:              # triées par (numéro, partie)
            try:
                first = source.season_lang(season, season.lang)
            except NotFoundError:
                log.info("[%s] %s : %s introuvable, ignorée", row["source_name"], details.title, season.label)
                continue
            pages: list[SeasonLangPage] = [first]
            for lang in first.available_langs:
                if lang != season.lang:
                    try:
                        pages.append(source.season_lang(season, lang))
                    except NotFoundError:
                        continue
            site_season_id = sites.store_season(self.db, page_id, season)
            for page in pages:
                if page.episode_count == 0:
                    continue                         # langue annoncée mais vide
                sites.store_lang(self.db, site_season_id, page,
                                 known_url=catalog.old_url_finder(self.db, entry_id, page.path))
                key = (season.number, page.lang)
                offset = offsets.get(key, 0) if season.part > 1 else 0
                stats = catalog.store_season_lang(self.db, series_id, entry_id, season, page, offset)
                kept_paths.add(page.path)
                offsets[key] = offset + page.episode_count
                total_links += stats["new_links"]
        removed = catalog.prune_seasons(self.db, entry_id, kept_paths)
        if catalog.drop_if_empty(self.db, series_id):
            log.info("[%s] %s : aucune saison (films/OAV seulement), pas ajouté au catalogue",
                     row["source_name"], details.title)
            return
        if removed:
            log.info("[%s] %s : %d saison(s)/langue(s) retirée(s) du site, supprimée(s)",
                     row["source_name"], details.title, removed)
        log.info("[%s] %s : %d saison(s), %d lien(s) à résoudre", row["source_name"], details.title,
                 len(details.seasons), total_links)

    # --- boucle -------------------------------------------------------------------
    def run(self) -> None:
        while not self.stop.is_set():
            try:
                result = self.step()
            except Exception:  # un bug sur un anime ne doit pas arrêter le crawler
                log.exception("Erreur inattendue dans le crawler %s", self.crawler_id)
                result = "error"
                self._sleep(ERROR_WAIT)
            if result == "deleted":
                return
            if result in ("disabled", "no_egress", "egress_unavailable", "lap_wait"):
                self._sleep(IDLE_WAIT)


class CatalogCrawlerManager:
    """Crée les lignes `crawlers` par défaut (un de catalogue et un de liens par source)
    et garde un thread par crawler : un crawler ajouté dans l'admin démarre tout seul."""

    def __init__(self, db: Database, check_interval: int = 30):
        self.db = db
        self.check_interval = check_interval
        self.stop = threading.Event()
        self._threads: dict[int, threading.Thread] = {}

    def ensure_rows(self) -> None:
        from apps.server.core.links import RESOLVERS
        for source in self.db.all("SELECT id, name FROM sources"):
            wanted = []
            if source["name"] in SOURCES:
                wanted.append(("catalog", 1500))
            if source["name"] in RESOLVERS:
                # FrAnime bannit vite : 10–15 s entre deux liens comme la v1 (D23).
                wanted.append(("links", getattr(RESOLVERS[source["name"]], "default_delay_ms", 1500)))
            for kind, delay in wanted:
                if self.db.one("SELECT 1 FROM crawlers WHERE source_id = ? AND kind = ?", (source["id"], kind)) is None:
                    self.db.execute("INSERT INTO crawlers (source_id, kind, egress_id, delay_ms, enabled) "
                                    "VALUES (?, ?, NULL, ?, 1)", (source["id"], kind, delay))

    def start(self) -> None:
        self.ensure_rows()
        threading.Thread(target=self._supervise, name="crawler-manager", daemon=True).start()

    def _supervise(self) -> None:
        from apps.server.scheduler.link_crawler import LinkCrawler
        while not self.stop.is_set():
            for row in self.db.all("SELECT id, kind FROM crawlers"):
                thread = self._threads.get(row["id"])
                if thread is None or not thread.is_alive():
                    cls = CatalogCrawler if row["kind"] == "catalog" else LinkCrawler
                    crawler = cls(self.db, row["id"], stop=self.stop)
                    thread = threading.Thread(target=crawler.run, name=f"{row['kind']}-{row['id']}", daemon=True)
                    thread.start()
                    self._threads[row["id"]] = thread
            self.stop.wait(self.check_interval)
