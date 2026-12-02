"""Animes déjà présents dans les bibliothèques (D55).

1. **Scan** : chaque sous-dossier d'une bibliothèque de la config est un élément (une série ou un
   film). Les vidéos qu'il contient donnent (catégorie, saison, épisode). Un dossier rempli seulement
   par ce client (fichiers dans `downloads`) est ignoré : le client sait déjà ce que c'est.
2. **AniList** : le client cherche lui-même le nom du dossier sur AniList (le serveur ne voit pas les
   noms). Correspondance sûre -> acceptée ; sinon à valider par le propriétaire dans la page
   « Bibliothèque » ; rien de proche -> nouvel essai dans 3 jours.
3. **Catalogue** : le client envoie seulement les ID AniList au serveur, qui répond par la série du
   catalogue et ses épisodes. Les épisodes trouvés vont dans `library_files` : ils ont leur ✓ sur le
   site et ne sont jamais retéléchargés.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Callable

import requests

from apps.client.core.db import load_config
from apps.shared import anilist as al
from apps.shared.anilist import normalize
from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("client.library")

VIDEO_EXT = {".mp4", ".mkv", ".avi", ".m4v", ".webm", ".mov", ".ts", ".wmv"}
MAX_FILES = 3000               # par dossier
MAX_DEPTH = 4
SCAN_EVERY = 6 * 3600
LINK_EVERY = 24 * 3600         # le catalogue grandit : un dossier sans série est recherché chaque jour
NOT_FOUND_RETRY = 3 * 24 * 3600
AUTO_THRESHOLD = 85
REVIEW_THRESHOLD = 55
MIN_MARGIN = 5
MAX_CANDIDATES = 4
LOOKUP_BATCH = 100

# --- Noms de dossiers et de fichiers ------------------------------------------------------------

_BRACKETS = re.compile(r"\[[^\]]*\]|\{[^}]*\}")
_YEAR = re.compile(r"\((19\d{2}|20\d{2})\)|\b(19\d{2}|20\d{2})\b")
_NOISE = re.compile(r"\b(vostfr|vf|vost|multi|french|1080p|720p|480p|2160p|4k|x264|x265|hevc|h264|bluray|"
                    r"web[- ]?dl|webrip|bdrip|complete|integrale|intégrale)\b", re.I)
_FOLDER_SEASON = re.compile(r"\b(?:season|saison|s)\s*0*(\d{1,2})\b\s*$", re.I)

_SXE = re.compile(r"\bs(\d{1,2})[ ._-]*e(\d{1,4})\b", re.I)                  # S01E05
_V2_DEFAULT = re.compile(r"_s(\d{1,2})_(\d{1,4})$", re.I)                    # Fool Night_s1_05 (format v2)
_NXN = re.compile(r"\b(\d{1,2})x(\d{1,4})\b", re.I)                          # 1x05
_PART = re.compile(r"\b(oav|ova|film|movie|special|spécial|specials|sp)s?\s*0*(\d{1,2})?\b", re.I)
_SEASON_DIR = re.compile(r"^(?:season|saison|s)\s*0*(\d{1,2})$", re.I)
_EPISODE = re.compile(r"(?:\be(?:p|pisode)?\s*\.?\s*|[ ._-]-[ ._-]?|\s)0*(\d{1,4})(?:v\d)?(?:\s*(?:vostfr|vf))?$",
                      re.I)
_TRAILING_NOISE = re.compile(r"(?:\s+(?:vostfr|vf|vost|multi|mp4|mkv|s\d{1,2}|\d{3,4}p))+$", re.I)
_KINDS = {"oav": "ova", "ova": "ova", "film": "film", "movie": "film", "special": "special", "spécial": "special",
          "specials": "special", "sp": "special"}


def clean_name(folder: str) -> tuple[str, int | None, int | None]:
    """« [Erai] Fool Night (2024) Saison 2 VOSTFR » -> (« Fool Night », 2024, 2)."""
    text = _BRACKETS.sub(" ", folder)
    year = None
    match = _YEAR.search(text)
    if match:
        year = int(match.group(1) or match.group(2))
        text = text[:match.start()] + " " + text[match.end():]
    text = re.sub(r"[._]+|(?<=\w)-(?=\w)", " ", text)       # « a-certain-scientific-railgun »
    text = _NOISE.sub(" ", text)
    text = re.sub(r"\(\s*\)", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -")
    season = None
    match = _FOLDER_SEASON.search(text)
    if match and match.start() > 0:
        season = int(match.group(1))
        text = text[:match.start()].strip(" -")
    return text or folder, year, season


_NFO_TAG = re.compile(r"<(title|originaltitle|year)>([^<]{1,300})</\1>")


def read_nfo(folder: Path) -> dict:
    """`tvshow.nfo` / `movie.nfo` (Jellyfin, Kodi, Plex) : titre, titre original, année."""
    import html
    for name in ("tvshow.nfo", "movie.nfo"):
        try:
            text = (folder / name).read_text(encoding="utf-8-sig", errors="replace")[:200_000]
        except OSError:
            continue
        found = {}
        for tag, value in _NFO_TAG.findall(text):
            found.setdefault(tag, html.unescape(value).strip())
        year = found.get("year", "")
        return {"title": found.get("title") or None, "original": found.get("originaltitle") or None,
                "year": int(year) if year.isdigit() and 1900 < int(year) < 2100 else None}
    return {}


def parse_episode(rel: Path) -> tuple[str, int, int] | None:
    """Chemin relatif au dossier de la série -> (catégorie, saison, épisode), ou None."""
    stem = re.sub(r"[._]+", " ", rel.stem).strip()
    stem = _BRACKETS.sub(" ", stem).strip()
    raw_stem = rel.stem
    kind, season = "tv", None
    for part in rel.parts[:-1]:                         # dossiers : « Season 2 », « OAV 1 »
        name = part.strip()
        match = _SEASON_DIR.match(name)
        if match:
            season = int(match.group(1))
            if season == 0:
                kind, season = "special", 1
            continue
        match = _PART.fullmatch(name.lower()) if len(name) < 16 else None
        if match:
            kind, season = _KINDS[match.group(1).lower()], int(match.group(2) or 1)
    match = _SXE.search(stem)
    if match:
        s, e = int(match.group(1)), int(match.group(2))
        if s == 0:
            return "special", 1, e
        return kind, s if kind == "tv" else season or 1, e
    match = _V2_DEFAULT.search(raw_stem)
    if match:
        return kind, int(match.group(1)) if kind == "tv" else season or 1, int(match.group(2))
    match = _NXN.search(stem)
    if match:
        return kind, int(match.group(1)), int(match.group(2))
    if kind == "tv":                                    # « Shana - OAV 1 - 02 » dans le dossier de la série
        part = _PART.search(stem)
        if part and part.group(2):
            kind, season = _KINDS[part.group(1).lower()], int(part.group(2))
            stem = stem[part.end():]
    stem = _TRAILING_NOISE.sub("", stem)               # « … 01 VOSTFR mp4 », « … 01 s2 »
    match = _EPISODE.search(stem)
    if match:
        number = int(match.group(1))
        if 1900 <= number <= 2100 or number in (480, 720, 1080, 2160):
            return None
        return kind, season or 1, number
    return None


def _videos(folder: Path) -> list[Path]:
    found = []
    base_depth = len(folder.parts)
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".")] if len(Path(root).parts) - base_depth < MAX_DEPTH else []
        for name in files:
            if Path(name).suffix.lower() in VIDEO_EXT and not name.startswith("."):
                found.append(Path(root) / name)
                if len(found) >= MAX_FILES:
                    return found
    return found


def read_folder(folder: Path) -> tuple[list[list], int]:
    """(fichiers reconnus [catégorie, saison, épisode, chemin], nombre de vidéos)."""
    videos = _videos(folder)
    files = []
    for path in videos:
        rel = path.relative_to(folder)
        parsed = parse_episode(rel)
        if parsed is None and len(videos) == 1:
            parsed = ("film", 1, 1)                     # une seule vidéo sans numéro : un film
        if parsed:
            files.append([*parsed, rel.as_posix()])
    return files, len(videos)


# --- Scan --------------------------------------------------------------------------------------

def scan(db: Database, plex_dir: Path) -> dict:
    """Met à jour `library_items` d'après le disque. Retourne des chiffres pour les logs."""
    _, config = load_config(db)
    now = int(time.time())
    own = {r["final_path"] for r in db.all("SELECT final_path FROM downloads")}
    seen: set[tuple[str, str]] = set()
    stats = {"new": 0, "updated": 0, "removed": 0}
    for library in config.get("libraries") or []:
        root = plex_dir / library["folder"]
        try:
            folders = sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
        except OSError:
            continue
        for folder in folders:
            files, count = read_folder(folder)
            if not count:
                continue
            if all(str(folder / f[3]) in own for f in files) and len(files) == count:
                continue                                # téléchargé par ce client : déjà connu
            seen.add((library["folder"], folder.name))
            name, year, season_hint = clean_name(folder.name)
            nfo = read_nfo(folder)
            alt_name = None
            if nfo.get("title"):
                alt_name = name if normalize(name) != normalize(nfo["title"]) else None
                name, year = nfo["title"], nfo.get("year") or year
            alt_name = nfo.get("original") or alt_name
            if season_hint and season_hint > 1 and files and all(f[0] == "tv" and f[1] == 1 for f in files):
                files = [[f[0], season_hint, f[2], f[3]] for f in files]    # « X Saison 2/X - 05.mp4 »
            row = db.one("SELECT id, files_json FROM library_items WHERE library_folder = ? AND folder = ?",
                         (library["folder"], folder.name))
            files_json = json.dumps(sorted(files))
            if row is None:
                db.execute("INSERT INTO library_items (library_folder, folder, name, alt_name, year, files_json, "
                           "scanned_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (library["folder"], folder.name, name, alt_name, year, files_json, now))
                stats["new"] += 1
            elif row["files_json"] != files_json:
                db.execute("UPDATE library_items SET files_json = ?, scanned_at = ?, linked_at = NULL WHERE id = ?",
                           (files_json, now, row["id"]))
                stats["updated"] += 1
            else:
                db.execute("UPDATE library_items SET scanned_at = ? WHERE id = ?", (now, row["id"]))
    for row in db.all("SELECT id, library_folder, folder FROM library_items"):
        if (row["library_folder"], row["folder"]) not in seen:
            db.execute("DELETE FROM library_items WHERE id = ?", (row["id"],))   # dossier supprimé / déplacé
            stats["removed"] += 1
    db.execute("INSERT INTO settings (key, value) VALUES ('library_scanned_at', ?) "
               "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (str(now),))
    return stats


# --- AniList -------------------------------------------------------------------------------------

def _guess_kind(files: list) -> str:
    kinds = {f[0] for f in files}
    return "film" if kinds == {"film"} else "tv"


def _episode_count(files: list) -> int:
    numbers = [f[2] for f in files if f[0] == "tv" and f[1] == min((g[1] for g in files if g[0] == "tv"), default=1)]
    return max(numbers, default=0)


def rate(item, results: list[dict]) -> list[dict]:
    """Candidats AniList notés sur 100, du meilleur au moins bon."""
    files = json.loads(item["files_json"])
    kind = _guess_kind(files)
    name = al.strip_sequel(item["name"])
    rated = []
    for rank, media in enumerate(results):
        m = al.flat(media)
        score = al.score_candidate(name, 1, _episode_count(files), m, rank, kind)
        if item["year"] and m["year"]:
            score += 5 if abs(m["year"] - item["year"]) <= 1 else -10
        rated.append({"id": m["id"], "title": m["title_romaji"] or m["title_english"] or f"#{m['id']}",
                      "english": m["title_english"], "year": m["year"], "format": m["format"],
                      "episodes": m["episodes"], "cover": m["cover"], "score": max(0, min(100, score))})
    rated.sort(key=lambda c: -c["score"])
    return rated


def decide(rated: list[dict]) -> str:
    if not rated or rated[0]["score"] < REVIEW_THRESHOLD:
        return "not_found"
    margin = rated[0]["score"] - (rated[1]["score"] if len(rated) > 1 else 0)
    return "matched" if rated[0]["score"] >= AUTO_THRESHOLD and margin >= MIN_MARGIN else "review"


def match_item(db: Database, client: al.AniListClient, item) -> str:
    rated = rate(item, client.search(item["name"]))
    status = decide(rated)
    if status != "matched" and item["alt_name"]:
        # 2e essai : nom du dossier, ou titre original (japonais) du .nfo. On garde la meilleure liste.
        other = rate(item, client.search(item["alt_name"]))
        if decide(other) == "matched" or (other and (not rated or other[0]["score"] > rated[0]["score"])):
            rated, status = other, decide(other)
    best = rated[0] if rated and status == "matched" else None
    now = int(time.time())
    db.execute("UPDATE library_items SET status = ?, anilist_id = ?, score = ?, title = ?, cover = ?, "
               "candidates_json = ?, next_try = ?, franchise_id = NULL, linked_at = NULL WHERE id = ?",
               (status, best["id"] if best else None, rated[0]["score"] if rated else None,
                best["title"] if best else None, best["cover"] if best else None,
                json.dumps(rated[:MAX_CANDIDATES]), now + NOT_FOUND_RETRY if status == "not_found" else None,
                item["id"]))
    db.execute("DELETE FROM library_files WHERE item_id = ?", (item["id"],))
    log.info("Bibliothèque : « %s » -> %s%s", item["folder"], status,
             f" ({best['title']}, {best['score']})" if best else "")
    return status


def items_to_match(db: Database, now: int | None = None):
    now = now or int(time.time())
    return db.all("SELECT * FROM library_items WHERE status = 'new' OR (status = 'not_found' AND next_try <= ?) "
                  "ORDER BY id LIMIT 20", (now,))


def fill_manual(db: Database, client: al.AniListClient) -> None:
    """ID AniList tapé à la main : le titre et l'image viennent d'AniList."""
    for item in db.all("SELECT * FROM library_items WHERE status = 'manual' AND title IS NULL "
                       "AND anilist_id IS NOT NULL LIMIT 20"):
        media = client.media(item["anilist_id"])
        if media is None:
            db.execute("UPDATE library_items SET title = ? WHERE id = ?", (f"#{item['anilist_id']} ?", item["id"]))
            continue
        m = al.flat(media)
        db.execute("UPDATE library_items SET title = ?, cover = ? WHERE id = ?",
                   (m["title_romaji"] or m["title_english"], m["cover"], item["id"]))


# --- Catalogue du serveur ------------------------------------------------------------------------

def map_files(files: list, found: dict) -> list[tuple[int, str]]:
    """Fichiers locaux -> épisodes du catalogue. `found` = réponse du serveur pour cet ID AniList :
    {matched: {kind, number}, seasons: [{kind, number, episodes: [[n, id], ...]}]}.
    Un dossier d'une seule saison va sur la saison reconnue (une suite rangée à part, un OAV) ;
    plusieurs saisons : saison N locale = saison N du catalogue."""
    seasons = {(s["kind"], s["number"]): dict(map(tuple, s["episodes"])) for s in found.get("seasons", [])}
    matched = found.get("matched") or {"kind": "tv", "number": 1}
    local = {(f[0], f[1]) for f in files}
    single = len(local) == 1
    out = []
    for kind, season, episode, path in files:
        key = (matched["kind"], matched["number"]) if single else (kind, season)
        episode_id = seasons.get(key, {}).get(episode)
        if episode_id is not None:
            out.append((episode_id, path))
    return out


def apply_lookup(db: Database, answers: dict) -> int:
    """Réponse du serveur {anilist_id: {...} | None} -> franchise + épisodes présents. Retourne le
    nombre d'éléments liés à une franchise."""
    now, linked = int(time.time()), 0
    for item in db.all("SELECT * FROM library_items WHERE status IN ('matched', 'manual') AND anilist_id IS NOT NULL"):
        key = str(item["anilist_id"])
        if key not in answers:
            continue
        found = answers[key]
        with db.transaction():
            db.execute("DELETE FROM library_files WHERE item_id = ?", (item["id"],))
            if not found:
                db.execute("UPDATE library_items SET franchise_id = NULL, linked_at = ? WHERE id = ?", (now, item["id"]))
                continue
            for episode_id, path in map_files(json.loads(item["files_json"]), found):
                db.execute("INSERT OR IGNORE INTO library_files (episode_id, item_id, path) VALUES (?, ?, ?)",
                           (episode_id, item["id"], path))
            db.execute("UPDATE library_items SET franchise_id = ?, linked_at = ? WHERE id = ?",
                       (found["franchise_id"], now, item["id"]))
        linked += 1
    return linked


def ids_to_link(db: Database, now: int | None = None) -> list[int]:
    now = now or int(time.time())
    rows = db.all("SELECT DISTINCT anilist_id FROM library_items WHERE status IN ('matched', 'manual') "
                  "AND anilist_id IS NOT NULL AND (linked_at IS NULL OR (franchise_id IS NULL AND linked_at <= ?)) "
                  "LIMIT ?", (now - LINK_EVERY, LOOKUP_BATCH))
    return [r["anilist_id"] for r in rows]


def http_lookup(connection: dict) -> Callable[[list[int]], dict]:
    def lookup(ids: list[int]) -> dict:
        response = requests.post(f"{connection['server_url']}/api/v1/client/library/lookup",
                                 json={"anilist_ids": ids}, timeout=(5, 30),
                                 headers={"Authorization": f"Bearer {connection['token']}"})
        response.raise_for_status()
        return response.json().get("found") or {}
    return lookup


# --- Actions du propriétaire -------------------------------------------------------------------

def choose(db: Database, item_id, anilist_id) -> None:
    item = db.one("SELECT * FROM library_items WHERE id = ?", (item_id,)) if isinstance(item_id, int) else None
    if item is None or not isinstance(anilist_id, int) or anilist_id <= 0:
        raise ValueError("action.bad_data")
    known = next((c for c in json.loads(item["candidates_json"]) if c["id"] == anilist_id), None)
    db.execute("UPDATE library_items SET status = 'manual', anilist_id = ?, title = ?, cover = ?, franchise_id = NULL, "
               "linked_at = NULL, mapping_json = NULL WHERE id = ?",
               (anilist_id, known["title"] if known else None, known["cover"] if known else None, item_id))
    db.execute("DELETE FROM library_files WHERE item_id = ?", (item_id,))


def set_status(db: Database, item_id, status: str) -> None:
    """« ignored » (pas un anime / ne pas toucher) ou « new » (chercher de nouveau)."""
    if not isinstance(item_id, int) or db.one("SELECT 1 FROM library_items WHERE id = ?", (item_id,)) is None:
        raise ValueError("action.bad_data")
    db.execute("UPDATE library_items SET status = ?, anilist_id = NULL, title = NULL, cover = NULL, franchise_id = NULL, "
               "linked_at = NULL, next_try = NULL, mapping_json = NULL WHERE id = ?", (status, item_id))
    db.execute("DELETE FROM library_files WHERE item_id = ?", (item_id,))


# --- Répartition manuelle (page Approbation) -----------------------------------------------------

KINDS = ("tv", "ova", "special", "film")
MAX_RANGES = 200


def map_item(db: Database, data: dict) -> None:
    """« Ces épisodes du dossier vont sur ces œuvres du catalogue » : tranches
    [{kind, season, from, to, media_id, start}] — les épisodes `from`…`to` de la saison locale
    deviennent les épisodes `start`… de l'œuvre `media_id` (une version Kai a son propre ID)."""
    item_id, ranges = data.get("item_id"), data.get("ranges")
    item = db.one("SELECT id FROM library_items WHERE id = ?", (item_id,)) if isinstance(item_id, int) else None
    if item is None or not isinstance(ranges, list) or not 0 < len(ranges) <= MAX_RANGES:
        raise ValueError("action.bad_data")
    clean = []
    for r in ranges:
        if not isinstance(r, dict) or r.get("kind") not in KINDS:
            raise ValueError("action.bad_data")
        nums = [r.get(k) for k in ("season", "from", "to", "media_id", "start")]
        if not all(isinstance(n, int) and not isinstance(n, bool) for n in nums):
            raise ValueError("action.bad_data")
        season, first, last, media_id, start = nums
        if not (0 <= season < 1000 and 0 <= first <= last < 100000 and media_id != 0 and 0 <= start < 100000):
            raise ValueError("action.bad_data")
        clean.append({"kind": r["kind"], "season": season, "from": first, "to": last, "media_id": media_id,
                      "start": start})
    franchise = data.get("franchise_id") if isinstance(data.get("franchise_id"), int) else None
    title = str(data.get("title") or "")[:200] or None
    cover = str(data.get("cover") or "")[:500] or None
    db.execute("UPDATE library_items SET status = 'manual', anilist_id = NULL, title = ?, cover = ?, franchise_id = ?, "
               "mapping_json = ?, linked_at = NULL WHERE id = ?", (title, cover, franchise, json.dumps(clean), item_id))
    db.execute("DELETE FROM library_files WHERE item_id = ?", (item_id,))


def map_ranges(files: list, ranges: list, found: dict) -> list[tuple[int, str]]:
    """Fichiers locaux -> épisodes du catalogue d'après les tranches. `found` = {media_id: {episodes}}."""
    out = []
    for kind, season, episode, path in files:
        for r in ranges:
            if r["kind"] == kind and r["season"] == season and r["from"] <= episode <= r["to"]:
                episodes = dict(map(tuple, (found.get(str(r["media_id"])) or {}).get("episodes", [])))
                episode_id = episodes.get(episode - r["from"] + r["start"])
                if episode_id is not None:
                    out.append((episode_id, path))
                break
    return out


def mapped_to_link(db: Database):
    return db.all("SELECT * FROM library_items WHERE mapping_json IS NOT NULL AND linked_at IS NULL LIMIT ?",
                  (LOOKUP_BATCH,))


def link_mapped(db: Database, episodes_lookup: Callable[[list[int]], dict]) -> int:
    """Relie au catalogue les dossiers répartis à la main. Retourne le nombre de dossiers liés."""
    items = mapped_to_link(db)
    if not items:
        return 0
    media_ids = sorted({r["media_id"] for i in items for r in json.loads(i["mapping_json"])})
    found = episodes_lookup(media_ids)
    now = int(time.time())
    for item in items:
        ranges = json.loads(item["mapping_json"])
        franchise = next((found[str(r["media_id"])]["franchise_id"] for r in ranges if str(r["media_id"]) in found),
                         item["franchise_id"])
        with db.transaction():
            db.execute("DELETE FROM library_files WHERE item_id = ?", (item["id"],))
            for episode_id, path in map_ranges(json.loads(item["files_json"]), ranges, found):
                db.execute("INSERT OR IGNORE INTO library_files (episode_id, item_id, path) VALUES (?, ?, ?)",
                           (episode_id, item["id"], path))
            db.execute("UPDATE library_items SET franchise_id = ?, linked_at = ? WHERE id = ?",
                       (franchise, now, item["id"]))
    return len(items)


def http_episodes(connection: dict) -> Callable[[list[int]], dict]:
    def lookup(ids: list[int]) -> dict:
        response = requests.post(f"{connection['server_url']}/api/v1/client/library/episodes",
                                 json={"media_ids": ids}, timeout=(5, 30),
                                 headers={"Authorization": f"Bearer {connection['token']}"})
        response.raise_for_status()
        return response.json().get("found") or {}
    return lookup


def groups_of(files: list) -> list[list]:
    """Fichiers -> [[catégorie, saison, premier épisode, dernier, nombre], ...] (page Approbation)."""
    groups: dict[tuple, list] = {}
    for kind, season, episode, _ in files:
        g = groups.setdefault((kind, season), [kind, season, episode, episode, 0])
        g[2], g[3], g[4] = min(g[2], episode), max(g[3], episode), g[4] + 1
    order = {k: i for i, k in enumerate(KINDS)}
    return sorted(groups.values(), key=lambda g: (order.get(g[0], 9), g[1]))


# --- Vue « Bibliothèque » du site et suppression ------------------------------------------------

MAX_VIEW_FILES = 30000


def view(db: Database, plex_dir: Path | None) -> list[dict]:
    """Tous les animes des bibliothèques : dossiers trouvés au scan + dossiers remplis par ce client
    (ses téléchargements, que le scan laisse de côté). Fichiers [catégorie, saison, épisode, chemin]."""
    entries, seen, total = [], set(), 0
    for r in db.all("SELECT * FROM library_items WHERE status != 'ignored' ORDER BY folder"):
        files = json.loads(r["files_json"])
        seen.add((r["library_folder"], r["folder"]))
        entries.append({"library": r["library_folder"], "folder": r["folder"], "item_id": r["id"],
                        "franchise_id": r["franchise_id"], "anilist_id": r["anilist_id"],
                        "title": r["title"] or r["name"], "cover": r["cover"], "files": files})
    if plex_dir is not None:
        groups: dict[tuple[str, str], dict] = {}
        for d in db.all("SELECT d.final_path, d.library_folder, "
                        "(SELECT j.franchise_id FROM jobs j WHERE j.episode_id = d.episode_id ORDER BY j.id DESC LIMIT 1) "
                        "AS franchise_id FROM downloads d ORDER BY d.final_path"):
            try:
                rel = Path(d["final_path"]).resolve().relative_to((plex_dir / d["library_folder"]).resolve())
            except (ValueError, OSError):
                continue
            if len(rel.parts) < 2 or (d["library_folder"], rel.parts[0]) in seen:
                continue
            inner = Path(*rel.parts[1:])
            if not (plex_dir / d["library_folder"] / rel).exists():
                continue
            group = groups.setdefault((d["library_folder"], rel.parts[0]), {
                "library": d["library_folder"], "folder": rel.parts[0], "item_id": None,
                "franchise_id": d["franchise_id"], "anilist_id": None, "title": None, "cover": None, "files": []})
            group["files"].append([*(parse_episode(inner) or ("film", 1, 1)), inner.as_posix()])
        entries.extend(groups.values())
    for entry in entries:
        entry["files"] = sorted(entry["files"])[:max(0, MAX_VIEW_FILES - total)]
        total += len(entry["files"])
    return entries


def delete(db: Database, plex_dir: Path | None, data: dict) -> None:
    """Supprime une série (tout le dossier), une saison ou des épisodes d'une bibliothèque.
    `data` = {library, folder, paths: [chemins relatifs au dossier] | "all"}. Jamais en dehors du dossier."""
    library, folder, paths = data.get("library"), data.get("folder"), data.get("paths")
    if plex_dir is None or not isinstance(library, str) or not isinstance(folder, str):
        raise ValueError("action.bad_data")
    root = (plex_dir / library).resolve()
    base = (root / folder).resolve()
    if base.parent != root or not base.is_dir() or folder in ("", ".", ".."):
        raise ValueError("action.bad_data")
    removed: list[Path] = []
    if paths == "all":
        removed = [p for p in base.rglob("*") if p.is_file()]
        shutil.rmtree(base)
    elif isinstance(paths, list) and paths and len(paths) <= 5000 and all(isinstance(p, str) for p in paths):
        targets = []
        for rel in paths:
            target = (base / rel).resolve()
            if base not in target.parents or not target.is_file():
                raise ValueError("action.bad_data")
            targets.append(target)
        for target in targets:
            target.unlink()
            removed.append(target)
            parent = target.parent                      # dossier de saison vide : enlevé aussi
            while parent != base and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
    else:
        raise ValueError("action.bad_data")
    gone = {str(p) for p in removed}
    for row in db.all("SELECT episode_id, library_folder, final_path FROM downloads WHERE library_folder = ?", (library,)):
        path = Path(row["final_path"]).resolve()
        if str(path) in gone or (paths == "all" and base in path.parents):
            db.execute("DELETE FROM downloads WHERE episode_id = ? AND library_folder = ?",
                       (row["episode_id"], row["library_folder"]))
    log.info("Bibliothèque : %d fichier(s) supprimé(s) dans %s/%s", len(removed), library, folder)
    scan(db, plex_dir)                                  # met la liste à jour tout de suite


# --- État pour le site (copie chiffrée) ----------------------------------------------------------

MAX_ITEMS = 800


def state(db: Database, plex_dir: Path | None = None) -> dict:
    scanned = db.one("SELECT value FROM settings WHERE key = 'library_scanned_at'")
    counts = {r["item_id"]: r["n"] for r in db.all("SELECT item_id, COUNT(*) n FROM library_files GROUP BY item_id")}
    items = []
    for r in db.all("SELECT * FROM library_items ORDER BY status = 'review' DESC, folder LIMIT ?", (MAX_ITEMS,)):
        files = json.loads(r["files_json"])
        items.append({
            "id": r["id"], "library": r["library_folder"], "folder": r["folder"], "status": r["status"],
            "anilist_id": r["anilist_id"], "title": r["title"], "cover": r["cover"], "score": r["score"],
            "franchise_id": r["franchise_id"], "linked": bool(r["linked_at"]), "files": len(files),
            "present": counts.get(r["id"], 0), "groups": groups_of(files),
            "mapping": json.loads(r["mapping_json"]) if r["mapping_json"] else None,
            "candidates": json.loads(r["candidates_json"]) if r["status"] in ("review", "not_found") else [],
        })
    episodes = [r["episode_id"] for r in db.all("SELECT DISTINCT episode_id FROM library_files ORDER BY 1")]
    franchises = sorted({i["franchise_id"] for i in items if i["franchise_id"]})
    if plex_dir is None and _scanner is not None:
        plex_dir = _scanner.plex_dir
    return {"library": {"scanned_at": int(scanned["value"]) if scanned else None, "items": items,
                        "view": view(db, plex_dir)},
            "library_episodes": episodes, "library_franchises": franchises}


# --- Fil de fond ---------------------------------------------------------------------------------

_scanner: "LibraryScanner | None" = None


def request_scan() -> None:
    if _scanner is not None:
        _scanner.request_scan()


def wake() -> None:
    if _scanner is not None:
        _scanner.wake.set()


class LibraryScanner:
    """Scan toutes les 6 h (et à la demande), puis AniList (2,5 s par requête), puis le catalogue."""

    def __init__(self, db: Database, plex_dir: Path, lookup: Callable[[list[int]], dict] | None,
                 on_change: Callable[[], None] = lambda: None, client: al.AniListClient | None = None,
                 stop: threading.Event | None = None, episodes: Callable[[list[int]], dict] | None = None):
        self.db = db
        self.episodes = episodes
        self.plex_dir = plex_dir
        self.lookup = lookup
        self.on_change = on_change
        self.client = client or al.AniListClient()
        self.stop = stop or threading.Event()
        self.wake = threading.Event()
        self._rescan = True

    def request_scan(self) -> None:
        self._rescan = True
        self.wake.set()

    def run_once(self) -> bool:
        """Une passe. Retourne True s'il reste du travail."""
        changed = False
        if self._rescan:
            self._rescan = False
            stats = scan(self.db, self.plex_dir)
            log.info("Scan des bibliothèques : %d nouveau(x), %d modifié(s), %d retiré(s).",
                     stats["new"], stats["updated"], stats["removed"])
            changed = True
        pending = items_to_match(self.db)
        for item in pending[:5]:
            if self.stop.is_set():
                break
            match_item(self.db, self.client, item)
            changed = True
        fill_manual(self.db, self.client)
        lookup_ok = True
        if self.lookup is not None:
            ids = ids_to_link(self.db)
            if ids:
                try:
                    answers = self.lookup(ids)
                except Exception as exc:                # serveur injoignable : au prochain tour (5 min)
                    log.warning("Recherche dans le catalogue impossible (%s)", type(exc).__name__)
                    lookup_ok = False
                else:
                    log.info("Bibliothèque : %d élément(s) liés au catalogue.", apply_lookup(self.db, answers))
                    for missing in set(ids) - {int(k) for k in answers}:
                        self.db.execute("UPDATE library_items SET linked_at = ? WHERE anilist_id = ?",
                                        (int(time.time()), missing))
                    changed = True
        if self.episodes is not None and mapped_to_link(self.db):
            try:
                log.info("Bibliothèque : %d dossier(s) répartis à la main liés.", link_mapped(self.db, self.episodes))
                changed = True
            except Exception as exc:                    # serveur injoignable : au prochain tour
                log.warning("Épisodes du catalogue introuvables (%s)", type(exc).__name__)
        if changed:
            self.on_change()
        return len(pending) > 5 or bool(lookup_ok and self.lookup and ids_to_link(self.db))

    def run(self) -> None:
        last_scan = time.monotonic()
        self.stop.wait(20)                             # laisser le client se connecter d'abord
        while not self.stop.is_set():
            if time.monotonic() - last_scan > SCAN_EVERY:
                self._rescan = True
            if self._rescan:
                last_scan = time.monotonic()
            try:
                more = self.run_once()
            except al.RateLimited as exc:
                log.info("AniList limite les requêtes : pause de %.0f s", exc.retry_after)
                self.stop.wait(exc.retry_after)
                continue
            except Exception:
                log.exception("Scan des bibliothèques : erreur")
                more = False
            self.wake.wait(1 if more else 300)
            self.wake.clear()

    def start(self) -> None:
        global _scanner
        _scanner = self
        threading.Thread(target=self.run, name="library-scanner", daemon=True).start()
