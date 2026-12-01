"""Interface commune des sources (D12) et accès HTTP par une sortie (D15).

Un scraper ne touche jamais à la base : il lit des pages et rend des objets simples.
C'est le crawler (apps/server/scheduler) qui décide quoi enregistrer.
"""
from __future__ import annotations

import random
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import requests

from apps.server.core.egress import EgressError, FlaresolverrClient
from apps.shared.log import get_logger

log = get_logger("scraper")

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


# --- Erreurs ------------------------------------------------------------------

class FetchError(Exception):
    """Erreur passagère (réseau, 5xx). On réessaiera plus tard."""


class BlockedError(FetchError):
    """403 / 429 / défi Cloudflare non résolu : la sortie est probablement bannie."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class NotFoundError(FetchError):
    """404 : la page n'existe plus (anime retiré)."""


# --- Résultats des scrapers ---------------------------------------------------

@dataclass
class CatalogItem:
    key: str                      # identifiant stable sur la source (slug, id)
    title: str                    # nom provisoire, remplacé par AniList (D32)
    path: str                     # chemin relatif au domaine (D24)


@dataclass
class CatalogPage:
    items: list[CatalogItem]
    page: int
    last_page: int


@dataclass
class SeasonRef:
    label: str                    # « Saison 1 »
    path: str                     # /catalogue/fool-night/saison1 (sans la langue)
    lang: str                     # langue du lien trouvé sur la fiche (point de départ)
    number: int
    part: int = 1                 # saison3-2 -> number 3, part 2
    kind: str = "tv"              # tv | ova | film | special (D53)
    announced: int = 0            # épisodes annoncés par le site, même sans lecteur (FrAnime) ; 0 = inconnu
    variant: str = ""             # autre version d'une saison annoncée par le site (« Version Kai », « Sans fillers »)


@dataclass
class SeriesDetails:
    """Ce qu'une source donne d'un anime : seulement de quoi trouver les URL (D32).
    Titre définitif, affiche, description, année, genres : AniList."""
    key: str
    title: str                    # nom provisoire
    path: str
    seasons: list[SeasonRef]
    # Infos du site pour aider l'admin à reconnaître (dates, format, autres titres, lien Kitsu…).
    info: dict = field(default_factory=dict)


@dataclass
class EpisodeLinkRef:
    link_key: str                 # ID à résoudre (lien.php) ou URL d'API
    host: str


@dataclass
class SeasonLangPage:
    """Une saison dans une langue : liens à résoudre, par épisode (index 0 = épisode 1)."""
    lang: str
    path: str
    available_langs: list[str]
    jeton: str | None
    episodes: list[list[EpisodeLinkRef]] = field(default_factory=list)

    @property
    def episode_count(self) -> int:
        return len(self.episodes)


@dataclass
class PlanningItem:
    weekday: int                  # 0 = lundi … 6 = dimanche, 7 = sans jour
    key: str
    title: str
    season_path: str              # /catalogue/<slug>/saison1/vostfr
    lang: str
    release_ts: int | None = None # heure de sortie annoncée (timestamp), si le site la donne
    image_url: str | None = None  # affiche donnée par le site (refonte du planning)
    season_label: str | None = None   # « S1 », « OAV », « Film »
    episode: int | None = None    # prochain épisode


# --- Accès HTTP ---------------------------------------------------------------

class Fetcher(ABC):
    @abstractmethod
    def get(self, url: str, referer: str | None = None) -> str: ...


class DirectFetcher(Fetcher):
    """Requête directe avec l'IP du serveur (crawlers de catalogue seulement)."""

    def __init__(self, session: requests.Session | None = None, timeout: tuple = (10, 30)):
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": BROWSER_UA, "Accept-Language": "fr-FR,fr;q=0.9"})
        self.timeout = timeout

    def get(self, url: str, referer: str | None = None) -> str:
        headers = {"Referer": referer} if referer else {}
        try:
            response = self.session.get(url, headers=headers, timeout=self.timeout)
        except requests.RequestException as exc:
            raise FetchError(str(exc)) from exc
        return _check_response(response.status_code, response.text, response.headers.get("Retry-After"), url)


class FlaresolverrFetcher(Fetcher):
    """Requête par une sortie Flaresolverr (IP de la sortie, défis Cloudflare résolus)."""

    def __init__(self, client: FlaresolverrClient):
        self.client = client

    def get(self, url: str, referer: str | None = None) -> str:
        try:
            result = self.client.get(url)
        except EgressError as exc:
            if exc.key == "egress.solver_error":
                raise BlockedError(f"Flaresolverr : {exc.detail}") from exc
            raise FetchError(exc.key) from exc
        return _check_response(result.status, result.body, None, url)


def _check_response(status: int, body: str, retry_after, url: str) -> str:
    if status in (403, 429, 503) and _looks_blocked(body, status):
        wait = None
        try:
            wait = float(retry_after) if retry_after is not None else None
        except ValueError:
            pass
        raise BlockedError(f"HTTP {status} sur {url}", wait)
    if status == 404:
        raise NotFoundError(url)
    if status >= 400:
        raise FetchError(f"HTTP {status} sur {url}")
    return body


def _looks_blocked(body: str, status: int) -> bool:
    if status in (403, 429):
        return True
    lowered = body[:5000].lower()
    return "cloudflare" in lowered or "just a moment" in lowered or "cf-chl" in lowered


class Pacer:
    """Délai entre deux requêtes d'un crawler, avec un peu d'aléatoire."""

    def __init__(self, delay_ms: int, jitter: float = 0.3, sleep=time.sleep):
        self.delay = max(delay_ms, 0) / 1000
        self.jitter = jitter
        self._sleep = sleep
        self._last = 0.0

    def wait(self) -> None:
        if self.delay <= 0:
            return
        target = self.delay * random.uniform(1 - self.jitter, 1 + self.jitter)
        elapsed = time.monotonic() - self._last
        if elapsed < target:
            self._sleep(target - elapsed)
        self._last = time.monotonic()


# --- Interface d'une source ---------------------------------------------------

class Source(ABC):
    name: str
    lap_pause = 0                 # secondes d'attente après un tour complet du catalogue

    def __init__(self, base_url: str, fetcher: Fetcher, pacer: Pacer | None = None, api_url: str | None = None):
        self.base_url = base_url.rstrip("/")
        self.api_url = (api_url or "").rstrip("/")
        self.fetcher = fetcher
        self.pacer = pacer or Pacer(0)

    def url(self, path: str) -> str:
        return urljoin(self.base_url + "/", path.lstrip("/"))

    def fetch(self, path: str, referer: str | None = None) -> str:
        self.pacer.wait()
        return self.fetcher.get(self.url(path), referer=referer)

    @staticmethod
    def relative(url: str) -> str:
        """URL absolue -> chemin relatif (stocké en base, D24)."""
        parsed = urlparse(url)
        return parsed.path + (f"?{parsed.query}" if parsed.query else "")

    @abstractmethod
    def catalog_page(self, page: int) -> CatalogPage: ...

    @abstractmethod
    def item(self, key: str) -> CatalogItem:
        """Un anime connu seulement par sa clé (planning, revérification)."""

    @abstractmethod
    def series(self, item: CatalogItem) -> SeriesDetails: ...

    @abstractmethod
    def season_lang(self, season: SeasonRef, lang: str) -> SeasonLangPage | None: ...

    @abstractmethod
    def planning(self) -> list[PlanningItem]: ...
