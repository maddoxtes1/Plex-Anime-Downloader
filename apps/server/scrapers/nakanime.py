"""Source Nakanime (nakanime.tv). Parseurs purs + une classe qui va chercher les pages et l'API.

Constaté le 2026-12-02 (HAR d'une page d'épisode) :
- catalogue : `GET /sitemap.xml` (index) -> `/sitemap-anime/<n>.xml`, une URL
  `https://nakanime.tv/anime/<id>/<slug>` par anime (≈ 3 000). Les sitemaps ne sont pas derrière
  Cloudflare.
- page d'épisode `/anime/<id>/season/<s>/episode/<e>` (derrière Cloudflare, donc par Flaresolverr) :
  `<script id="episode-picker-data" type="application/json">` = toutes les saisons de l'anime
  `{animeId, seasons: [{id, number, name, episodes: [{number, title, isFiller}]}]}`,
  `<script id="episode-sidebar-data">` = la fiche (titre, affiche, année, format…) et
  `data-episode-id="<id>"` = l'identifiant de l'épisode, seul moyen de demander ses lecteurs.
- lecteurs : `POST /api/sources/anime` `{"title": "S1E2 – …", "anime_id", "episode_id",
  "turnstile_token": ""}` -> `[{id, url, host, language: "VF" | "VOSTFR", episodeId}]`.
- les réponses de l'API marquées `x-enc: 1` sont brouillées par un XOR : octet i ^ (a + b·(i mod 32)),
  `a` et `b` changeant selon la route. Une réponse JSON commence par `{` ou `[` puis `"`, `{` ou
  `]` : les deux premiers octets donnent la clé, le JSON valide confirme (voir `decode_body`).

Les liens de l'API sont déjà les URL des lecteurs : `link_key` = l'URL, le résolveur la rend telle
quelle (links.NakanimeResolver). Les lecteurs que mp4mdl ne lit pas (voe, mail.ru…) sont gardés
mais jamais envoyés aux clients (comme pour les autres sources).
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
from urllib.parse import unquote, urlparse

import requests

from apps.server.core.egress import EgressError, strip_pre
from apps.shared.log import get_logger
from apps.server.scrapers.base import (
    BROWSER_UA, BlockedError, CatalogItem, CatalogPage, EpisodeLinkRef, FetchError, FlaresolverrFetcher,
    NotFoundError, PlanningItem, SeasonLangPage, SeasonRef, SeriesDetails, Source, _check_response,
)

log = get_logger("scraper")

LANGS = {"vostfr": "vostfr", "vf": "vf"}         # langue de l'API (en minuscules) -> langue du catalogue
PLAYERS_TTL = 3 * 24 * 3600                       # lecteurs d'un épisode gardés en mémoire entre deux tours
EMPTY_TTL = 3600                                  # épisode sans lecteur : redemandé plus tôt
CACHE_MAX = 200_000
PAGE_RETRIES = 3
SOLVER_SESSION = "pad-nakanime"                   # session Flaresolverr gardée entre les pages
SOLVER_SESSION_TTL = 60                           # minutes : navigateur renouvelé de temps en temps
RETRY_WAIT = 10                                   # secondes, ×1 puis ×2 entre deux essais
SITEMAP_TTL = 30 * 60

_ANIME_URL = re.compile(r"/anime/(\d+)/([A-Za-z0-9][A-Za-z0-9\-]*)")
_EPISODE_URL = re.compile(r"/anime/(\d+)/season/(\d+)/episode/(\d+)")
_SEASON_NAME = [(re.compile(r"\b(?:oav|ova)s?\b", re.I), "ova"),
                (re.compile(r"\bfilms?\b|\bmovies?\b", re.I), "film"),
                (re.compile(r"\bsp[ée]cials?\b", re.I), "special")]
LABELS = {"tv": "Saison", "ova": "OAV", "film": "Film", "special": "Spécial"}
SITE_TZ = ZoneInfo("Europe/Paris")              # `releaseTime` « 14:00 » sans fuseau : heure de Paris
AVAILABLE_DELAY = dt.timedelta(minutes=20)       # le site affiche « Dispo vers 14:20 » pour une sortie à 14:00


class RefusedError(FetchError):
    """L'API refuse CET épisode (400 / 422) : il est compté sans lecteur, le reste de l'anime continue."""


# --- Déchiffrement de l'API -------------------------------------------------------------

def xor_stream(data: bytes, a: int, b: int) -> bytes:
    return bytes(x ^ ((a + b * (i % 32)) & 0xFF) for i, x in enumerate(data))


def decode_body(data: bytes):
    """Réponse `x-enc: 1` -> objet JSON. La clé (a, b) est déduite des deux premiers octets."""
    if not data:
        raise FetchError("Nakanime : réponse vide")
    if len(data) == 1:
        raise FetchError("Nakanime : réponse illisible")
    for first in b"{[":
        a = data[0] ^ first
        for second in b'"{]}[':
            b = ((data[1] ^ second) - a) & 0xFF
            try:
                return json.loads(xor_stream(data, a, b).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
    raise FetchError("Nakanime : réponse chiffrée illisible")


def parse_api(data: bytes, encrypted: bool):
    if encrypted:
        return decode_body(data)
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return decode_body(data)               # en-tête perdu : on tente quand même


# --- Parseurs des pages -----------------------------------------------------------------

def parse_sitemap_index(body: str) -> list[int]:
    """Numéros des sitemaps d'animes (`/sitemap-anime/<n>.xml`) listés dans l'index."""
    return sorted({int(n) for n in re.findall(r"/sitemap-anime/(\d+)\.xml", body or "")}) or [1]


def parse_sitemap_anime(body: str) -> list[CatalogItem]:
    """Les animes d'un sitemap, triés par id (ordre stable pour le curseur du crawler). Marche aussi
    sur le XML rendu par le Chrome de Flaresolverr (on ne lit que les URL)."""
    seen: dict[int, CatalogItem] = {}
    for match in _ANIME_URL.finditer(html.unescape(body or "")):
        anime_id, slug = int(match.group(1)), match.group(2)
        if slug == "season" or anime_id in seen:
            continue
        seen[anime_id] = CatalogItem(key=str(anime_id), title=slug.replace("-", " ").strip().title(),
                                     path=f"/anime/{anime_id}/{slug}")
    return [seen[k] for k in sorted(seen)]


def _script_json(page: str, element_id: str):
    match = re.search(r'<script[^>]*\bid="%s"[^>]*>(.*?)</script>' % re.escape(element_id), page or "", re.S)
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except ValueError:
        try:
            return json.loads(html.unescape(match.group(1)))
        except ValueError:
            return None


def episode_id(page: str) -> int | None:
    match = re.search(r'data-episode-id="(\d+)"', page or "")
    return int(match.group(1)) if match else None


def first_episode_path(page: str, anime_id: int) -> str | None:
    """Fiche de l'anime -> chemin de son premier épisode listé."""
    for match in _EPISODE_URL.finditer(page or ""):
        if int(match.group(1)) == anime_id:
            return match.group(0)
    return None


