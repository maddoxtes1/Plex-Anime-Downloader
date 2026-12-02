"""Vérification d'un épisode téléchargé : un lecteur peut répondre « 200 OK » avec une fausse vidéo
(sendvid : clip de 5 s « This video is temporarily unavailable »). Un tel fichier ne doit pas entrer
dans la bibliothèque : le lien est noté « no_video » (il perd des points) et le lien suivant est essayé.

mp4mdl ≥ 0.2.1 fait cette vérification lui-même (`mp4mdl.check`) ; on s'en sert s'il est là. Sinon,
même règle ici : empreinte d'un clip connu, ou vidéo de moins de 30 s / illisible selon ffprobe.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

PLACEHOLDERS = {
    "89b5fdb86b5ddd2e1a41073fa3f4aeb3b32d9371f3ae8f9f840f1010150a1bde":
        "sendvid : « This video is temporarily unavailable »",
}
MIN_DURATION = 30
HASH_LIMIT = 20 * 1024 * 1024


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _duration(path: Path) -> float | None:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        out = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
                             capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return 0.0
    try:
        return float(json.loads(out.stdout or "{}").get("format", {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def video_problem(path: Path) -> str | None:
    """None si le fichier est une vraie vidéo ; sinon ce qui ne va pas."""
    try:
        from mp4mdl import check as mp4mdl_check        # mp4mdl ≥ 0.2.1
    except ImportError:
        mp4mdl_check = None
    if mp4mdl_check is not None:
        try:
            mp4mdl_check.check_video(str(path))
            return None
        except Exception as exc:                        # DownloadError(no_video)
            return getattr(exc, "message", None) or str(exc)
    size = path.stat().st_size
    if size == 0:
        return "fichier vide"
    if size <= HASH_LIMIT and _sha256(path) in PLACEHOLDERS:
        return f"fausse vidéo ({PLACEHOLDERS[_sha256(path)]})"
    duration = _duration(path)
    if duration is not None and duration < MIN_DURATION:
        return f"vidéo trop courte ou illisible ({duration:.0f} s)"
    return None
