"""AniList : infos des animes et indexation des saisons (D32, D33).

Adapté de dev_stuff/anime_indexation_system.md :
- ce sont les **saisons** qui portent l'ID AniList (une saison peut changer de série sans le perdre) ;
- chaque candidat reçoit une **note sur 100** ; au-dessus du seuil auto -> associé, entre les deux
  seuils -> à valider par l'admin, en dessous -> non trouvé (nouvel essai plus tard) ;
- un choix de l'admin (`manual`) n'est **jamais** écrasé ; une note élevée ne remplace jamais
  une association existante ;
- chaque décision va dans `anilist_history`.
Pas encore repris : franchises et groupes, analyse des relations, prévisualisation.

Débit : AniList limite à ≈ 30-90 requêtes/min. Une requête toutes les 2,5 s, Retry-After
respecté, recherches en cache.
"""
from __future__ import annotations

import html
import json
import re
import threading
import time
from difflib import SequenceMatcher

import requests

from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("anilist")

API_URL = "https://graphql.anilist.co"
MIN_INTERVAL = 2.5
SEARCH_CACHE_TTL = 7 * 24 * 3600
NOT_FOUND_RETRY = 3 * 24 * 3600
DEFAULT_AUTO_THRESHOLD = 85
DEFAULT_REVIEW_THRESHOLD = 55
MIN_MARGIN = 5              # écart minimum avec le 2e candidat pour associer automatiquement

MEDIA_FIELDS = """
  id
  title { romaji english native }
  synonyms
  coverImage { extraLarge large }
  bannerImage
  description(asHtml: false)
  seasonYear
  startDate { year }
  format
  episodes
  status
  genres
  siteUrl
  averageScore
  studios(isMain: true) { nodes { name } }
  streamingEpisodes { title thumbnail }
  relations { edges { relationType(version: 2) node { id type format } } }
"""
DETAILS_VERSION = 5          # à augmenter quand MEDIA_FIELDS change : les fiches seront rafraîchies
SEARCH_QUERY = f"""
query ($search: String!) {{
  Page(perPage: 6) {{
    media(search: $search, type: ANIME, sort: SEARCH_MATCH) {{ {MEDIA_FIELDS} }}
  }}
}}
"""
MEDIA_QUERY = f"query ($id: Int!) {{ Media(id: $id, type: ANIME) {{ {MEDIA_FIELDS} }} }}"
BATCH_QUERY = f"""
query ($ids: [Int]) {{
  Page(perPage: 50) {{ media(id_in: $ids, type: ANIME) {{ {MEDIA_FIELDS} }} }}
}}
"""


class AniListError(Exception):
    pass


class RateLimited(AniListError):
    def __init__(self, retry_after: float):
        super().__init__(f"limité, réessayer dans {retry_after:.0f} s")
        self.retry_after = retry_after


class AniListClient:
    def __init__(self, session: requests.Session | None = None, min_interval: float = MIN_INTERVAL,
                 sleep=time.sleep):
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
        return ((self._post(SEARCH_QUERY, {"search": text}).get("Page") or {}).get("media")) or []

    def media(self, anilist_id: int) -> dict | None:
        return self._post(MEDIA_QUERY, {"id": anilist_id}).get("Media")

    def media_batch(self, ids: list[int]) -> list[dict]:
        return ((self._post(BATCH_QUERY, {"ids": ids}).get("Page") or {}).get("media")) or []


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


# --- Base ------------------------------------------------------------------------

