"""Source Anime-Sama (D22). Parseurs purs + petite classe qui va chercher les pages.

Structure du site constatée le 2026-11-28 :
- catalogue : /catalogue/?type[]=Anime&page=N, cartes `div.as-carte-oeuvre[data-url][data-nom]`
- fiche : saisons en `a.oe-panneau` (les scans ont `oe-panneau-scan` ou `/scan/`)

On ne lit QUE ce qui sert à trouver les URL (D32) : titre, affiche, description, genres
viennent d'AniList.
- saison : `/catalogue/<slug>/saison<N>[-<partie>]/<langue>/`, langues dans
  `div.ct-langues a.ct-langue`, liens dans `<script data-source="bdd">` :
  `epsJeton`, `epsMeta = {id: [domaine]}`, `eps1..epsN = ["lien:ID", …]` (index = épisode)
- planning : /planning/, `div#0..6` (lundi..dimanche) + bloc `scrollBarStyled` (sans jour),
  cartes `div.planning-card[data-card-type=Anime][data-url][data-lien][data-carte-langue]`
"""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from apps.server.scrapers.base import (
    CatalogItem, CatalogPage, EpisodeLinkRef, PlanningItem, SeasonLangPage, SeasonRef,
    SeriesDetails, Source,
)

_SLUG = re.compile(r"/catalogue/([a-z0-9][a-z0-9\-]*)/?", re.I)
_SEASON = re.compile(r"^(saison|oav|ova|film|special|speciaux)s?(\d*)(?:-(\d+))?$", re.I)
_KINDS = {"saison": "tv", "oav": "ova", "ova": "ova", "film": "film", "special": "special", "speciaux": "special"}
# Autres versions d'une saison : « kai » / « kai2 » / « saison1kai » (version Kai), « saison1hs »
# (hors-série : souvent « Sans fillers » chez Bleach / Black Clover, mais aussi un spin-off comme
# « The Slime Diaries » ou un remake « Trigun 1998 »). Seuls Kai et « sans fillers » sont des
# variantes sûres ; les autres hors-séries gardent le nom du site et attendent l'admin.
_VARIANT = re.compile(r"^(?:saison(\d+)(?:-(\d+))?(hs|kai)|(kai)(\d*))$", re.I)
VARIANT_LABELS = {"kai": "Version Kai", "hs": "Sans fillers"}
_LANG = re.compile(r"^[a-z0-9]{2,8}$")
_BDD = re.compile(r'<script[^>]*data-source=["\']bdd["\'][^>]*>(.*?)</script>', re.S | re.I)
_JETON = re.compile(r'var\s+epsJeton\s*=\s*["\']([^"\']+)["\']')
_META = re.compile(r"var\s+epsMeta\s*=\s*(\{.*?\})\s*;", re.S)
_EPS = re.compile(r"var\s+eps(\d+)\s*=\s*(\[.*?\])\s*;", re.S)
_PANNEAU = re.compile(r'panneauAnime\(\s*["\']([^"\']+)["\']\s*,\s*["\']([^"\']+)["\']\s*\)')

# Anime-Sama masque une saison en mettant sa ligne en commentaire : /* … */, // … ou <!-- … -->.
_JS_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_JS_LINE_COMMENT = re.compile(r"^\s*//.*$", re.M)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)


def strip_comments(html: str) -> str:
    return _JS_LINE_COMMENT.sub("", _JS_BLOCK_COMMENT.sub("", _HTML_COMMENT.sub("", html)))


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "html.parser")


def _slug(path: str) -> str | None:
    match = _SLUG.search(path or "")
    return match.group(1).lower() if match else None




def _text(node) -> str:
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip() if node else ""


def normalize_lang(value: str) -> str | None:
    value = (value or "").strip().lower()
    return value if _LANG.match(value) else None


# --- Catalogue -----------------------------------------------------------------

def parse_catalog_page(html: str, page: int) -> CatalogPage:
    soup = _soup(html)
    items, seen = [], set()
    for card in soup.select("div.as-carte-oeuvre[data-url]"):
        badge = card.select_one(".as-badge-anime")
        if badge is None:
            continue  # scans, autres types
        path = urlparse(card["data-url"]).path
        key = _slug(path)
        if not key or key in seen:
            continue
        seen.add(key)
        title = (card.get("data-nom") or _text(card.select_one(".as-carte-titre"))).strip()
        items.append(CatalogItem(key=key, title=title or key, path=f"/catalogue/{key}/"))

    last_page = page
    for link in soup.find_all("a", href=True):
        query = parse_qs(urlparse(link["href"].replace("&amp;", "&")).query)
        for value in query.get("page", []):
            if value.isdigit():
                last_page = max(last_page, int(value))
    return CatalogPage(items=items, page=page, last_page=last_page)


