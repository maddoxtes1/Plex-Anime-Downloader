"""Lecture et validation des variables d'environnement (communes aux 3 modes)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

MODES = ("client", "server", "both")


class EnvError(ValueError):
    """Variable d'environnement absente ou invalide."""


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, value: str | None, default: int, lo: int, hi: int) -> int:
    if value is None or value.strip() == "":
        return default
    try:
        number = int(value)
    except ValueError as exc:
        raise EnvError(f"{name} doit être un nombre entier (reçu : {value!r})") from exc
    if not lo <= number <= hi:
        raise EnvError(f"{name} doit être entre {lo} et {hi} (reçu : {number})")
    return number


@dataclass(frozen=True)
class Env:
    mode: str
    data_dir: Path
    downloads_dir: Path
    port: int
    public_url: str | None
    link: str | None
    admin_setup_code: str | None
    trust_proxy: bool
    log_level: str
    threads: int

    @property
    def runs_server(self) -> bool:
        return self.mode in ("server", "both")

    @property
    def runs_client(self) -> bool:
        return self.mode in ("client", "both")

    @property
    def server_db_path(self) -> Path:
        return self.data_dir / "server.db"

    @property
    def client_db_path(self) -> Path:
        return self.data_dir / "client.db"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    def public_url_is_insecure(self) -> bool:
        """Vrai si PUBLIC_URL est en http:// vers autre chose que localhost / un réseau local."""
        if not self.public_url:
            return False
        parsed = urlparse(self.public_url)
        if parsed.scheme != "http":
            return False
        host = (parsed.hostname or "").lower()
        local = host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local")
        private = host.startswith(("10.", "192.168.")) or any(
            host.startswith(f"172.{n}.") for n in range(16, 32)
        )
        return not (local or private)


def load_env(environ: dict[str, str] | None = None) -> Env:
    e = os.environ if environ is None else environ

    mode = (e.get("MODE") or "client").strip().lower()
    if mode not in MODES:
        raise EnvError(f"MODE doit être l'un de {', '.join(MODES)} (reçu : {mode!r})")

    public_url = (e.get("PUBLIC_URL") or "").strip().rstrip("/") or None
    if public_url and urlparse(public_url).scheme not in ("http", "https"):
        raise EnvError("PUBLIC_URL doit commencer par http:// ou https://")

    log_level = (e.get("LOG_LEVEL") or "INFO").strip().upper()
    if log_level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise EnvError("LOG_LEVEL doit être DEBUG, INFO, WARNING ou ERROR")

    return Env(
        mode=mode,
        data_dir=Path(e.get("DATA_DIR") or "/data"),
        downloads_dir=Path(e.get("DOWNLOADS_DIR") or "/downloads"),
        port=_int("PORT", e.get("PORT"), 8080, 1, 65535),
        public_url=public_url,
        link=(e.get("LINK") or "").strip() or None,
        admin_setup_code=(e.get("ADMIN_SETUP_CODE") or "").strip() or None,
        trust_proxy=_bool(e.get("TRUST_PROXY")),
        log_level=log_level,
        threads=_int("THREADS", e.get("THREADS"), 64, 4, 512),
    )