def season_kind(name: str, base: str) -> str:
    for pattern, kind in _SEASON_NAME:
        if pattern.search(name or ""):
            return kind
    return base


@dataclass
class NakanimeSeasonRef(SeasonRef):
    anime_id: int = 0
    episodes: tuple = ()           # ((numéro, titre), …) dans l'ordre du site


def parse_series(page: str, key: str, path: str = "") -> SeriesDetails:
    """Page d'épisode -> l'anime et ses saisons (lues dans `episode-picker-data`). Un film n'a pas
    cette liste : une seule saison d'un épisode, celui de la page. Page illisible : NotFoundError
    (l'anime est sauté, le crawler continue)."""
    picker = _script_json(page, "episode-picker-data")
    side = _script_json(page, "episode-sidebar-data") or {}
    if not isinstance(picker, dict) or not isinstance(picker.get("seasons"), list):
        current = _EPISODE_URL.search(path or "")
        if not side or current is None:
            raise NotFoundError(f"Nakanime : anime {key}, page d'épisode illisible")
        picker = {"animeId": int(current.group(1)), "seasons": [
            {"number": int(current.group(2)), "name": "Film" if side.get("isSingleEpisode") else "",
             "episodes": [{"number": int(current.group(3)), "title": str(side.get("title") or "")}]}]}
    anime_id = int(picker.get("animeId") or key)
    fmt = str(side.get("formatLabel") or "").strip().lower()
    base = "film" if fmt == "film" or side.get("isSingleEpisode") else "ova" if fmt in ("oav", "ova") else "tv"
    seasons: dict[tuple[int, int], NakanimeSeasonRef] = {}
    order = {"tv": 0, "ova": 1, "special": 2, "film": 3}
    for raw in picker["seasons"]:
        try:
            number = int(raw.get("number"))
        except (TypeError, ValueError):
            continue
        name = str(raw.get("name") or "")
        kind = season_kind(name, base)
        episodes = []
        for position, ep in enumerate(raw.get("episodes") or [], start=1):
            try:
                ep_number = int(ep.get("number"))
            except (TypeError, ValueError):
                ep_number = position
            episodes.append((ep_number, str(ep.get("title") or "")))
        if not episodes or (order[kind], number) in seasons:
            continue
        seasons[(order[kind], number)] = NakanimeSeasonRef(
            # Le genre fait partie du chemin quand il diffère de la fiche : « OAV 1 » et « Saison 1 »
            # restent deux saisons différentes même si le site leur donne le même numéro.
            label=f"{LABELS[kind]} {number}",
            path=f"/anime/{anime_id}/season/{number}" + (f"?k={kind}" if kind != base else ""), lang="vostfr",
            number=number, kind=kind, announced=len(episodes), anime_id=anime_id, episodes=tuple(episodes))
    title = str(side.get("title") or "").strip() or key
    slug = str(side.get("slug") or "").strip()
    info = {"format": side.get("formatLabel"), "start": side.get("seasonYear"), "titles": [title],
            "image": side.get("posterUrl"), "episodes": side.get("totalEpisodes"),
            "seasons": [{"title": r.get("name"), "episodes": len(r.get("episodes") or [])}
                        for r in picker["seasons"]][:30]}
    return SeriesDetails(key=str(anime_id), title=title,
                         path=f"/anime/{anime_id}/{slug}" if slug else f"/anime/{anime_id}",
                         seasons=[seasons[k] for k in sorted(seasons)],
                         info={k: v for k, v in info.items() if v})