# --- Fiche d'un anime ------------------------------------------------------------

def parse_season_target(target: str, slug: str) -> tuple[str, str, int, int, str] | None:
    """'saison3-2/vostfr' ou '/catalogue/x/saison3-2/vostfr' -> (chemin sans langue, langue, n, partie, catégorie).
    `oav/vostfr` -> catégorie ova, `film/vostfr` -> film (D53)."""
    target = urlparse(target).path.strip("/")
    prefix = f"catalogue/{slug}/"
    if target.lower().startswith(prefix):
        target = target[len(prefix):]
    parts = target.split("/")
    if len(parts) != 2:
        return None
    match = _SEASON.match(parts[0])
    lang = normalize_lang(parts[1])
    if not match or not lang:
        return None  # scan, hors-série inconnu…
    kind = _KINDS[match.group(1).lower()]
    if kind == "tv" and not match.group(2):
        return None
    number, part = int(match.group(2) or 1), int(match.group(3) or 1)
    return f"/catalogue/{slug}/{parts[0].lower()}", lang, number, part, kind


def parse_variant_target(target: str, slug: str) -> tuple[str, str, int, int, str] | None:
    """'kai/vostfr', 'saison1hs/vostfr' -> (chemin sans langue, langue, n° de la saison d'origine,
    partie, type de variante « kai » / « hs »)."""
    target = urlparse(target).path.strip("/")
    prefix = f"catalogue/{slug}/"
    if target.lower().startswith(prefix):
        target = target[len(prefix):]
    parts = target.split("/")
    if len(parts) != 2:
        return None
    match = _VARIANT.match(parts[0])
    lang = normalize_lang(parts[1])
    if not match or not lang:
        return None
    if match.group(4):                                   # kai, kai2
        return f"/catalogue/{slug}/{parts[0].lower()}", lang, int(match.group(5) or 1), 1, "kai"
    return (f"/catalogue/{slug}/{parts[0].lower()}", lang, int(match.group(1)), int(match.group(2) or 1),
            match.group(3).lower())


def parse_series_page(html: str, item: CatalogItem) -> SeriesDetails:
    html = strip_comments(html)
    soup = _soup(html)
    seasons: dict[tuple, SeasonRef] = {}
    order = {"tv": 0, "ova": 1, "special": 2, "film": 3}

    def add(label: str, target: str) -> None:
        parsed = parse_season_target(target, item.key)
        if parsed is None:
            variant = parse_variant_target(target, item.key)
            if variant is None:
                return
            path, lang, number, part, which = variant
            if which == "hs" and label.strip() and "filler" not in label.lower():
                hint = label.strip()                     # hors-série : le nom du site
            else:
                hint = VARIANT_LABELS[which]
            seasons.setdefault((0, number, part, which), SeasonRef(
                label=label.strip() or hint, path=path, lang=lang, number=number, part=part, kind="tv", variant=hint))
            return
        path, lang, number, part, kind = parsed
        seasons.setdefault((order[kind], number, part, ""), SeasonRef(
            label=label.strip() or f"Saison {number}", path=path, lang=lang, number=number, part=part, kind=kind))

    for link in soup.select("a.oe-panneau[href]"):
        if "oe-panneau-scan" in (link.get("class") or []):
            continue
        add(_text(link.select_one(".oe-panneau-nom")), link["href"])
    if not seasons:
        # Page non rendue (sans Flaresolverr) : les panneaux sont des appels JS.
        for label, target in _PANNEAU.findall(html):
            if label.lower() in ("nom", "url") or target.lower() in ("nom", "url"):
                continue
            add(label, target)

    return SeriesDetails(key=item.key, title=item.title, path=item.path,
                         seasons=[seasons[k] for k in sorted(seasons)])


# --- Page d'une saison dans une langue ---------------------------------------------

def parse_season_page(html: str, path: str, lang: str) -> SeasonLangPage:
    soup = _soup(html)
    available = []
    for link in soup.select("div.ct-langues a.ct-langue[href]"):
        code = normalize_lang(link["href"].rstrip("/").split("/")[-1])
        if code and code not in available:
            available.append(code)

    page = SeasonLangPage(lang=lang, path=path, available_langs=available, jeton=None)
    match = _BDD.search(html)
    if not match:
        return page
    script = match.group(1)
    jeton = _JETON.search(script)
    meta_match = _META.search(script)
    try:
        meta = json.loads(meta_match.group(1)) if meta_match else {}
    except ValueError:
        meta = {}
    page.jeton = jeton.group(1) if jeton else None

    players = []
    for number, raw in sorted(((int(n), raw) for n, raw in _EPS.findall(script)), key=lambda x: x[0]):
        try:
            players.append(json.loads(raw))
        except ValueError:
            continue
    count = max((len(p) for p in players), default=0)
    episodes: list[list[EpisodeLinkRef]] = [[] for _ in range(count)]
    for player in players:
        for index, entry in enumerate(player):
            if not isinstance(entry, str) or not entry:
                continue
            link_id = entry.split(":", 1)[-1].strip()
            domains = meta.get(link_id)
            host = domains[0].lower() if isinstance(domains, list) and domains else ""
            # Plan v3 : on garde tous les lecteurs ; seuls ceux que mp4mdl lit sont envoyés aux clients.
            if all(ref.link_key != link_id for ref in episodes[index]):
                episodes[index].append(EpisodeLinkRef(link_key=link_id, host=host))
    # Les épisodes sans aucun lecteur lisible restent (liste vide) : la numérotation ne bouge pas.
    page.episodes = episodes
    return page


