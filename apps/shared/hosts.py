"""Lecteurs vidéo que `mp4mdl` sait lire (D5). Le serveur n'envoie que ceux-là aux clients.

La liste vient de mp4mdl lui-même (`supported_hosts()`, depuis la 0.2.0) : pour ajouter un
lecteur, on le fait dans mp4mdl, on publie une version, et on change la version dans
requirements.txt. Plus de liste recopiée ici (plan v3 § 9 bis).
"""
from __future__ import annotations

from urllib.parse import urlparse

from mp4mdl import supported_hosts

MP4MDL_HOSTS = frozenset(supported_hosts())


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def is_supported(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in MP4MDL_HOSTS


def is_supported_host(host: str | None) -> bool:
    return (host or "").lower() in MP4MDL_HOSTS