def parse_players(data) -> dict[str, list[EpisodeLinkRef]]:
    """Réponse de `/api/sources/anime` -> {langue: [liens]} (URL du lecteur = link_key)."""
    by_lang: dict[str, list[EpisodeLinkRef]] = {}
    for row in data if isinstance(data, list) else []:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "").strip()
        lang = LANGS.get(str(row.get("language") or "").strip().lower())
        if lang is None or not url.startswith("https://"):
            continue
        host = (urlparse(url).hostname or "").lower()
        refs = by_lang.setdefault(lang, [])
        if all(r.link_key != url for r in refs):
            refs.append(EpisodeLinkRef(link_key=url, host=host))
    return by_lang


def build_lang_page(season: NakanimeSeasonRef, lang: str,
                    players: dict[int, dict[str, list[EpisodeLinkRef]]]) -> SeasonLangPage:
    """Les lecteurs de chaque épisode (par numéro) -> une saison dans une langue (index 0 = épisode 1)."""
    available = [l for l in LANGS.values() if any(p.get(l) for p in players.values())]
    numbers = [n for n, _ in season.episodes]
    last = max((n for n in numbers if players.get(n, {}).get(lang)), default=0)
    episodes = [list(players.get(n, {}).get(lang, [])) for n in range(1, last + 1)]
    sep = "&" if "?" in season.path else "?"
    return SeasonLangPage(lang=lang, path=f"{season.path}{sep}lang={lang}", available_langs=available,
                          jeton=None, episodes=episodes)


