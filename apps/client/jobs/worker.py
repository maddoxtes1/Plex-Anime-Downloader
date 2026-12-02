"""File de téléchargement du client (phase 7, D5 / D14 / D16 / D29).

- Le serveur envoie des épisodes prêts (`job`) ; le client garde seulement ceux de sa liste
  d'animes suivis et qu'il n'a pas déjà dans cette bibliothèque (anti-doublon par bibliothèque).
- N téléchargements en parallèle (réglage), seulement dans la plage horaire si elle est activée.
- Chaque lien est essayé avec `mp4mdl` jusqu'au premier qui marche ; le résultat de chaque lien est
  renvoyé au serveur avec la raison de l'échec (mp4mdl 0.2.0). Seul un lien mort (vidéo supprimée,
  page sans vidéo) perd des points ; une coupure, un blocage ou un disque plein ne comptent pas.
- L'avancement (pourcentage) est envoyé pendant le téléchargement.
- mp4mdl travaille dans DATA/tmp ; le fichier final est écrit à côté de sa place dans la bibliothèque
  sous un nom temporaire, puis remplacé d'un coup : un fichier existant n'est jamais abîmé.
"""
from __future__ import annotations

import inspect
import json
import logging
import os
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from apps.client.core.db import load_config
from apps.client.jobs.video_check import video_problem
from apps.shared.db import Database
from apps.shared.log import get_logger
from apps.shared.config_schema import accepts, library_formats
from apps.shared.naming import EpisodeInfo, NamingError, build_path

log = get_logger("client.jobs")
ACTIVE = ("queued", "running", "waiting_links")


def default_downloader(download_path: str, final_path: str, url: str, logger, progress=None):
    """Retourne (réussi, raison de l'échec selon mp4mdl ou None)."""
    from mp4mdl import mp4mdl
    downloader = mp4mdl(download_path=download_path, final_path=final_path, url=url, logger=logger)
    ok = bool(downloader.download(progress=progress))
    return ok, None if ok else downloader.reason


PROGRESS_EVERY = 3.0      # secondes entre deux envois d'avancement au serveur


def in_schedule(schedule: dict, now: datetime | None = None) -> bool:
    if not schedule.get("enabled"):
        return True
    now = now or datetime.now()
    current = now.strftime("%H:%M")
    start, end = schedule["start"], schedule["end"]
    return start <= current < end if start <= end else (current >= start or current < end)   # plage qui passe minuit


