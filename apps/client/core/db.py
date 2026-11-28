"""Base du client (`/data/client.db`)."""
from __future__ import annotations

import json
import time
from pathlib import Path

from apps.shared.config_schema import default_config, validate_config
from apps.shared.db import Database

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def open_client_db(path: Path | str) -> Database:
    db = Database(path, MIGRATIONS_DIR)
    if db.one("SELECT 1 FROM config WHERE id = 1") is None:
        db.execute(
            "INSERT INTO config (id, version, value_json, updated_at) VALUES (1, 0, ?, ?)",
            (json.dumps(default_config()), int(time.time())),
        )
    return db


def load_config(db: Database) -> tuple[int, dict]:
    row = db.one("SELECT version, value_json FROM config WHERE id = 1")
    # Revalidée à chaque lecture : une base modifiée à la main ne peut pas injecter de format dangereux.
    config, _ = validate_config(json.loads(row["value_json"]))
    return row["version"], config
