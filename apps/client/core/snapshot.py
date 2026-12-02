"""Copie chiffrée de l'état du client (D19 / D20), envoyée au serveur qui ne peut pas la lire.

Le navigateur d'un membre la déchiffre avec sa clé X25519 pour afficher la page Réglages (et le
reste de l'état) même quand le client est hors ligne. Contenu : config, dossiers présents dans
PLEX, animes suivis.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from apps.client.core import library as library_mod
from apps.client.core import members as members_mod
from apps.client.core.db import load_config
from apps.shared import crypto
from apps.shared.db import Database

MAX_FOLDERS = 200


def plex_folders(plex_dir: Path | None) -> list[str]:
    """Sous-dossiers de PLEX (les bibliothèques possibles), triés."""
    if plex_dir is None:
        return []
    try:
        names = sorted(p.name for p in plex_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError:
        return []
    return names[:MAX_FOLDERS]


def state(db: Database, plex_dir: Path | None) -> tuple[int, dict]:
    version, config = load_config(db)
    names = {r["user_id"]: r["username"] for r in db.all("SELECT user_id, username FROM members")}
    watchlist = [{**dict(r), "episodes": json.loads(r["episodes"]) if r["episodes"] else None,
                  "added_by": names.get(r["added_by"])} for r in db.all(
        "SELECT id, franchise_id, media_id, lang, library_folder, mode, include_films, include_ova, episodes, "
        "title_cache AS title, added_at, added_by FROM watchlist ORDER BY added_at DESC")]
    # Historique : derniers téléchargés et échecs, avec qui a ajouté l'anime (sa ligne de suivi).
    by_franchise = {}
    for w in db.all("SELECT franchise_id, added_by FROM watchlist ORDER BY media_id IS NOT NULL, added_at"):
        by_franchise.setdefault(w["franchise_id"], names.get(w["added_by"]))
    history = [{"episode_id": r["episode_id"], "lang": r["lang"], "status": r["status"], "at": r["at"],
                "franchise_id": r["franchise_id"], "by": by_franchise.get(r["franchise_id"]),
                "error": r["error"]} for r in db.all(
        "SELECT * FROM ("
        " SELECT d.episode_id, d.lang, 'done' AS status, d.downloaded_at AS at, "
        "  (SELECT j.franchise_id FROM jobs j WHERE j.episode_id = d.episode_id ORDER BY j.id DESC LIMIT 1) AS franchise_id, "
        "  NULL AS error FROM downloads d "
        " UNION ALL "
        " SELECT j.episode_id, j.lang, 'failed', j.updated_at, j.franchise_id, COALESCE(j.error, j.step) FROM jobs j "
        " WHERE j.status IN ('failed', 'waiting_links') AND j.id IN (SELECT MAX(id) FROM jobs GROUP BY episode_id, library_folder) "
        "  AND NOT EXISTS (SELECT 1 FROM downloads d WHERE d.episode_id = j.episode_id)"
        ") ORDER BY at DESC LIMIT 300")]
    # Téléchargé : [épisode, langue] ; franchises qui ont au moins un épisode sur ce client.
    downloads = [[r["episode_id"], r["lang"]] for r in db.all(
        "SELECT DISTINCT episode_id, lang FROM downloads ORDER BY episode_id")]
    franchises = sorted({r["franchise_id"] for r in db.all(
        "SELECT DISTINCT j.franchise_id FROM downloads d JOIN jobs j ON j.episode_id = d.episode_id "
        "AND j.library_folder = d.library_folder")})
    # Jobs pas finis (dernier état par épisode).
    active = [[r["episode_id"], r["status"], r["percent"]] for r in db.all(
        "SELECT episode_id, status, percent FROM jobs WHERE status IN ('queued', 'running', 'waiting_links', 'failed') "
        "AND id IN (SELECT MAX(id) FROM jobs GROUP BY episode_id, library_folder) ORDER BY episode_id")]
    library = library_mod.state(db, plex_dir)                 # D55 : animes déjà présents dans les bibliothèques
    franchises = sorted(set(franchises) | set(library["library_franchises"]))
    return version, {"config_version": version, "config": config, "folders": plex_folders(plex_dir),
                     "watchlist": watchlist, "history": history, "downloads": downloads, "franchises": franchises, "active": active,
                     **members_mod.state(db), **library,
                     "ts": int(time.time())}


def sealed(db: Database, plex_dir: Path | None) -> tuple[int, dict] | None:
    """(version, paquet chiffré pour chaque membre), ou None si le client n'a encore aucun membre."""
    recipients = {r["user_id"]: bytes(r["box_pk"]) for r in db.all("SELECT user_id, box_pk FROM members")}
    if not recipients:
        return None
    version, data = state(db, plex_dir)
    return version, crypto.seal_for_recipients(json.dumps(data, ensure_ascii=False).encode("utf-8"), recipients)
