"""Hôtes de vidéos que `mp4mdl` sait lire (D5). Le serveur n'envoie que ceux-là."""
from __future__ import annotations

from urllib.parse import urlparse

MP4MDL_HOSTS = frozenset({
    "video.sibnet.ru",
    "vidmoly.to", "vidmoly.biz", "vidmoly.org", "vidmoly.me",
    "ansembed.net",
    "oneupload.to",
    "sendvid.com",
    "uqload.vc", "uqload.is",
    "callistanise.com",
    "minochinos.com",
})


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def is_supported(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in MP4MDL_HOSTS
