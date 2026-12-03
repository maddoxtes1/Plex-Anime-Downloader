"""Source Anikoto (anikoto.cz), site anglais. Parseurs purs + une classe qui va chercher les pages.

Constaté le 2026-12-03 (HAR d'une page d'épisode ; pas de défi Cloudflare) :
- catalogue : `/sitemap.xml` -> `/sitemap/list-<n>.xml` (≈ 500 animes chacun), une URL
  `https://anikoto.cz/watch/<slug>` par anime. Une fiche = UNE saison (la saison 2 a sa propre fiche).
- fiche `/watch/<slug>` : `#watch-main[data-id]` (id de l'anime), titre `<h1>`, titre japonais
  `data-jp`, « Type: ONA », « Aired: », « Episodes: », affiche `og:image`.
- épisodes : `GET /ajax/episode/list/<id>?vrf=` (X-Requested-With) -> `{"result": "<html>"}`,
  un `<a data-num data-sub="1" data-dub="1" data-ids="…" data-mal>` par épisode.
- serveurs (résolveur, links.AnikotoResolver) : `/ajax/server/list?servers=<data-ids>` -> boutons
  SUB / DUB avec `data-link-id`, puis `/ajax/server?get=<data-link-id>` -> `{"result": {"url": …}}`
  (lecteur MegaPlay, lu par mp4mdl 0.3.0).

Langues (le lecteur donne ~38 pistes de sous-titres, intégrées au mp4 par mp4mdl 0.3.0) :
SUB (audio japonais) -> « vostfr » (sous-titres français) et « vosten » (anglais) ;
DUB (audio anglais) -> « va » (sans sous-titres) et « vastfr » (sous-titres français).
`link_key` = `<data-ids>#<sub|dub>` ; le résolveur ajoute `#subs=fr|en|none` selon la langue.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
import threading
import time
from dataclasses import dataclass
from zoneinfo import ZoneInfo

import requests

from apps.server.scrapers.base import (
    BROWSER_UA, CatalogItem, CatalogPage, EpisodeLinkRef, FetchError, NotFoundError, PlanningItem,
    SeasonLangPage, SeasonRef, SeriesDetails, Source, _check_response,
)

# langue du catalogue -> (type du site, sous-titres demandés à mp4mdl)
VERSIONS = {"vostfr": ("sub", "fr"), "vosten": ("sub", "en"), "va": ("dub", "none"), "vastfr": ("dub", "fr")}
SITE_TYPES = {lang: site_type for lang, (site_type, _) in VERSIONS.items()}
PLAYER_HOST = "megaplay.buzz"
SITEMAP_TTL = 30 * 60
KINDS = {"tv": "tv", "ona": "tv", "ova": "ova", "special": "special", "movie": "film", "music": "special"}
LABELS = {"tv": "Saison", "ova": "OAV", "film": "Film", "special": "Spécial"}
_WATCH_URL = re.compile(r"/watch/([a-z0-9][a-z0-9\-]*)", re.I)


def parse_ajax(body: str) -> str:
    """Réponse `{"status": 200, "result": "<html>"}` -> le HTML."""
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise FetchError("Anikoto : réponse illisible") from exc
    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result, str):
        raise NotFoundError("Anikoto : réponse vide")
    return result


def parse_sitemap_index(body: str) -> list[int]:
    return sorted({int(n) for n in re.findall(r"/sitemap/list-(\d+)\.xml", body or "")}) or [1]


def parse_sitemap_list(body: str) -> list[CatalogItem]:
    """Les animes d'un sitemap (clé = slug, stable), triés par slug pour garder l'ordre du curseur."""
    seen: dict[str, CatalogItem] = {}
    for match in _WATCH_URL.finditer(html.unescape(body or "")):
        slug = match.group(1).lower()
        if slug not in seen:
            title = re.sub(r"-[a-z0-9]{5}$", "", slug).replace("-", " ").strip().title()
            seen[slug] = CatalogItem(key=slug, title=title or slug, path=f"/watch/{slug}")
    return [seen[k] for k in sorted(seen)]


def _text(fragment: str) -> str:
    """HTML -> texte. Le site échappe parfois deux fois (« &amp;amp; ») : on déséchappe jusqu'au bout."""
    text = re.sub(r"<[^>]+>", " ", fragment or "")
    for _ in range(3):
        unescaped = html.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    return " ".join(text.split())


def _meta(page: str, label: str) -> str:
    match = re.search(r"%s:\s*<span[^>]*>(.*?)</span>\s*</div>" % re.escape(label), page or "", re.S | re.I)
    if not match:
        return ""
    return _text(match.group(1))


@dataclass
class AnikotoSeasonRef(SeasonRef):
    anime_id: int = 0
    slug: str = ""


