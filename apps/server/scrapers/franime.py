"""Source FrAnime (D23 / D51). Parseurs purs + une classe qui va chercher l'API.

API constatée le 2026-11-29 :
- catalogue : `GET <api>/api/animes`, un seul gros JSON (≈ 2 500 animes, 11 Mo) :
  `[{id, title, titleO, titles{en_jp…}, saisons: [{title: "Saison 1", episodes: [
  {title, lang: {vo: {lecteurs: ["sibnet", …]}, vf: {…}}}]}]}]`.
  On le télécharge une fois par tour (cache en mémoire), chaque anime est ensuite lu dedans.
- planning : `GET <api>/api/calendrier_data` -> `{data: [{id_anime, title_anime, saison, jour,
  heures, minutes, lang, url_access_anime_page}]}` ; `saison` = le numéro de « Saison N ».
- lien : `GET <api>/api/anime/<id>/<index saison>/<index épisode>/<vo|vf>/<index lecteur>`
  -> texte `https://franime.fr/watch2/?a=…` (résolu par les crawlers de liens, voir links.py).

On ne garde que les saisons « Saison N » (films, OAV, sagas, versions censurées : ignorés, Q45)
et les lecteurs que mp4mdl sait lire (D5). Les infos (titre, affiche…) viennent d'AniList (D32).
Chemins stockés (D24) : ceux du site, `/anime/<slug>?s=<N>&lang=<vf|vostfr>&anime_id=<id>`.
"""
from __future__ import annotations

import html
import json
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlparse

from apps.server.core.egress import strip_pre
from apps.server.scrapers.base import (
    CatalogItem, CatalogPage, EpisodeLinkRef, FetchError, NotFoundError, PlanningItem, SeasonLangPage,
    SeasonRef, SeriesDetails, Source,
)

CATALOG_TTL = 30 * 60              # le gros JSON est retéléchargé au plus toutes les 30 min
_SEASON = re.compile(r"^\s*saison\s+(\d+)\s*$", re.I)
_OTHER = [(re.compile(r"^\s*(?:saison\s+)?(?:oav|oavs|ova|ovas)\s+(\d+)(?:\.\d+)?\s*$", re.I), "ova"),
          (re.compile(r"^\s*film\s+(\d+)\s*$", re.I), "film"),
          (re.compile(r"^\s*sp[ée]cials?\s+(\d+)(?:\.\d+)?\s*$", re.I), "special")]
# Format de la fiche (D53) : une fiche « OVA » ou « Film » de FrAnime a ses épisodes dans « Saison 1 ».
FORMATS = {"tv": "tv", "ona": "tv", "ova": "ova", "oav": "ova", "film": "film", "movie": "film", "special": "special"}
LABELS = {"tv": "Saison", "ova": "OAV", "film": "Film", "special": "Spécial"}
_DAYS = {"lundi": 0, "mardi": 1, "mercredi": 2, "jeudi": 3, "vendredi": 4, "samedi": 5, "dimanche": 6}
LANGS = {"vo": "vostfr", "vf": "vf"}          # langue FrAnime -> langue du catalogue
SITE_LANGS = {v: k for k, v in LANGS.items()}

# Nom du lecteur dans l'API -> hôte (seulement ceux que mp4mdl lit, D5). L'hôte réel est repris
# de l'URL une fois le lien résolu.
PLAYERS = {
    "sibnet": "video.sibnet.ru",
    "vidmoly": "vidmoly.to",
    "uqload": "uqload.is",
    "sendvid": "sendvid.com",
    "oneupload": "oneupload.to",
    "minochinos": "minochinos.com",
    "callistanise": "callistanise.com",
    "ansembed": "ansembed.net",
}


def slugify(title: str) -> str:
    """Comme le site : « Devil's Crest » -> devils-crest, « Ranma1/2 (2024) » -> ranma12-2024."""
    text = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode().lower()
    text = re.sub(r"[^a-z0-9\s]+", "", text)
    return re.sub(r"\s+", "-", text.strip())


