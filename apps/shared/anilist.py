"""AniList : client GraphQL et note des candidats, communs au serveur et au client.

Le serveur indexe son catalogue (apps/server/core/anilist.py) ; le client reconnaît les animes déjà
présents dans ses bibliothèques (apps/client/core/library.py), sans passer par le serveur.
Débit : AniList limite à ≈ 30-90 requêtes/min. Une requête toutes les 2,5 s, Retry-After respecté.
"""
from __future__ import annotations

import json
import re
import threading
import time
from difflib import SequenceMatcher

import requests

API_URL = "https://graphql.anilist.co"
MIN_INTERVAL = 2.5

# Champs pour reconnaître un anime (le serveur en demande plus, pour ses fiches).
LITE_FIELDS = """
  id
  title { romaji english native }
  synonyms
  coverImage { large }
  seasonYear
  startDate { year }
  format
  episodes
  siteUrl
"""


def queries(fields: str) -> tuple[str, str, str]:
    """(recherche, une fiche, plusieurs fiches) pour ces champs."""
    search = f"""
query ($search: String!) {{
  Page(perPage: 6) {{
    media(search: $search, type: ANIME, sort: SEARCH_MATCH) {{ {fields} }}
  }}
}}
"""
    media = f"query ($id: Int!) {{ Media(id: $id, type: ANIME) {{ {fields} }} }}"
    by_mal = f"query ($idMal: Int!) {{ Media(idMal: $idMal, type: ANIME) {{ {fields} }} }}"
    batch = f"""
query ($ids: [Int]) {{
  Page(perPage: 50) {{ media(id_in: $ids, type: ANIME) {{ {fields} }} }}
}}
"""
    return search, media, batch, by_mal


def flat(media: dict) -> dict:
    """Fiche brute de l'API -> forme à plat utilisée par la note (comme une ligne `anilist_media`)."""
    title = media.get("title") or {}
    return {"id": media["id"], "title_romaji": title.get("romaji"), "title_english": title.get("english"),
            "synonyms": media.get("synonyms") or [], "format": media.get("format"), "episodes": media.get("episodes"),
            "year": media.get("seasonYear") or (media.get("startDate") or {}).get("year"),
            "cover": (media.get("coverImage") or {}).get("large"), "site_url": media.get("siteUrl")}


class AniListError(Exception):
    pass


class RateLimited(AniListError):
    def __init__(self, retry_after: float):
        super().__init__(f"limité, réessayer dans {retry_after:.0f} s")
        self.retry_after = retry_after


class AniListClient:
    fields = LITE_FIELDS

    def __init__(self, session: requests.Session | None = None, min_interval: float = MIN_INTERVAL,
                 sleep=time.sleep):
        self.search_query, self.media_query, self.batch_query, self.mal_query = queries(self.fields)
        self.session = session or requests.Session()
        self.session.headers.update({"Content-Type": "application/json", "Accept": "application/json"})
        self.min_interval = min_interval
        self._sleep = sleep
        self._last = 0.0
        self._lock = threading.Lock()

    def _post(self, query: str, variables: dict) -> dict:
        with self._lock:
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                self._sleep(wait)
            self._last = time.monotonic()
            try:
                response = self.session.post(API_URL, json={"query": query, "variables": variables}, timeout=(5, 30))
            except requests.RequestException as exc:
                raise AniListError(str(exc)) from exc
        if response.status_code == 429:
            try:
                retry = float(response.headers.get("Retry-After", "60"))
            except ValueError:
                retry = 60.0
            raise RateLimited(retry)
        try:
            data = response.json()
        except ValueError as exc:
            raise AniListError(f"réponse illisible (HTTP {response.status_code})") from exc
        if response.status_code == 404:
            return {}
        if response.status_code >= 400 or data.get("errors"):
            message = (data.get("errors") or [{}])[0].get("message", f"HTTP {response.status_code}")
            raise AniListError(message)
        return data.get("data") or {}

    def search(self, text: str) -> list[dict]:
        return ((self._post(self.search_query, {"search": text}).get("Page") or {}).get("media")) or []

    def media(self, anilist_id: int) -> dict | None:
        return self._post(self.media_query, {"id": anilist_id}).get("Media")

    def media_by_mal(self, mal_id: int) -> dict | None:
        """Fiche AniList d'après l'id MyAnimeList (Anikoto le donne pour chaque fiche)."""
        return self._post(self.mal_query, {"idMal": mal_id}).get("Media")

    def media_batch(self, ids: list[int]) -> list[dict]:
        return ((self._post(self.batch_query, {"ids": ids}).get("Page") or {}).get("media")) or []