# --- Planning ---------------------------------------------------------------------------

def week_bounds(now: float) -> tuple[dt.date, dt.date]:
    """Lundi et dimanche de la semaine en cours : le site planifie loin, on ne garde que la semaine
    (le lundi suivant, l'appel suivant prend la nouvelle)."""
    today = dt.datetime.fromtimestamp(now, SITE_TZ).date()
    monday = today - dt.timedelta(days=today.weekday())
    return monday, monday + dt.timedelta(days=6)


def _first(row: dict, *keys):
    for key in keys:
        value = row.get(key)
        if value not in (None, "", []):
            return value
    return None


def iter_releases(obj, day=None):
    """Toutes les sorties d'une réponse de `/api/schedule`, avec le jour du groupe qui les contient.
    Forme constatée (2026-12-03) : `{days: [{date, episodes: [{id, number, title, seasonNumber,
    languages, anime: {id, title, posterUrl, releaseTime: "07:45"}}]}]}` (tolérant : liste plate aussi)."""
    if isinstance(obj, list):
        for value in obj:
            yield from iter_releases(value, day)
    elif isinstance(obj, dict):
        anime = obj.get("anime") if isinstance(obj.get("anime"), dict) else {}
        if obj.get("animeId") is not None or anime.get("id") is not None:
            yield obj, day
            return
        if isinstance(obj.get("date"), str) and any(isinstance(v, list) for v in obj.values()):
            day = obj["date"]
        for value in obj.values():
            if isinstance(value, (list, dict)):
                yield from iter_releases(value, day)


def _release_time(row: dict, day: str | None) -> dt.datetime | None:
    """`releaseTime` / `releaseAt` / `airingAt` : ISO (avec fuseau), timestamp, ou « HH:MM » + jour."""
    value = _first(row, "releaseAt", "releasedAt", "airingAt", "releaseDate", "releaseTime", "date")
    if isinstance(value, (int, float)) and value > 10**9:
        return dt.datetime.fromtimestamp(value / 1000 if value > 10**11 else value, SITE_TZ)
    if not isinstance(value, str):
        return None
    text = value.strip()
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=SITE_TZ)
    except ValueError:
        pass
    match = re.match(r"^(\d{1,2})[:h](\d{2})", text)
    date = row.get("date") if isinstance(row.get("date"), str) else day
    if match and date:
        try:
            base = dt.date.fromisoformat(date[:10])
        except ValueError:
            return None
        return dt.datetime(base.year, base.month, base.day, int(match.group(1)), int(match.group(2)), tzinfo=SITE_TZ)
    return None