def save_media(db: Database, media: dict) -> int:
    title = media.get("title") or {}
    cover = media.get("coverImage") or {}
    year = media.get("seasonYear") or (media.get("startDate") or {}).get("year")
    description = media.get("description")
    if description:
        description = re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", "\n", description))
        description = html.unescape(description).strip() or None   # &rsquo; &quot; …
    studios = [n.get("name") for n in ((media.get("studios") or {}).get("nodes") or []) if n.get("name")]
    streaming = [{"title": e.get("title"), "thumbnail": e.get("thumbnail")}
                 for e in (media.get("streamingEpisodes") or []) if e.get("title")]
    relations = [{"type": e.get("relationType"), "id": (e.get("node") or {}).get("id"),
                  "format": (e.get("node") or {}).get("format")}
                 for e in ((media.get("relations") or {}).get("edges") or [])
                 if (e.get("node") or {}).get("type") == "ANIME" and (e.get("node") or {}).get("id")]
    db.execute(
        "INSERT INTO anilist_media (id, title_romaji, title_english, title_native, synonyms, cover_url, banner_url, "
        "description, year, format, episodes, status, genres, site_url, average_score, studio, streaming_episodes, "
        "details_version, mal_id, updated_at, relations) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
        "title_romaji = excluded.title_romaji, title_english = excluded.title_english, "
        "title_native = excluded.title_native, synonyms = excluded.synonyms, cover_url = excluded.cover_url, "
        "banner_url = excluded.banner_url, description = excluded.description, year = excluded.year, "
        "format = excluded.format, episodes = excluded.episodes, status = excluded.status, "
        "genres = excluded.genres, site_url = excluded.site_url, average_score = excluded.average_score, "
        "studio = excluded.studio, streaming_episodes = excluded.streaming_episodes, "
        "details_version = excluded.details_version, mal_id = excluded.mal_id, updated_at = excluded.updated_at, "
        "relations = excluded.relations",
        (media["id"], title.get("romaji"), title.get("english"), title.get("native"),
         json.dumps(media.get("synonyms") or [], ensure_ascii=False),
         cover.get("extraLarge") or cover.get("large"), media.get("bannerImage"), description, year,
         media.get("format"), media.get("episodes"), media.get("status"),
         json.dumps(media.get("genres") or [], ensure_ascii=False), media.get("siteUrl"),
         media.get("averageScore"), ", ".join(studios) or None, json.dumps(streaming, ensure_ascii=False),
         DETAILS_VERSION, None, int(time.time()),   # mal_id : plus utilisé (AniList seulement)
         json.dumps(relations) if "relations" in media else None),
    )
    return media["id"]


def cached_search(db: Database, client: AniListClient, text: str) -> list[int]:
    row = db.one("SELECT result_ids, fetched_at FROM anilist_searches WHERE query = ?", (text,))
    if row is not None and time.time() - row["fetched_at"] < SEARCH_CACHE_TTL:
        return json.loads(row["result_ids"])
    ids = [save_media(db, media) for media in client.search(text)]
    db.execute("INSERT INTO anilist_searches (query, result_ids, fetched_at) VALUES (?, ?, ?) "
               "ON CONFLICT(query) DO UPDATE SET result_ids = excluded.result_ids, fetched_at = excluded.fetched_at",
               (text, json.dumps(ids), int(time.time())))
    return ids


def best_title(media) -> str | None:
    return media["title_english"] or media["title_romaji"] or media["title_native"]


def _history(db: Database, season_id: int, action: str, anilist_id=None, score=None, user_id=None,
             prev=None) -> None:
    """`prev` = ligne de la saison AVANT la décision (pour pouvoir l'annuler, D35)."""
    db.execute("INSERT INTO anilist_history (season_id, action, anilist_id, score, user_id, ts, prev_anilist_id, "
               "prev_status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (season_id, action, anilist_id, score, user_id, int(time.time()),
                prev["anilist_id"] if prev else None, prev["anilist_status"] if prev else None))


def refresh_series_display(db: Database, series_id: int) -> None:
    """La série affiche titre / affiche / description de sa plus basse saison associée."""
    from apps.server.core.catalog import normalize_title
    media = db.one(
        "SELECT m.* FROM seasons s JOIN anilist_media m ON m.id = s.anilist_id "
        "WHERE s.series_id = ? AND s.anilist_status IN ('matched', 'manual') AND s.hidden = 0 "
        "ORDER BY s.kind != 'tv', s.number LIMIT 1",                 # la série TV avant ses OAV / films
        (series_id,))
    if media is None:
        # Plus aucune saison associée (annulation, recherche relancée, refus, masquage) :
        # la série redevient « non indexée » et reprend son nom provisoire du site.
        db.execute(
            "UPDATE series SET anilist_id = NULL, cover_url = NULL, description = NULL, year = NULL, "
            "title = CASE WHEN title_locked THEN title ELSE COALESCE((SELECT se.title FROM source_entries se "
            "WHERE se.series_id = series.id ORDER BY se.id LIMIT 1), title) END, updated_at = ? WHERE id = ?",
            (int(time.time()), series_id))
        row = db.one("SELECT title FROM series WHERE id = ?", (series_id,))
        if row is not None:
            db.execute("UPDATE series SET title_norm = ? WHERE id = ?", (normalize_title(row["title"]), series_id))
        return
    searchable = " ".join(media_titles(media))
    # Titre verrouillé par l'admin (D35) : on garde son titre, on met à jour le reste.
    db.execute(
        "UPDATE series SET title = CASE WHEN title_locked THEN title ELSE ? END, "
        "title_norm = CASE WHEN title_locked THEN title_norm ELSE ? END, cover_url = ?, description = ?, year = ?, "
        "anilist_id = ?, updated_at = ? WHERE id = ?",
        (best_title(media), normalize_title(searchable), media["cover_url"], media["description"], media["year"],
         media["id"], int(time.time()), series_id),
    )