class JobQueue:
    def __init__(self, db: Database, plex_dir: Path, temp_dir: Path, emit: Callable[..., None],
                 downloader: Callable[..., bool] = default_downloader,
                 verify: Callable[[Path], str | None] | None = None):
        self.db = db
        self.plex_dir = plex_dir
        self.temp_dir = temp_dir
        self.emit = emit                   # envoie un message au serveur (ignoré si hors ligne)
        self.downloader = downloader
        # Fausse vidéo (« temporairement indisponible ») : vérifiée avec le vrai téléchargeur.
        self.verify = verify if verify is not None else (video_problem if downloader is default_downloader else None)
        try:
            self._with_progress = "progress" in inspect.signature(downloader).parameters
        except (TypeError, ValueError):
            self._with_progress = False
        self.links: dict[int, list[dict]] = {}   # job_id -> liens triés (en mémoire : le serveur les renvoie)
        self.wake = threading.Event()
        self.stop = threading.Event()
        self._lock = threading.Lock()
        self._running = 0
        # Au démarrage : un job « en cours » au moment d'un arrêt repart en file.
        db.execute("UPDATE jobs SET status = 'queued', step = '' WHERE status = 'running'")

    # --- Réception des épisodes ----------------------------------------------------------
    def offer(self, episode: dict, links: list[dict]) -> int | None:
        """Un épisode prêt envoyé par le serveur. Retourne l'id du job créé / mis à jour, ou None."""
        kind = episode.get("season_kind") or "tv"
        # L'œuvre suivie seule, sinon la franchise (saisons TV, + films / OAV si les cases sont cochées).
        # Une œuvre suivie avec une sélection d'épisodes ne prend que ceux-là.
        entry = next((row for row in self.db.all(
            "SELECT * FROM watchlist WHERE lang = ? AND (media_id = ? OR (media_id IS NULL AND franchise_id = ? "
            "AND (? = 'tv' OR (? = 'film' AND include_films = 1) OR (? IN ('ova', 'special') AND include_ova = 1)))) "
            "ORDER BY media_id IS NULL",
            (episode["lang"], episode.get("media_id"), episode.get("franchise_id"), kind, kind, kind))
            if row["episodes"] is None or episode.get("episode_number") in json.loads(row["episodes"])), None)
        if entry is None or not links:
            return None
        library = entry["library_folder"]
        _, config = load_config(self.db)
        libraries = config.get("libraries") or []
        if libraries:
            # D53 : la bibliothèque doit accepter la catégorie (une série suivie en entier reçoit aussi
            # ses OAV / films) ; sinon une autre bibliothèque qui l'accepte, sinon rien.
            own = next((lib for lib in libraries if lib["folder"] == library), None)
            if own is None or not accepts(own, episode["lang"], kind):
                other = next((lib for lib in libraries if accepts(lib, episode["lang"], kind)), None)
                if other is None:
                    return None
                library = other["folder"]
        if self.db.one("SELECT 1 FROM downloads WHERE episode_id = ? AND library_folder = ?", (episode["id"], library)):
            return None                                     # déjà dans cette bibliothèque
        if self.db.one("SELECT 1 FROM library_files WHERE episode_id = ?", (episode["id"],)):
            return None                                     # D55 : déjà dans une bibliothèque (trouvé au scan)
        now = int(time.time())
        job = self.db.one("SELECT id, status FROM jobs WHERE episode_id = ? AND library_folder = ? "
                          f"AND status IN {ACTIVE}", (episode["id"], library))
        if job is None:
            job_id = self.db.execute(
                "INSERT INTO jobs (episode_id, franchise_id, season_number, episode_number, lang, library_folder, status, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)",
                (episode["id"], episode["franchise_id"], episode["season_number"], episode["episode_number"],
                 episode["lang"], library, now, now)).lastrowid
        else:
            job_id = job["id"]
            if job["status"] == "waiting_links":           # de nouveaux liens sont arrivés
                self.db.execute("UPDATE jobs SET status = 'queued', updated_at = ? WHERE id = ?", (now, job_id))
        self.links[job_id] = [{**link, "episode": episode} for link in links]
        self.wake.set()
        return job_id

    # --- Exécution --------------------------------------------------------------------------
    def _next_job(self):
        with self.db.transaction():
            row = self.db.one("SELECT * FROM jobs WHERE status = 'queued' ORDER BY created_at, id LIMIT 1")
            while row is not None and row["id"] not in self.links:
                # Pas de liens en mémoire (redémarrage) : on attend que le serveur les renvoie.
                self.db.execute("UPDATE jobs SET status = 'waiting_links' WHERE id = ?", (row["id"],))
                row = self.db.one("SELECT * FROM jobs WHERE status = 'queued' ORDER BY created_at, id LIMIT 1")
            if row is not None:
                self.db.execute("UPDATE jobs SET status = 'running', updated_at = ? WHERE id = ?", (int(time.time()), row["id"]))
        return row

    def _status(self, job, status: str, step: str = "", error: str | None = None, title: str = "",
                percent: float | None = None) -> None:
        self.db.execute("UPDATE jobs SET status = ?, step = ?, error = ?, percent = ?, updated_at = ? WHERE id = ?",
                        (status, step[:120], error, percent, int(time.time()), job["id"]))
        extra = {"percent": percent} if percent is not None else {}
        self.emit("job_status", job_id=job["id"], episode_id=job["episode_id"], status=status, step=step[:120],
                  title=title[:200], lang=job["lang"], **extra)

    def _progress(self, job, step: str, title: str):
        """Fonction d'avancement pour mp4mdl : envoie le pourcentage au plus toutes les PROGRESS_EVERY s."""
        last = [0.0]

        def report(event: dict) -> None:
            percent = event.get("percent")
            now = time.monotonic()
            if percent is None or (now - last[0] < PROGRESS_EVERY and percent < 100):
                return
            last[0] = now
            self._status(job, "running", step=step, title=title, percent=round(float(percent), 1))
        return report

    def _final_path(self, job, episode: dict, config: dict) -> Path:
        library = next((lib for lib in config["libraries"] if lib["folder"] == job["library_folder"]), None)
        kind = episode.get("season_kind") or "tv"
        folder_fmt, file_fmt, file_kind = library_formats(config, library, kind)
        info = EpisodeInfo(series=episode["series_title"], season=episode["season_number"],
                           episode=episode["episode_number"], lang=episode["lang"],
                           episode_title=episode.get("episode_title") or "",
                           year=episode.get("season_year") or episode.get("year") or None,
                           part=episode.get("season_label") or "" if kind != "tv" else "",
                           title=episode.get("season_title") or "")
        return build_path(self.plex_dir, job["library_folder"], folder_fmt, file_fmt, info, file_kind)

    def run_job(self, job) -> str:
        links = self.links.get(job["id"], [])
        _, config = load_config(self.db)
        episode = links[0]["episode"] if links else None
        title = ""
        if episode and (episode.get("season_kind") or "tv") != "tv":
            title = f"{episode.get('season_title') or episode['series_title']} · {episode.get('season_label')} " \
                    f"· {episode['episode_number']:02}"
        elif episode:
            title = f"{episode['series_title']} S{episode['season_number']}E{episode['episode_number']:02}"
        try:
            final = self._final_path(job, episode, config)
            final.parent.mkdir(parents=True, exist_ok=True)
        except (NamingError, OSError) as exc:
            self._status(job, "failed", error=f"dossier : {exc}", title=title)
            return "failed"
        part = final.with_name(final.stem + ".part" + final.suffix)
        work_dir = self.temp_dir / f"job-{job['id']}"
        logger = logging.getLogger(f"mp4mdl.job{job['id']}")
        for index, link in enumerate(links, start=1):
            if self.stop.is_set():
                self._status(job, "queued", title=title)
                return "stopped"
            step = f"lien {index}/{len(links)} ({link['host']})"
            self._status(job, "running", step=step, title=title)
            reason = None
            try:
                work_dir.mkdir(parents=True, exist_ok=True)
                if self._with_progress:
                    result = self.downloader(str(work_dir), str(part), link["url"], logger,
                                             progress=self._progress(job, step, title))
                else:
                    result = self.downloader(str(work_dir), str(part), link["url"], logger)
                ok, reason = result if isinstance(result, tuple) else (bool(result), None)
            except OSError as exc:                         # problème local : pas la faute du lien
                self._status(job, "failed", error=f"disque : {exc}", title=title)
                return "failed"
            except Exception as exc:                       # mp4mdl a planté sur ce lien
                log.warning("%s : lien %s en erreur (%s)", title, link["host"], exc)
                ok = False
            if reason == "file":                           # disque plein, droits : pas la faute du lien
                self._status(job, "failed", error="disque : mp4mdl n'a pas pu écrire le fichier", title=title)
                return "failed"
            if ok and part.exists() and part.stat().st_size > 0 and self.verify is not None:
                problem = self.verify(part)
                if problem:
                    log.warning("%s : lien %s refusé, %s", title, link["host"], problem)
                    ok, reason = False, "no_video"         # le lien perd des points, on essaie le suivant
            if ok and part.exists() and part.stat().st_size > 0:
                os.replace(part, final)                    # remplacement d'un coup (anti-fichier abîmé)
                self.db.execute(
                    "INSERT INTO downloads (episode_id, library_folder, lang, final_path, link_host, size_bytes, downloaded_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(episode_id, library_folder) DO UPDATE SET "
                    "lang = excluded.lang, final_path = excluded.final_path, link_host = excluded.link_host, "
                    "size_bytes = excluded.size_bytes, downloaded_at = excluded.downloaded_at",
                    (job["episode_id"], job["library_folder"], job["lang"], str(final), link["host"],
                     final.stat().st_size, int(time.time())))
                self.emit("link_result", link_id=link["id"], ok=True)
                self._status(job, "done", step=str(final.relative_to(self.plex_dir)), title=title)
                log.info("Téléchargé : %s", final)
                shutil.rmtree(work_dir, ignore_errors=True)
                return "done"
            part.unlink(missing_ok=True)
            # La raison (mp4mdl 0.2.0) décide côté serveur si l'URL perd des points.
            self.emit("link_result", link_id=link["id"], ok=False, **({"reason": reason} if reason else {}))
            log.info("%s : lien %s échoué (%s)", title, link["host"], reason or "?")
        shutil.rmtree(work_dir, ignore_errors=True)
        self.links.pop(job["id"], None)
        self._status(job, "waiting_links", step="aucun lien n'a marché", title=title)
        return "waiting_links"

    def _worker(self) -> None:
        while not self.stop.is_set():
            _, config = load_config(self.db)
            with self._lock:
                can_start = self._running < config["max_parallel_downloads"] and in_schedule(config["schedule"])
                job = self._next_job() if can_start else None
                if job is not None:
                    self._running += 1
            if job is None:
                self.wake.wait(30)
                self.wake.clear()
                continue
            try:
                self.run_job(job)
            except Exception:
                log.exception("Job %s", job["id"])
                self._status(job, "failed", error="erreur inattendue")
            finally:
                with self._lock:
                    self._running -= 1
                self.wake.set()

    def start(self, workers: int = 10) -> None:
        # Assez de threads pour le maximum réglable ; le réglage limite combien travaillent en même temps.
        for i in range(workers):
            threading.Thread(target=self._worker, name=f"download-{i}", daemon=True).start()