def parse_schedule(data, monday: dt.date, sunday: dt.date) -> list[PlanningItem]:
    items: list[PlanningItem] = []
    seen = set()
    for row, day in iter_releases(data):
        anime = row.get("anime") if isinstance(row.get("anime"), dict) else {}
        try:
            anime_id = int(_first(row, "animeId") or anime.get("id"))
        except (TypeError, ValueError):
            continue
        when = _release_time(row, day) or (_release_time(anime, day) if anime else None)
        if when is None:
            continue
        local = when.astimezone(SITE_TZ)
        if not monday <= local.date() <= sunday:
            continue
        episode_obj = row.get("episode") if isinstance(row.get("episode"), dict) else {}
        season = _first(row, "seasonNumber") or episode_obj.get("seasonNumber") or 1
        number = _first(row, "episodeNumber", "number") or episode_obj.get("number") or (
            row.get("episode") if isinstance(row.get("episode"), int) else None)
        try:
            season, number = int(season), int(number) if number is not None else None
        except (TypeError, ValueError):
            continue
        langs = row.get("languages") or row.get("language") or anime.get("languages") or ["VOSTFR"]
        langs = [langs] if isinstance(langs, str) else langs
        title = str(_first(anime, "title", "name") or _first(row, "animeTitle", "title") or anime_id)
        poster = _first(anime, "posterUrl", "poster", "image") or _first(row, "posterUrl", "thumb")
        for raw in langs:
            lang = LANGS.get(str(raw.get("code") if isinstance(raw, dict) else raw).strip().lower())
            if lang is None or (anime_id, season, number, lang) in seen:
                continue
            seen.add((anime_id, season, number, lang))
            items.append(PlanningItem(
                weekday=local.weekday(), key=str(anime_id), title=title,
                season_path=f"/anime/{anime_id}/season/{season}?lang={lang}", lang=lang,
                release_ts=int((when + AVAILABLE_DELAY).timestamp()),
                image_url=poster if isinstance(poster, str) and poster.startswith("https://") else None,
                season_label=f"S{season}", episode=number))
    return items


# --- Cache des lecteurs (entre deux tours : une page Flaresolverr par épisode coûte cher) ----

_players: dict[tuple, tuple[float, dict]] = {}
_solver_sessions: set[str] = set()                # sorties Flaresolverr où la session existe
_sitemaps: dict[str, tuple[float, object]] = {}
_lock = threading.Lock()


def clear_cache() -> None:
    with _lock:
        _players.clear()
        _sitemaps.clear()
        _solver_sessions.clear()


def _cached_players(key: tuple, now: float):
    with _lock:
        hit = _players.get(key)
    if hit is None:
        return None
    ttl = PLAYERS_TTL if hit[1] else EMPTY_TTL
    return hit[1] if now - hit[0] < ttl else None