def parse_json(body: str):
    """Réponse directe (JSON) ou par Flaresolverr (JSON dans <pre>, échappé en HTML)."""
    try:
        return json.loads(body)
    except ValueError:
        pass
    try:
        return json.loads(html.unescape(strip_pre(body)))
    except ValueError as exc:
        raise FetchError("FrAnime : réponse illisible") from exc


def has_players(episode: dict, code: str) -> bool:
    """FrAnime liste souvent une langue sans aucun lecteur (`"vf": {"lecteurs": []}`) : ce n'est pas
    une VF disponible."""
    return bool(((episode.get("lang") or {}).get(code) or {}).get("lecteurs"))


def season_path(slug: str, number: int, lang: str, anime_id, tag: str = "") -> str:
    path = f"/anime/{slug}?s={number}&lang={SITE_LANGS.get(lang, lang)}&anime_id={anime_id}"
    return path + (f"&k={tag}" if tag else "")


def anime_title(anime: dict) -> str:
    titles = anime.get("titles") or {}
    return (titles.get("en_jp") or anime.get("title") or anime.get("titleO") or str(anime.get("id"))).strip()


@dataclass
class FranimeSeasonRef(SeasonRef):
    anime_id: int = 0
    index: int = 0                 # position dans `saisons` (sert à l'URL de l'API)
    slug: str = ""
    tag: str = ""                  # « OAV 1 » dans une fiche TV : distingue son chemin de « Saison 1 »


def parse_series(anime: dict) -> SeriesDetails:
    anime_id = anime["id"]
    title = anime_title(anime)
    slug = slugify(anime.get("titleO") or anime.get("title") or title) or str(anime_id)
    base_kind = FORMATS.get(str(anime.get("format") or "tv").strip().lower(), "tv")
    seasons: dict[tuple[int, int], FranimeSeasonRef] = {}
    order = {"tv": 0, "ova": 1, "special": 2, "film": 3}
    for index, saison in enumerate(anime.get("saisons") or []):
        title_s = saison.get("title") or ""
        match, kind, tag = _SEASON.match(title_s), base_kind, ""
        if match is None:
            for pattern, other in _OTHER:
                match = pattern.match(title_s)
                if match:
                    kind, tag = other, other
                    break
        if not match:
            continue                                    # saga, version censurée, « Saison 2.5 »…
        number = int(match.group(1))
        listed = saison.get("episodes") or []
        langs = [lang for lang in LANGS if any(has_players(e, lang) for e in listed)]
        # Saison annoncée sans aucun lecteur : gardée (vide) pour être rangée d'avance.
        if not listed or (order[kind], number) in seasons:
            continue
        seasons[(order[kind], number)] = FranimeSeasonRef(
            # Le marqueur (« film », « ova »…) fait partie du chemin : « Film 1 » et « Saison 1 » ont
            # le même ?s=1 chez FrAnime, mais ce sont deux saisons différentes.
            label=f"{LABELS[kind]} {number}", path=f"/anime/{slug}?s={number}" + (f"&k={tag}" if tag else ""),
            lang=LANGS[langs[0]] if langs else "vostfr", number=number, announced=len(listed),
            kind=kind, anime_id=anime_id, index=index, slug=slug, tag=tag)
    return SeriesDetails(key=str(anime_id), title=title, path=f"/anime/{slug}?anime_id={anime_id}",
                         seasons=[seasons[k] for k in sorted(seasons)], info=series_info(anime))