def parse_series(page: str, slug: str) -> tuple[SeriesDetails, int]:
    """Fiche -> l'anime (une seule saison) et son id (pour la liste des épisodes)."""
    found = re.search(r'id="watch-main"[^>]*\bdata-id="(\d+)"', page or "") or \
        re.search(r'\bdata-id="(\d+)"[^>]*\bdata-url="[^"]*/watch/', page or "")
    if not found:
        raise NotFoundError(f"Anikoto : {slug}, fiche sans id")
    anime_id = int(found.group(1))
    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S)
    title = _text(h1.group(1)) if h1 else slug
    jp = re.search(r'<h1[^>]*data-jp="([^"]+)"', page) or re.search(r'class="names?[^"]*"[^>]*>([^<]+)<', page)
    kind_raw = _meta(page, "Type").lower()
    kind = KINDS.get(kind_raw, "tv")
    try:
        announced = int(re.sub(r"\D", "", _meta(page, "Episodes")) or 0)
    except ValueError:
        announced = 0
    poster = re.search(r'<meta property="og:image" content="([^"]+)"', page)
    season = AnikotoSeasonRef(label=f"{LABELS[kind]} 1", path=f"/watch/{slug}", lang="vostfr", number=1,
                              kind=kind, announced=announced, anime_id=anime_id, slug=slug)
    titles = [t for t in [title, _text(jp.group(1)).rstrip(";") if jp else ""] if t]
    info = {"format": _meta(page, "Type"), "start": _meta(page, "Aired") or _meta(page, "Premiered"),
            "status": _meta(page, "Status"), "titles": titles,
            "image": poster.group(1) if poster else None, "episodes": announced}
    return SeriesDetails(key=slug, title=title, path=f"/watch/{slug}", seasons=[season],
                         info={k: v for k, v in info.items() if v}), anime_id


@dataclass
class EpisodeRow:
    number: int
    ids: str
    sub: bool
    dub: bool
    mal: int | None = None


def parse_episodes(fragment: str) -> list[EpisodeRow]:
    """HTML de `/ajax/episode/list` -> un épisode par numéro entier (12.5 et doublons ignorés)."""
    rows: dict[int, EpisodeRow] = {}
    for tag in re.findall(r"<a\b[^>]*\bdata-ids=\"[^\"]+\"[^>]*>", fragment or ""):
        attrs = dict(re.findall(r'\b(data-[a-z]+)="([^"]*)"', tag))
        try:
            number = int(attrs.get("data-num", ""))
        except ValueError:
            continue
        if number < 1 or number in rows:
            continue
        mal = attrs.get("data-mal", "")
        rows[number] = EpisodeRow(number=number, ids=attrs["data-ids"], sub=attrs.get("data-sub") == "1",
                                  dub=attrs.get("data-dub") == "1", mal=int(mal) if mal.isdigit() else None)
    return [rows[n] for n in sorted(rows)]


def build_lang_page(season: AnikotoSeasonRef, lang: str, episodes: list[EpisodeRow]) -> SeasonLangPage:
    site_type = SITE_TYPES[lang]
    available = [l for l, (t, _) in VERSIONS.items() if any(getattr(e, t) for e in episodes)]
    by_number = {e.number: e for e in episodes if getattr(e, site_type)}
    last = max(by_number, default=0)
    pages = [[EpisodeLinkRef(link_key=f"{by_number[n].ids}#{site_type}", host=PLAYER_HOST)] if n in by_number else []
             for n in range(1, last + 1)]
    return SeasonLangPage(lang=lang, path=f"{season.path}?lang={lang}", available_langs=available, jeton=None,
                          episodes=pages)


# --- Planning ----------------------------------------------------------------------------
# `/ajax/schedule/page?tz=0` : la semaine (lundi -> dimanche) avec le début de chaque jour
# (`.sc-day[data-time]`, minuit UTC avec tz=0) ; `/ajax/schedule/date?tz=0&time=<jour>` : les sorties du
# jour, `<a href="/watch/<slug>/ep-<n>?type=sub|dub"><div class="time">HH:MM</div>` (heure UTC).
PLANNING_TZ = ZoneInfo("Europe/Paris")            # jour de la semaine compté comme les autres sources


def parse_schedule_days(fragment: str) -> list[int]:
    return [int(t) for t in re.findall(r'class="sc-day[^"]*"\s+data-time="(\d+)"', fragment or "")]