def _thresholds(db: Database) -> tuple[int, int]:
    from apps.server.core.db import get_setting
    try:
        return (int(get_setting(db, "anilist_auto_threshold", str(DEFAULT_AUTO_THRESHOLD))),
                int(get_setting(db, "anilist_review_threshold", str(DEFAULT_REVIEW_THRESHOLD))))
    except ValueError:
        return DEFAULT_AUTO_THRESHOLD, DEFAULT_REVIEW_THRESHOLD


def next_seasons_to_match(db: Database, limit: int = 20, now: int | None = None):
    now = int(time.time()) if now is None else now
    return db.all(
        "SELECT s.id, s.series_id, s.number, s.kind, "
        "(SELECT COUNT(*) FROM episodes e WHERE e.season_id = s.id) AS episode_count, "
        "(SELECT se.source_key FROM source_entries se WHERE se.series_id = s.series_id ORDER BY se.id LIMIT 1) AS source_key, "
        "(SELECT se.title FROM source_entries se WHERE se.series_id = s.series_id ORDER BY se.id LIMIT 1) AS source_title "
        "FROM seasons s WHERE (s.anilist_status = 'pending' "
        "OR (s.anilist_status = 'not_found' AND IFNULL(s.anilist_checked_at, 0) < ?)) "
        "ORDER BY s.anilist_status = 'not_found', s.id LIMIT ?",
        (now - NOT_FOUND_RETRY, limit),
    )