def series_info(anime: dict) -> dict:
    """Ce que FrAnime dit de la fiche (pour l'admin) : format, dates, statut, autres titres, Kitsu."""
    titles = []
    for value in [anime.get("title"), anime.get("titleO"), *((anime.get("titles") or {}).values())]:
        value = str(value or "").strip()
        if value and value not in titles:
            titles.append(value)
    kitsu = re.search(r"/anime/(\d+)", str(anime.get("source_url") or ""))
    info = {"format": anime.get("format"), "start": anime.get("startDate"), "end": anime.get("endDate"),
            "status": anime.get("status"), "titles": titles[:6], "image": anime.get("affiche_small"),
            "kitsu": f"https://kitsu.app/anime/{kitsu.group(1)}" if kitsu else None,
            "seasons": [{"title": s.get("title"), "episodes": len(s.get("episodes") or [])}
                        for s in (anime.get("saisons") or [])][:30]}
    return {k: v for k, v in info.items() if v}


def parse_season_lang(anime: dict, season: FranimeSeasonRef, lang: str) -> SeasonLangPage | None:
    """Une saison dans une langue (`vf` / `vostfr`). Index 0 = épisode 1 ; un épisode sans lecteur
    lisible garde sa place (liste vide)."""
    code = SITE_LANGS.get(lang)
    saisons = anime.get("saisons") or []
    if code is None or season.index >= len(saisons):
        return None
    episodes_raw = saisons[season.index].get("episodes") or []
    available = [LANGS[c] for c in LANGS if any(has_players(e, c) for e in episodes_raw)]
    if lang not in available:
        # Langue sans aucun lecteur : page vide (la langue est ignorée, la saison est gardée).
        return SeasonLangPage(lang=lang, path=season_path(season.slug, season.number, lang, season.anime_id,
                                                          season.tag), available_langs=available, jeton=None, episodes=[])
    last = max((i for i, e in enumerate(episodes_raw) if has_players(e, code)), default=-1)
    episodes: list[list[EpisodeLinkRef]] = []
    for e_index in range(last + 1):
        players = ((episodes_raw[e_index].get("lang") or {}).get(code) or {}).get("lecteurs") or []
        refs = []
        for p_index, name in enumerate(players):
            player = str(name).strip().lower()
            if not player:
                continue
            # Plan v3 : on garde tous les lecteurs. Un lecteur inconnu garde son nom comme « hôte »
            # (visible dans l'admin) ; seuls ceux que mp4mdl lit sont envoyés aux clients.
            refs.append(EpisodeLinkRef(
                link_key=f"/api/anime/{season.anime_id}/{season.index}/{e_index}/{code}/{p_index}",
                host=PLAYERS.get(player, player)))
        episodes.append(refs)
    return SeasonLangPage(lang=lang, path=season_path(season.slug, season.number, lang, season.anime_id, season.tag),
                          available_langs=available, jeton=None, episodes=episodes)


def week_ts(weekday: int, hour: int, minute: int, now: float | None = None) -> int:
    """Heure de sortie de cette semaine (le crawler ne garde que l'heure et la minute, D49)."""
    now = time.time() if now is None else now
    today = time.localtime(now)
    day = time.mktime((today.tm_year, today.tm_mon, today.tm_mday + weekday - today.tm_wday,
                       hour, minute, 0, 0, 0, -1))
    return int(day)


def parse_planning(data, catalog: dict[int, dict] | None = None, now: float | None = None) -> list[PlanningItem]:
    catalog = catalog or {}
    items = []
    rows = data.get("data") if isinstance(data, dict) else None
    for row in rows or []:
        try:
            anime_id, number = int(row.get("id_anime")), int(row.get("saison"))
        except (TypeError, ValueError):
            continue
        lang = LANGS.get(str(row.get("lang") or "").lower())
        if lang is None:
            continue
        weekday = _DAYS.get(str(row.get("jour") or "").strip().lower(), 7)
        anime = catalog.get(anime_id)
        if anime is not None:
            slug = slugify(anime.get("titleO") or anime.get("title") or "") or str(anime_id)
        else:                                    # pas (encore) au catalogue : slug donné par le planning
            slug = urlparse(row.get("url_access_anime_page") or "").path.rstrip("/").split("/")[-1] or str(anime_id)
        release = None
        if weekday < 7 and isinstance(row.get("heures"), int) and isinstance(row.get("minutes"), int):
            release = week_ts(weekday, row["heures"], row["minutes"], now)
        image = row.get("affiche") or (anime or {}).get("affiche_small") or (anime or {}).get("affiche")
        try:
            episode = int(row.get("prochain_ep"))
        except (TypeError, ValueError):
            episode = None
        items.append(PlanningItem(weekday=weekday, key=str(anime_id), title=str(row.get("title_anime") or anime_id),
                                  season_path=season_path(slug, number, lang, anime_id), lang=lang,
                                  release_ts=release,
                                  image_url=image if isinstance(image, str) and image.startswith("https://") else None,
                                  season_label=f"S{number}", episode=episode))
    return items


