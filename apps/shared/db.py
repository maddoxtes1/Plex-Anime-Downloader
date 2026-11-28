"""Accès SQLite commun au serveur et au client : connexion + migrations numérotées."""
from __future__ import annotations

import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from .log import get_logger

log = get_logger("db")
_MIGRATION_NAME = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")


def connect(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=10, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection):
    """BEGIN IMMEDIATE ... COMMIT, ou ROLLBACK si exception."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def list_migrations(migrations_dir: Path) -> list[tuple[int, Path]]:
    found = []
    for file in sorted(migrations_dir.glob("*.sql")):
        match = _MIGRATION_NAME.match(file.name)
        if not match:
            raise RuntimeError(f"Nom de migration invalide : {file.name}")
        found.append((int(match.group(1)), file))
    numbers = [n for n, _ in found]
    if numbers != list(range(1, len(numbers) + 1)):
        raise RuntimeError(f"Migrations non continues dans {migrations_dir} : {numbers}")
    return found


def current_version(conn: sqlite3.Connection) -> int:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
    return row["v"] or 0


def migrate(conn: sqlite3.Connection, migrations_dir: Path) -> int:
    """Applique les migrations manquantes, chacune dans sa transaction. Retourne la version finale."""
    version = current_version(conn)
    migrations = list_migrations(migrations_dir)
    latest = migrations[-1][0] if migrations else 0
    if version > latest:
        raise RuntimeError(
            f"La base est en version {version}, ce code ne connaît que {latest}. "
            "Mets l'application à jour au lieu de revenir en arrière."
        )
    for number, file in migrations:
        if number <= version:
            continue
        sql = file.read_text(encoding="utf-8")
        log.info("Migration %03d : %s", number, file.name)
        # executescript fait un COMMIT implicite : on gère la transaction dans le script.
        conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\nINSERT INTO schema_version (version) VALUES ({number});\nCOMMIT;")
        version = number
    return version


class Database:
    """Une connexion par thread, partagée par tout le code d'un process."""

    def __init__(self, path: Path | str, migrations_dir: Path):
        self.path = path
        self.migrations_dir = migrations_dir
        self._local = threading.local()
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.version = migrate(self.conn, migrations_dir)

    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = connect(self.path)
            self._local.conn = conn
        return conn

    def execute(self, sql: str, params=()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    def one(self, sql: str, params=()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def all(self, sql: str, params=()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def transaction(self):
        return transaction(self.conn)