# --- Planning --------------------------------------------------------------------------

_PLAN_INFO = re.compile(r"saison\s*(\d+)|(film|oav|ova|sp[ée]cial)|[ée]pisode\s*(\d+)", re.I)


def planning_season_label(path: str, info: str = "") -> tuple[str | None, int | None]:
    """« Saison 1 · Épisode 9 » / chemin « …/saison2/vf » -> (« S2 », 9)."""
    label, episode = None, None
    for season, other, ep in _PLAN_INFO.findall(info or ""):
        if season and label is None:
            label = f"S{int(season)}"
        elif other and label is None:
            label = "Film" if other.lower() == "film" else "OAV"
        elif ep:
            episode = int(ep)
    if label is None:
        part = (path.rstrip("/").split("/")[-2:-1] or [""])[0].lower()
        match = re.match(r"(saison|film|oav|ova)(\d*)", part)
        if match:
            kind, number = match.groups()
            label = f"S{int(number or 1)}" if kind == "saison" else ("Film" if kind == "film" else "OAV")
    return label, episode


def _planning_cards(container, weekday: int) -> list[PlanningItem]:
    found = []
    for card in container.select("div.planning-card[data-url]"):
        classes = card.get("class") or []
        # Rendue par JS : data-card-type / data-carte-langue. Page brute : seulement les classes.
        card_type = (card.get("data-card-type") or ("Anime" if "Anime" in classes else "")).lower()
        if card_type != "anime":
            continue
        key = _slug(card["data-url"])
        target = card.get("data-lien") or ""
        lang = normalize_lang(card.get("data-carte-langue") or target.rstrip("/").split("/")[-1])
        if not key or not lang:
            continue
        release = card.get("data-heure-ts") or card.get("data-release-ts") or ""
        # Image : la petite version du site (vignette), sinon l'affiche complète.
        thumb = card.select_one(".as-carte-image img")
        image = (thumb.get("src") if thumb else None) or card.get("data-img") or None
        info = card.select_one(".as-carte-info [data-long]")
        label, episode = planning_season_label(urlparse(target).path, info.get_text(" ", strip=True) if info else "")
        found.append(PlanningItem(weekday=weekday, key=key, title=(card.get("data-nom") or key).strip(),
                                  season_path=urlparse(target).path.rstrip("/"), lang=lang,
                                  release_ts=int(release) if release.isdigit() else None,
                                  image_url=image if image and image.startswith("https://") else None,
                                  season_label=label, episode=episode))
    return found


def parse_planning(html: str) -> list[PlanningItem]:
    soup = _soup(html)
    items = []
    for day in range(7):
        container = soup.find("div", id=str(day))
        if container is not None:
            items.extend(_planning_cards(container, day))
    no_day = soup.find("div", class_=lambda c: c and "scrollBarStyled" in c)
    if no_day is not None:
        items.extend(_planning_cards(no_day, 7))
    return items


# --- Source ----------------------------------------------------------------------------

class AnimeSamaSource(Source):
    name = "anime-sama"

    def catalog_page(self, page: int) -> CatalogPage:
        return parse_catalog_page(self.fetch(f"/catalogue/?type[]=Anime&page={page}"), page)

    def item(self, key: str) -> CatalogItem:
        # Nom provisoire tiré du slug, remplacé par AniList (D32).
        return CatalogItem(key=key, title=key.replace("-", " ").title(), path=f"/catalogue/{key}/")

    def series(self, item: CatalogItem) -> SeriesDetails:
        return parse_series_page(self.fetch(item.path, referer=self.url("/catalogue/")), item)

    def season_lang(self, season: SeasonRef, lang: str) -> SeasonLangPage:
        path = f"{season.path}/{lang}/"
        return parse_season_page(self.fetch(path, referer=self.url(season.path.rsplit("/", 1)[0] + "/")),
                                 path.rstrip("/"), lang)

    def planning(self) -> list[PlanningItem]:
        return parse_planning(self.fetch("/planning/"))