# --- Normalisation et note ---------------------------------------------------------

_ROMAN = {"ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10}
_ORDINAL = re.compile(r"\b(\d+)(?:st|nd|rd|th)\s+season\b")
_SEASON_N = re.compile(r"\b(?:season|saison|part|cour)\s*(\d+)\b")
_TRAILING_N = re.compile(r"\s(\d{1,2})$")


def normalize(text: str | None) -> str:
    import unicodedata
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", text)).strip()


def base_name(source_key: str) -> str:
    """`fool-night` -> `fool night` ; enlève un numéro de saison déjà présent dans le slug."""
    name = normalize(re.sub(r"[-_]+", " ", source_key))
    return re.sub(r"\s(?:saison|season)\s*\d+$", "", name)


def query_for(source_key: str, season_number: int) -> str:
    name = base_name(source_key)
    return name if season_number <= 1 else f"{name} {season_number}"


def sequel_number(title: str) -> int | None:
    """Numéro de suite détecté dans un titre AniList (« Season 2 », « 2nd Season », « II », « … 3 »)."""
    t = normalize(title)
    for pattern in (_ORDINAL, _SEASON_N):
        match = pattern.search(t)
        if match:
            return int(match.group(1))
    words = t.split()
    if words and words[-1] in _ROMAN:
        return _ROMAN[words[-1]]
    match = _TRAILING_N.search(t)
    if match and int(match.group(1)) < 30:
        return int(match.group(1))
    return None


def strip_sequel(title: str) -> str:
    t = normalize(title)
    t = _ORDINAL.sub("", t)
    t = _SEASON_N.sub("", t)
    words = t.split()
    if words and (words[-1] in _ROMAN or (words[-1].isdigit() and int(words[-1]) < 30)):
        words = words[:-1]
    return " ".join(words)


def media_titles(media) -> list[str]:
    synonyms = media["synonyms"]
    if isinstance(synonyms, str):
        synonyms = json.loads(synonyms or "[]")
    return [t for t in [media["title_romaji"], media["title_english"], *synonyms] if t]


KIND_FORMATS = {   # catégorie de la saison -> points de format AniList (D53)
    "tv": {"TV": 15, "TV_SHORT": 15, "ONA": 12, "OVA": 4, "SPECIAL": 4},
    "ova": {"OVA": 15, "SPECIAL": 10, "ONA": 8, "TV_SHORT": 4},
    "special": {"SPECIAL": 15, "OVA": 10, "ONA": 6, "TV_SHORT": 4},
    "film": {"MOVIE": 15, "SPECIAL": 4},
}


def score_candidate(name: str, season_number: int, episode_count: int, media, rank: int, kind: str = "tv") -> int:
    """Note sur 100 (poids adaptés du document d'indexation) :
    titre 45 · cohérence du numéro de saison 20 · format 15 · nombre d'épisodes 15 · rang AniList 5."""
    titles = media_titles(media)
    title_score = max((SequenceMatcher(None, name, strip_sequel(t)).ratio() for t in titles), default=0)
    points = title_score * 45

    numbers = {sequel_number(t) for t in titles[:2]} - {None}
    if kind != "tv":
        points += 10                   # « OAV 1 », « Film 2 » : numéro propre au site, pas une suite
    elif season_number <= 1:
        points += 20 if not numbers or 1 in numbers else 0
    elif season_number in numbers:
        points += 20
    elif not numbers:
        points += 5

    points += KIND_FORMATS.get(kind, KIND_FORMATS["tv"]).get(media["format"] or "", 0)

    total = media["episodes"]
    if not episode_count or not total:
        points += 8                    # encore en diffusion ou inconnu
    else:
        diff = abs(total - episode_count)
        points += 15 if diff == 0 else 10 if diff <= 2 else 5 if diff <= max(total, episode_count) * 0.25 else 0

    points += {0: 5, 1: 3, 2: 1}.get(rank, 0)
    return round(points)