# --- Cache du catalogue ----------------------------------------------------------------

_cache: dict[str, tuple[float, dict[int, dict]]] = {}
_cache_lock = threading.Lock()


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


class FranimeSource(Source):
    name = "franime"
    lap_pause = 30 * 60            # rien à gagner à relire les 2 500 animes en boucle

    def __init__(self, base_url: str, fetcher, pacer=None, api_url: str | None = None):
        super().__init__(base_url, fetcher, pacer, api_url or "https://api.franime.fr")

    def api(self, path: str):
        self.pacer.wait()
        return parse_json(self.fetcher.get(self.api_url + path, referer=self.base_url + "/"))

    def catalog(self, refresh: bool = False) -> dict[int, dict]:
        with _cache_lock:
            cached = _cache.get(self.api_url)
            if cached and not refresh and time.monotonic() - cached[0] < CATALOG_TTL:
                return cached[1]
        data = self.api("/api/animes")
        if not isinstance(data, list):
            raise FetchError("FrAnime : catalogue inattendu")
        by_id = {a["id"]: a for a in data if isinstance(a, dict) and isinstance(a.get("id"), int)}
        with _cache_lock:
            _cache[self.api_url] = (time.monotonic(), by_id)
        return by_id

    def catalog_page(self, page: int) -> CatalogPage:
        # Tout le catalogue tient dans une « page » ; le crawler avance anime par anime.
        items = [CatalogItem(key=str(i), title=anime_title(a), path=f"/anime/?anime_id={i}")
                 for i, a in sorted(self.catalog().items())]
        return CatalogPage(items=items, page=1, last_page=1)

    def item(self, key: str) -> CatalogItem:
        return CatalogItem(key=key, title=key, path=f"/anime/?anime_id={key}")

    def _anime(self, key: str) -> dict:
        try:
            anime = self.catalog().get(int(key))
        except ValueError:
            anime = None
        if anime is None:
            raise NotFoundError(f"FrAnime : anime {key} absent du catalogue")
        return anime

    def series(self, item: CatalogItem) -> SeriesDetails:
        return parse_series(self._anime(item.key))

    def season_lang(self, season: SeasonRef, lang: str) -> SeasonLangPage | None:
        if not isinstance(season, FranimeSeasonRef):
            return None
        page = parse_season_lang(self._anime(str(season.anime_id)), season, lang)
        if page is None:
            raise NotFoundError(f"FrAnime : {season.label} {lang}")
        return page

    def planning(self) -> list[PlanningItem]:
        data = self.api("/api/calendrier_data")
        try:
            catalog = self.catalog()
        except FetchError:
            catalog = {}
        return parse_planning(data, catalog)


def watch_url_ok(text: str, base_url: str) -> bool:
    return text.startswith(base_url.rstrip("/") + "/watch2")


def is_ban_answer(text: str) -> bool:
    """v1 : un ban se voit à une URL sibnet `shell.php` rendue directement à la place de watch2."""
    host = (urlparse(text).hostname or "").lower()
    return host in ("sibnet.ru", "video.sibnet.ru") and "shell.php" in text


def iframe_src(page: str) -> str | None:
    match = re.search(r"<iframe[^>]*\ssrc=[\"']([^\"']+)[\"']", page or "", re.I)
    return html.unescape(match.group(1)).strip() if match else None

