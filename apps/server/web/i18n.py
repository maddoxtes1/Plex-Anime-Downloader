"""Traductions du site (D28). Langue par défaut : fr. Ajouter une langue = un fichier JSON."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from apps.shared.log import get_logger

log = get_logger("i18n")
I18N_DIR = Path(__file__).parent / "i18n"
DEFAULT_LANG = "fr"


@lru_cache(maxsize=None)
def messages(lang: str = DEFAULT_LANG) -> dict[str, str]:
    path = I18N_DIR / f"{lang}.json"
    if not path.exists():
        path = I18N_DIR / f"{DEFAULT_LANG}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def t(key: str, lang: str = DEFAULT_LANG, **values) -> str:
    text = messages(lang).get(key)
    if text is None:
        log.warning("Traduction manquante : %s", key)
        return key
    return text.format(**values) if values else text


def client_messages(prefixes: tuple[str, ...], lang: str = DEFAULT_LANG) -> dict[str, str]:
    """Sous-ensemble envoyé au JavaScript de la page (messages d'erreur, etc.)."""
    prefixes = tuple(prefixes)
    return {k: v for k, v in messages(lang).items() if k.startswith(prefixes)}