def match_season(db: Database, client: AniListClient, season) -> str:
    """Cherche la saison, note les candidats et décide. Retourne le nouvel état."""
    if not season["source_key"]:
        return "pending"
    # FrAnime : la clé est un numéro, on cherche avec le titre de l'API.
    key = season["source_key"]
    if key.isdigit() and "source_title" in season.keys() and season["source_title"]:
        key = season["source_title"]
    name = base_name(key)
    kind = season["kind"] if "kind" in season.keys() else "tv"
    # Fiche à part (FrAnime « Shakugan no Shana S ») : son titre suffit. Dans une série : « nom OVA ».
    alone = key != season["source_key"]
    if kind == "tv":
        queries = [query_for(key, season["number"])]
        if season["number"] > 1:
            queries.append(name)           # la suite est parfois sous le titre de base
    else:
        word = {"ova": "OVA", "film": "movie", "special": "special"}[kind]
        queries = [name] if alone else [f"{name} {word}", name]
    ids: list[int] = []
    for text in queries:
        for anilist_id in cached_search(db, client, text):
            if anilist_id not in ids:
                ids.append(anilist_id)
    if not ids:
        # Recherches de secours : titre de la carte du site (apostrophes, ponctuation),
        # puis les premiers mots seulement (AniList trouve mal les très longs titres).
        fallbacks = []
        title = (season["source_title"] if "source_title" in season.keys() else None) or ""
        if title and normalize(title) != name:
            fallbacks.append(title if season["number"] <= 1 else f"{title} {season['number']}")
        words = name.split()
        if len(words) > 4:
            fallbacks.append(" ".join(words[:4]))
        for text in fallbacks:
            for anilist_id in cached_search(db, client, text):
                if anilist_id not in ids:
                    ids.append(anilist_id)
            if ids:
                queries.append(text)
                break

    candidates = []
    for rank, anilist_id in enumerate(ids):
        media = db.one("SELECT * FROM anilist_media WHERE id = ?", (anilist_id,))
        if media is not None:
            candidates.append((anilist_id, score_candidate(name, season["number"], season["episode_count"], media, rank,
                                                            kind)))
    candidates.sort(key=lambda c: c[1], reverse=True)
    auto, review = _thresholds(db)
    now = int(time.time())

    with db.transaction():
        current = db.one("SELECT anilist_status, anilist_id FROM seasons WHERE id = ?", (season["id"],))
        if current is None or current["anilist_status"] in ("manual", "matched", "review"):
            return current["anilist_status"] if current else "gone"  # jamais écraser une association existante
        common = dict(query=queries[0], candidates=json.dumps(candidates[:6]), now=now, id=season["id"])
        if not candidates or candidates[0][1] < review:
            db.execute("UPDATE seasons SET anilist_status = 'not_found', anilist_score = :score, anilist_query = :query, "
                       "anilist_candidates = :candidates, anilist_checked_at = :now WHERE id = :id",
                       {**common, "score": candidates[0][1] if candidates else None})
            _history(db, season["id"], "not_found", score=candidates[0][1] if candidates else None, prev=current)
            return "not_found"

        best_id, best_score = candidates[0]
        margin_ok = len(candidates) < 2 or best_score - candidates[1][1] >= MIN_MARGIN
        conflict = db.one(
            "SELECT 1 FROM seasons WHERE series_id = ? AND id != ? AND anilist_id = ? "
            "AND anilist_status IN ('matched', 'manual')", (season["series_id"], season["id"], best_id)) is not None
        # Anime-Sama est souvent incohérent (saisons fantômes, parties découpées) : si le nombre
        # d'épisodes ne colle pas du tout avec AniList, un humain vérifie, même avec une bonne note.
        best_media = db.one("SELECT episodes FROM anilist_media WHERE id = ?", (best_id,))
        ours, theirs = season["episode_count"], best_media["episodes"] if best_media else None
        episodes_ok = not ours or not theirs or abs(ours - theirs) <= max(2, theirs * 0.25)
        status = "matched" if best_score >= auto and margin_ok and not conflict and episodes_ok else "review"
        db.execute("UPDATE seasons SET anilist_id = :best, anilist_status = :status, anilist_score = :score, "
                   "anilist_query = :query, anilist_candidates = :candidates, anilist_checked_at = :now WHERE id = :id",
                   {**common, "best": best_id, "status": status, "score": best_score})
        _history(db, season["id"], "auto_match" if status == "matched" else "to_review", best_id, best_score,
                 prev=current)
        if status == "matched":
            refresh_series_display(db, season["series_id"])
    if status == "matched":
        from apps.server.core.merge import check_after_match
        check_after_match(db, season["id"])   # même œuvre AniList dans une autre série -> fusion (D34)
    return status


# --- Décisions de l'admin -------------------------------------------------------------

def approve(db: Database, season_id: int, anilist_id: int, user_id: int) -> None:
    """Choix humain : devient `manual`, jamais écrasé ensuite."""
    with db.transaction():
        season = db.one("SELECT series_id, anilist_id, anilist_status FROM seasons WHERE id = ?", (season_id,))
        if season is None or db.one("SELECT 1 FROM anilist_media WHERE id = ?", (anilist_id,)) is None:
            raise AniListError("anilist.unknown")
        db.execute("UPDATE seasons SET anilist_id = ?, anilist_status = 'manual', anilist_checked_at = ? WHERE id = ?",
                   (anilist_id, int(time.time()), season_id))
        _history(db, season_id, "manual", anilist_id, user_id=user_id, prev=season)
        refresh_series_display(db, season["series_id"])
    from apps.server.core.merge import check_after_match
    check_after_match(db, season_id)


def set_manual_id(db: Database, client: AniListClient, season_id: int, anilist_id: int, user_id: int) -> None:
    if db.one("SELECT 1 FROM anilist_media WHERE id = ?", (anilist_id,)) is None:
        media = client.media(anilist_id)
        if not media:
            raise AniListError("anilist.unknown")
        save_media(db, media)
    approve(db, season_id, anilist_id, user_id)