def _store_players(key: tuple, value: dict, now: float) -> None:
    with _lock:
        if len(_players) >= CACHE_MAX:
            for old in sorted(_players, key=lambda k: _players[k][0])[:CACHE_MAX // 10]:
                del _players[old]
        _players[key] = (now, value)


class NakanimeSource(Source):
    name = "nakanime"
    needs_flaresolverr = True      # pages d'épisode derrière Cloudflare (les sitemaps et l'API non)
    lap_pause = 12 * 3600          # une page par épisode : on ne relit pas le catalogue en boucle

    def __init__(self, base_url: str, fetcher, pacer=None, api_url: str | None = None,
                 session: requests.Session | None = None, clock=time.time, sleep=time.sleep):
        super().__init__(base_url, fetcher, pacer, api_url)
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": BROWSER_UA, "Accept": "application/json",
                                     "Accept-Language": "fr-FR,fr;q=0.9", "Origin": self.base_url})
        self.clock = clock
        self.sleep = sleep
        self._episode_ids: dict[tuple[int, int], int] = {}   # (saison, épisode) -> id déjà lu
        self.api_seconds = 0.0                                # temps passé dans l'API (log par saison)

    # --- accès ---------------------------------------------------------------------------
    def page(self, path: str) -> str:
        """Une page HTML. Par Flaresolverr, on garde aussi ses cookies (XSRF, session) et son
        navigateur pour les appels à l'API qui suivent."""
        if not isinstance(self.fetcher, FlaresolverrFetcher):
            return self.fetch(path)
        url = self.url(path)
        # Cloudflare rate parfois un défi (délai dépassé, 403 d'un coup) : un raté isolé ne doit pas
        # mettre la sortie en pause pour tout le monde. Bloqué seulement après RETRIES essais.
        for attempt in range(1, PAGE_RETRIES + 1):
            self.pacer.wait()
            try:
                result = self._solver_get(url)
                body = _check_response(result.status, result.body, None, url)
                break
            except EgressError as exc:
                if exc.key != "egress.solver_error":
                    raise FetchError(exc.key) from exc
                if "session" in exc.detail.lower():              # Flaresolverr redémarré : session perdue
                    with _lock:
                        _solver_sessions.discard(self.fetcher.client.base_url)
                error = BlockedError(f"Flaresolverr : {exc.detail}")
            except BlockedError as exc:
                error = exc
            log.info("[nakanime] %s : essai %d raté (%s)", path, attempt, error)
            if attempt == PAGE_RETRIES:
                raise error
            self.sleep(RETRY_WAIT * attempt)
        # Les cookies de CETTE page remplacent les précédents : les ajouter à chaque page faisait
        # grossir l'en-tête Cookie jusqu'au « 400 Request Header Or Cookie Too Large » du site.
        fresh = {c["name"]: str(c.get("value") or "") for c in result.cookies
                 if isinstance(c, dict) and c.get("name")}
        if fresh:
            self.session.cookies.clear()
            for name, value in fresh.items():
                self.session.cookies.set(name, value)
        if result.user_agent:
            self.session.headers["User-Agent"] = result.user_agent
        return body

    def _solver_get(self, url: str):
        """Par la session Flaresolverr de Nakanime (créée au besoin) : le défi Cloudflare n'est passé
        qu'une fois, les pages suivantes répondent en 1–2 s au lieu de 10–30 s."""
        client = self.fetcher.client
        with _lock:
            ready = client.base_url in _solver_sessions
        if not ready:
            client.create_session(SOLVER_SESSION)
            with _lock:
                _solver_sessions.add(client.base_url)
        return client.get(url, session=SOLVER_SESSION, session_ttl_minutes=SOLVER_SESSION_TTL)

    def api_post(self, path: str, payload: dict, referer: str):
        self.pacer.wait()
        headers = {"Content-Type": "application/json", "Referer": referer}
        token = self.session.cookies.get("XSRF-TOKEN")
        if token:
            headers["X-XSRF-TOKEN"] = unquote(token)
        started = time.monotonic()
        try:
            response = self.session.post(self.base_url + path, json=payload, headers=headers, timeout=(10, 30))
        except requests.RequestException as exc:
            raise FetchError(str(exc)[:200]) from exc
        finally:
            self.api_seconds += time.monotonic() - started
        if response.status_code == 429:
            retry = response.headers.get("Retry-After")
            raise BlockedError(f"HTTP 429 sur {path}", float(retry) if retry and retry.isdigit() else None)
        if response.status_code == 404:
            raise NotFoundError(path)
        if response.status_code in (400, 422):
            try:
                detail = json.dumps(parse_api(response.content, response.headers.get("x-enc") == "1"),
                                    ensure_ascii=False)[:300]
            except FetchError:
                detail = repr(response.content[:120])
            raise RefusedError(f"HTTP {response.status_code} sur {path} : {detail} (envoyé : "
                               f"{json.dumps(payload, ensure_ascii=False)})")
        if response.status_code >= 400:
            raise FetchError(f"HTTP {response.status_code} sur {path}")
        return parse_api(response.content, response.headers.get("x-enc") == "1")

    def text(self, path: str) -> str:
        """Sitemap (XML), en direct ou par Flaresolverr (XML affiché par Chrome)."""
        body = self.fetch(path)
        return html.unescape(strip_pre(body)) if "<pre" in body[:2000].lower() else body

    # --- catalogue -----------------------------------------------------------------------
    def _sitemap(self, path: str, parse):
        now = self.clock()
        with _lock:
            hit = _sitemaps.get(self.base_url + path)
        if hit and now - hit[0] < SITEMAP_TTL:
            return hit[1]
        value = parse(self.text(path))
        with _lock:
            _sitemaps[self.base_url + path] = (now, value)
        return value

    def catalog_page(self, page: int) -> CatalogPage:
        numbers = self._sitemap("/sitemap.xml", parse_sitemap_index)
        number = numbers[min(max(page, 1), len(numbers)) - 1]
        items = self._sitemap(f"/sitemap-anime/{number}.xml", parse_sitemap_anime)
        return CatalogPage(items=items, page=page, last_page=len(numbers))

    def item(self, key: str) -> CatalogItem:
        return CatalogItem(key=key, title=key, path=f"/anime/{key}")

    def series(self, item: CatalogItem) -> SeriesDetails:
        anime_id = int(item.key)
        path = f"/anime/{anime_id}/season/1/episode/1"
        try:
            page = self.page(path)
        except NotFoundError:
            # Pas de « saison 1 épisode 1 » (film, saison 0…) : le premier épisode de la fiche.
            path = first_episode_path(self.page(item.path), anime_id)
            if path is None:
                raise
            page = self.page(path)
        details = parse_series(page, item.key, path)
        found = _EPISODE_URL.search(path)
        current = episode_id(page)
        if found and current:
            self._episode_ids[(int(found.group(2)), int(found.group(3)))] = current
        return details

    def episode_players(self, season: NakanimeSeasonRef, number: int, title: str) -> dict:
        key = (self.base_url, season.anime_id, season.number, number)
        now = self.clock()
        cached = _cached_players(key, now)
        if cached is not None:
            return cached
        path = f"/anime/{season.anime_id}/season/{season.number}/episode/{number}"
        ep_id = self._episode_ids.get((season.number, number))
        if ep_id is None:
            try:
                ep_id = episode_id(self.page(path))
            except NotFoundError:
                ep_id = None
        if ep_id is None:
            _store_players(key, {}, now)
            return {}
        payload = {"title": f"S{season.number}E{number} – {title}".strip(" –"), "anime_id": season.anime_id,
                   "turnstile_token": "", "episode_id": ep_id}
        try:
            players = parse_players(self.api_post("/api/sources/anime", payload, self.url(path)))
        except (NotFoundError, RefusedError) as exc:
            log.info("[nakanime] %s : pas de lecteur (%s)", path, exc)
            players = {}
        _store_players(key, players, now)
        return players

    def season_lang(self, season: SeasonRef, lang: str) -> SeasonLangPage | None:
        if not isinstance(season, NakanimeSeasonRef):
            return None
        started, api_before = time.monotonic(), self.api_seconds
        players = {number: self.episode_players(season, number, title) for number, title in season.episodes}
        page = build_lang_page(season, lang, players)
        if lang == season.lang:
            log.info("[nakanime] anime %s, %s : %d épisode(s) lus en %.0f s, dont %.0f s d'API (%s)", season.anime_id,
                     season.label, len(season.episodes), time.monotonic() - started, self.api_seconds - api_before,
                     ", ".join(page.available_langs) or "aucune langue")
        return page

    def api_get(self, path: str):
        self.pacer.wait()
        try:
            response = self.session.get(self.base_url + path, headers={"Referer": self.url("/schedule")},
                                        timeout=(10, 30))
        except requests.RequestException as exc:
            raise FetchError(str(exc)[:200]) from exc
        if response.status_code == 429:
            raise BlockedError(f"HTTP 429 sur {path}")
        if response.status_code >= 400:
            raise FetchError(f"HTTP {response.status_code} sur {path}")
        return parse_api(response.content, response.headers.get("x-enc") == "1")

    def planning(self) -> list[PlanningItem]:
        """Page Calendrier : `GET /api/schedule?from=<lundi>&to=<dimanche>` (route lue dans le script
        de la page). Le site planifie plusieurs semaines : on ne garde que la semaine en cours."""
        monday, sunday = week_bounds(self.clock())
        data = self.api_get(f"/api/schedule?from={monday.isoformat()}&to={sunday.isoformat()}")
        items = parse_schedule(data, monday, sunday)
        if not items:
            log.warning("[nakanime] planning vide, réponse reçue : %s", json.dumps(data, ensure_ascii=False)[:600])
        else:
            log.info("[nakanime] planning : %d sortie(s) du %s au %s", len(items), monday, sunday)
        return items