def parse_schedule_day(fragment: str, day_start: int) -> list[PlanningItem]:
    items: list[PlanningItem] = []
    seen = set()
    for block in re.findall(r'<a\b[^>]*class="item"[^>]*>.*?</a>', fragment or "", re.S):
        link = re.search(r'href="[^"]*/watch/([a-z0-9][a-z0-9\-]*)/ep-(\d+)\?type=(sub|dub)"', block, re.I)
        clock = re.search(r'class="time"[^>]*>\s*(\d{1,2}):(\d{2})', block)
        if not link or not clock:
            continue
        slug, episode, site_type = link.group(1).lower(), int(link.group(2)), link.group(3).lower()
        name = re.search(r'class="title[^"]*"[^>]*>(.*?)</div>', block, re.S)
        title = _text(name.group(1)) if name else slug
        release = day_start + int(clock.group(1)) * 3600 + int(clock.group(2)) * 60
        weekday = dt.datetime.fromtimestamp(release, PLANNING_TZ).weekday()
        for lang, (version_type, _) in VERSIONS.items():
            if version_type != site_type or (slug, episode, lang) in seen:
                continue
            seen.add((slug, episode, lang))
            items.append(PlanningItem(weekday=weekday, key=slug, title=title,
                                      season_path=f"/watch/{slug}?lang={lang}", lang=lang, release_ts=release,
                                      season_label="S1", episode=episode))
    return items


# --- Source ------------------------------------------------------------------------------

_sitemaps: dict[str, tuple[float, object]] = {}
_lock = threading.Lock()


def clear_cache() -> None:
    with _lock:
        _sitemaps.clear()


class AnikotoSource(Source):
    name = "anikoto"

    def __init__(self, base_url: str, fetcher, pacer=None, api_url: str | None = None,
                 session: requests.Session | None = None, clock=time.time):
        super().__init__(base_url, fetcher, pacer, api_url)
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"})
        self.clock = clock
        self._episodes: dict[int, list[EpisodeRow]] = {}

    def ajax(self, path: str, referer: str) -> str:
        """Appel `/ajax/…` du site (en direct : pas de Cloudflare), réponse JSON -> HTML."""
        self.pacer.wait()
        url = self.url(path)
        try:
            response = self.session.get(url, headers={"X-Requested-With": "XMLHttpRequest", "Referer": referer,
                                                      "Accept": "application/json, text/javascript, */*; q=0.01"},
                                        timeout=(10, 30))
        except requests.RequestException as exc:
            raise FetchError(str(exc)[:200]) from exc
        return parse_ajax(_check_response(response.status_code, response.text, response.headers.get("Retry-After"), url))

    def _sitemap(self, path: str, parse):
        now = self.clock()
        with _lock:
            hit = _sitemaps.get(self.base_url + path)
        if hit and now - hit[0] < SITEMAP_TTL:
            return hit[1]
        value = parse(self.fetch(path))
        with _lock:
            _sitemaps[self.base_url + path] = (now, value)
        return value

    def catalog_page(self, page: int) -> CatalogPage:
        numbers = self._sitemap("/sitemap.xml", parse_sitemap_index)
        number = numbers[min(max(page, 1), len(numbers)) - 1]
        items = self._sitemap(f"/sitemap/list-{number}.xml", parse_sitemap_list)
        return CatalogPage(items=items, page=page, last_page=len(numbers))

    def item(self, key: str) -> CatalogItem:
        return CatalogItem(key=key, title=key, path=f"/watch/{key}")

    def series(self, item: CatalogItem) -> SeriesDetails:
        details, anime_id = parse_series(self.fetch(f"/watch/{item.key}"), item.key)
        episodes = parse_episodes(self.ajax(f"/ajax/episode/list/{anime_id}?vrf=", self.url(f"/watch/{item.key}")))
        self._episodes[anime_id] = episodes
        mal = next((e.mal for e in episodes if e.mal), None)
        if mal:
            # Id MyAnimeList de l'œuvre : la reconnaissance AniList le prend en premier (exact).
            details.info["mal"] = mal
            details.info["mal_url"] = f"https://myanimelist.net/anime/{mal}"
        return details

    def season_lang(self, season: SeasonRef, lang: str) -> SeasonLangPage | None:
        if not isinstance(season, AnikotoSeasonRef) or lang not in SITE_TYPES:
            return None
        episodes = self._episodes.get(season.anime_id)
        if episodes is None:
            episodes = parse_episodes(self.ajax(f"/ajax/episode/list/{season.anime_id}?vrf=", self.url(season.path)))
            self._episodes[season.anime_id] = episodes
        return build_lang_page(season, lang, episodes)

    def planning(self) -> list[PlanningItem]:
        """La semaine en cours (lundi -> dimanche, comme le site l'affiche) ; la suivante le lundi."""
        referer = self.url("/schedule")
        items: list[PlanningItem] = []
        for day_start in parse_schedule_days(self.ajax("/ajax/schedule/page?tz=0", referer)):
            items += parse_schedule_day(self.ajax(f"/ajax/schedule/date?tz=0&time={day_start}", referer), day_start)
        return items
