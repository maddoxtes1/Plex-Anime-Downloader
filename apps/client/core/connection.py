"""Jumelage du client et fichier de connexion (`/data/connection.json`, droits 0600).

Le fichier contient déjà une LISTE de connexions (multi-serveur plus tard, system_client_server.md
§18), même s'il n'y en a qu'une pour l'instant.
"""
from __future__ import annotations

import json
import os
import platform
from pathlib import Path
from urllib.parse import urlparse

import requests

from apps.shared.log import get_logger
from apps.shared.protocol import APP_VERSION

log = get_logger("client.pair")


class PairError(Exception):
    pass


def parse_link(link: str) -> tuple[str, str]:
    """`https://serveur/link/ABCD-EFGH-IJKL` -> ("https://serveur", "ABCD-EFGH-IJKL")."""
    parsed = urlparse((link or "").strip())
    parts = [p for p in parsed.path.split("/") if p]
    if parsed.scheme not in ("http", "https") or not parsed.netloc or len(parts) < 2 or parts[-2] != "link":
        raise PairError("LINK invalide : il faut l'adresse donnée par le serveur (…/link/CODE)")
    base_path = "/" + "/".join(parts[:-2]) if len(parts) > 2 else ""
    return f"{parsed.scheme}://{parsed.netloc}{base_path}", parts[-1]


def pair(server_url: str, code: str, name: str | None = None, session=None) -> dict:
    session = session or requests
    try:
        response = session.post(f"{server_url}/api/v1/pair", timeout=(5, 30), json={
            "code": code, "name": name or platform.node() or "Client",
            "platform": f"{platform.system().lower()}/{platform.machine().lower()}", "client_version": APP_VERSION})
    except requests.RequestException as exc:
        raise PairError(f"serveur injoignable : {exc}") from exc
    if response.status_code != 200:
        try:
            error = response.json().get("error")
        except ValueError:
            error = f"HTTP {response.status_code}"
        raise PairError(f"jumelage refusé ({error}) : le lien a peut-être expiré ou déjà servi")
    data = response.json()
    return {"server_url": server_url, "client_id": data["client_id"], "token": data["token"],
            "server_name": data.get("server_name") or server_url}


def load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log.error("%s illisible : supprime-le et relance avec LINK=… pour te rejumeler", path)
        return []
    return [c for c in data.get("connections", []) if {"server_url", "client_id", "token"} <= set(c)]


def save(path: Path, connections: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"connections": connections}, handle, indent=2)
    os.replace(tmp, path)


def websocket_url(server_url: str) -> str:
    parsed = urlparse(server_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return f"{scheme}://{parsed.netloc}{parsed.path.rstrip('/')}/ws/client"
