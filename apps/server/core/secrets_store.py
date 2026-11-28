"""Secrets persistants du serveur, stockés dans /data (jamais dans le dépôt)."""
from __future__ import annotations

import os
import secrets
from pathlib import Path


def load_or_create_secret_key(data_dir: Path) -> bytes:
    """SECRET_KEY de Flask, générée une fois : les sessions survivent aux redémarrages."""
    path = data_dir / "secret_key"
    if path.exists():
        key = path.read_bytes()
        if len(key) >= 32:
            return key
    data_dir.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(64)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(key)
    return key
