"""Logs : console + fichiers tournants, avec masquage des secrets (D30)."""
from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

_FORMAT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"

# Ce qui ne doit jamais apparaître en clair dans un log.
_SECRET_PATTERNS = [
    (re.compile(r"(Bearer\s+)[A-Za-z0-9_\-\.=]+", re.I), r"\1***"),
    (re.compile(r"(/claim#|/invite#|/link/)[A-Za-z0-9_\-]+"), r"\1***"),
    (re.compile(r'("?(?:token|secret|password|signature|seed|recovery)"?\s*[:=]\s*)"?[^",\s}]+', re.I), r"\1***"),
]


def redact(text: str) -> str:
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        cleaned = redact(message)
        if cleaned != message:
            record.msg, record.args = cleaned, None
        return True


_configured = False


def setup_logging(logs_dir: Path | None, level: str = "INFO", file_name: str = "app.log") -> None:
    """À appeler une seule fois au démarrage du process."""
    global _configured
    root = logging.getLogger()
    if _configured:
        root.setLevel(level)
        return

    root.setLevel(level)
    formatter = logging.Formatter(_FORMAT)
    redactor = RedactingFilter()

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    console.addFilter(redactor)
    root.addHandler(console)

    if logs_dir is not None:
        logs_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            logs_dir / file_name, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redactor)
        root.addHandler(file_handler)

    # Les bibliothèques bavardes restent au niveau WARNING.
    for noisy in ("urllib3", "werkzeug"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    _configured = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