def reject(db: Database, season_id: int, user_id: int) -> None:
    """Aucun candidat ne convient : non trouvé (nouvelle recherche dans quelques jours)."""
    with db.transaction():
        prev = db.one("SELECT anilist_id, anilist_status FROM seasons WHERE id = ?", (season_id,))
        db.execute("UPDATE seasons SET anilist_id = NULL, anilist_status = 'not_found', anilist_checked_at = ? "
                   "WHERE id = ?", (int(time.time()), season_id))
        _history(db, season_id, "reject", user_id=user_id, prev=prev)


def review_queue(db: Database, limit: int = 50):
    seasons = db.all(
        "SELECT s.*, se.title AS source_title, se.source_key FROM seasons s "
        "JOIN source_entries se ON se.series_id = s.series_id "
        "WHERE s.anilist_status IN ('review', 'not_found') AND s.anilist_checked_at IS NOT NULL "
        "GROUP BY s.id ORDER BY s.anilist_status = 'not_found', s.anilist_score DESC LIMIT ?", (limit,))
    items = []
    for season in seasons:
        # Liens vers les pages de la saison sur les sites (pour vérifier d'où vient l'anime).
        links = db.all(
            "SELECT so.name AS source, so.base_url || ss.path AS url, ss.lang, ss.episode_count "
            "FROM source_seasons ss JOIN source_entries se ON se.id = ss.source_entry_id "
            "JOIN sources so ON so.id = se.source_id WHERE ss.season_id = ? ORDER BY so.name, ss.lang",
            (season["id"],))
        candidates = []
        for anilist_id, score in json.loads(season["anilist_candidates"] or "[]"):
            media = db.one("SELECT * FROM anilist_media WHERE id = ?", (anilist_id,))
            if media is not None:
                candidates.append({"media": media, "score": score, "title": best_title(media)})
        items.append({"season": season, "candidates": candidates, "links": links})
    return items


def refresh_outdated_media(db: Database, client: AniListClient, limit: int = 50) -> int:
    """Re-télécharge par lots (une requête pour 50) les fiches associées à une saison
    qui datent d'une version plus ancienne des champs."""
    ids = [r["id"] for r in db.all(
        "SELECT id FROM anilist_media WHERE details_version < ? "
        "ORDER BY EXISTS (SELECT 1 FROM seasons s WHERE s.anilist_id = anilist_media.id) DESC, id LIMIT ?",
        (DETAILS_VERSION, limit))]
    if not ids:
        return 0
    for media in client.media_batch(ids):
        save_media(db, media)
    # Une fiche supprimée d'AniList ne doit pas être redemandée en boucle.
    db.execute(f"UPDATE anilist_media SET details_version = ? WHERE id IN ({','.join('?' * len(ids))})",
               (DETAILS_VERSION, *ids))
    return len(ids)


def stats(db: Database) -> dict:
    rows = db.all("SELECT anilist_status, COUNT(*) AS n FROM seasons GROUP BY anilist_status")
    return {r["anilist_status"]: r["n"] for r in rows}


class AniListMatcher:
    """Thread unique : traite les saisons en attente, une requête AniList à la fois."""

    def __init__(self, db: Database, client: AniListClient | None = None, idle: float = 30):
        self.db = db
        self.client = client or AniListClient()
        self.idle = idle
        self.stop = threading.Event()

    def run_once(self) -> int:
        done = 0
        try:
            from apps.server.core.merge import sweep
            sweep(self.db)            # même ID AniList dans deux séries -> fusion (D52)
        except Exception:
            log.exception("Fusion automatique")
        try:
            done += refresh_outdated_media(self.db, self.client)
        except RateLimited as exc:
            self.stop.wait(exc.retry_after)
            return done
        except AniListError as exc:
            log.warning("AniList (rafraîchissement) : %s", exc)
        for season in next_seasons_to_match(self.db):
            if self.stop.is_set():
                break
            try:
                match_season(self.db, self.client, season)
                done += 1
            except RateLimited as exc:
                log.warning("AniList : %s", exc)
                self.stop.wait(exc.retry_after)
                break
            except AniListError as exc:
                log.warning("AniList : %s (saison %s)", exc, season["id"])
                self.stop.wait(60)
                break
        return done

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                done = self.run_once()
            except Exception:
                log.exception("Erreur inattendue dans l'indexation AniList")
                done = 0
            if done == 0:
                self.stop.wait(self.idle)

    def start(self) -> None:
        threading.Thread(target=self.run, name="anilist-matcher", daemon=True).start()
