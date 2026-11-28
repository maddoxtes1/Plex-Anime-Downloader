"""Base du serveur (`/data/server.db`)."""
from __future__ import annotations

from pathlib import Path

from apps.shared.db import Database

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def open_server_db(path: Path | str) -> Database:
    return Database(path, MIGRATIONS_DIR)


def get_setting(db: Database, key: str, default: str | None = None) -> str | None:
    row = db.one("SELECT value FROM settings WHERE key = ?", (key,))
    return row["value"] if row else default


def set_setting(db: Database, key: str, value: str) -> None:
    db.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
