"""Config d'un client (D16) : validée par le serveur ET par le client."""
from __future__ import annotations

import re

from .naming import (
    DEFAULT_FILE_FORMAT, DEFAULT_FOLDER_FORMAT, FILM_FORMATS, OVA_SEASON_FORMATS, OVA_SERIES_FORMATS, NamingError,
    validate_format, validate_library_folder,
)

LANGS = ("vf", "vostfr", "vosten", "vqc", "va", "vastfr", "vkr", "vcn")
_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
MAX_LIBRARIES = 20
# Catégories d'une bibliothèque (D53) : séries, OAV (+ spéciaux), films. Sans réglage : les trois.
CATEGORIES = ("tv", "ova", "film")
OVA_MODES = ("season", "series")      # OAV dans le dossier de la série, ou comme une série à part
EXTRA_FORMATS = (("ova_folder_format", "folder"), ("ova_file_format", "file"),
                 ("film_folder_format", "folder"), ("film_file_format", "film_file"))


def category_of(kind: str) -> str:
    """Catégorie de bibliothèque d'une saison : un spécial va avec les OAV."""
    return {"ova": "ova", "special": "ova", "film": "film"}.get(kind, "tv")


def accepts(library: dict, lang: str, kind: str = "tv") -> bool:
    return lang in library["langs"] and category_of(kind) in library.get("categories", CATEGORIES)


def library_formats(config: dict, library: dict | None, kind: str = "tv") -> tuple[str, str, str]:
    """(format dossier, format fichier, sorte de fichier) pour une saison de cette catégorie."""
    library = library or {}
    category = category_of(kind)
    if category == "ova":
        default = OVA_SERIES_FORMATS if library.get("ova_mode") == "series" else OVA_SEASON_FORMATS
        return (library.get("ova_folder_format") or default[0], library.get("ova_file_format") or default[1], "file")
    if category == "film":
        return (library.get("film_folder_format") or FILM_FORMATS[0],
                library.get("film_file_format") or FILM_FORMATS[1], "film_file")
    return (library.get("folder_format") or config["default_folder_format"],
            library.get("file_format") or config["default_file_format"], "file")


class ConfigError(ValueError):
    def __init__(self, key: str, detail: str = ""):
        super().__init__(f"{key}: {detail}" if detail else key)
        self.key = key
        self.detail = detail


def default_config() -> dict:
    return {
        "max_parallel_downloads": 2,
        "schedule": {"enabled": False, "start": "01:00", "end": "07:00"},
        "default_folder_format": DEFAULT_FOLDER_FORMAT,
        "default_file_format": DEFAULT_FILE_FORMAT,
        "libraries": [],
    }


def _library(raw, index: int) -> dict:
    if not isinstance(raw, dict):
        raise ConfigError("config.library.not_object", str(index))
    name = raw.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
        raise ConfigError("config.library.name", str(index))
    try:
        folder = validate_library_folder(raw.get("folder", ""))
    except NamingError as exc:
        raise ConfigError("config.library.folder", str(index)) from exc
    langs = raw.get("langs")
    if not isinstance(langs, list) or not langs or any(l not in LANGS for l in langs) or len(set(langs)) != len(langs):
        raise ConfigError("config.library.langs", str(index))
    categories = raw.get("categories", list(CATEGORIES))
    if not isinstance(categories, list) or not categories or any(c not in CATEGORIES for c in categories) \
            or len(set(categories)) != len(categories):
        raise ConfigError("config.library.categories", str(index))
    ova_mode = raw.get("ova_mode") or "season"
    if ova_mode not in OVA_MODES:
        raise ConfigError("config.library.ova_mode", str(index))
    library = {"name": name.strip(), "folder": folder, "langs": langs,
               "categories": [c for c in CATEGORIES if c in categories], "ova_mode": ova_mode,
               "folder_format": None, "file_format": None, **{key: None for key, _ in EXTRA_FORMATS}}
    for key, kind in (("folder_format", "folder"), ("file_format", "file"), *EXTRA_FORMATS):
        value = raw.get(key)
        if value in (None, ""):
            continue
        try:
            validate_format(value, kind)
        except NamingError as exc:
            raise ConfigError(f"config.library.{key}", exc.key) from exc
        library[key] = value
    return library


def validate_config(raw: dict) -> tuple[dict, list[str]]:
    """Retourne (config complète et propre, avertissements). Lève ConfigError si invalide.

    Les clés inconnues sont ignorées avec un avertissement : un vieux client doit
    survivre à un serveur plus récent.
    """
    if not isinstance(raw, dict):
        raise ConfigError("config.not_object")
    config = default_config()
    warnings = [f"config.unknown_key:{k}" for k in raw if k not in config]

    if "max_parallel_downloads" in raw:
        value = raw["max_parallel_downloads"]
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 10:
            raise ConfigError("config.max_parallel_downloads")
        config["max_parallel_downloads"] = value

    if "schedule" in raw:
        schedule = raw["schedule"]
        if not isinstance(schedule, dict) or not isinstance(schedule.get("enabled"), bool):
            raise ConfigError("config.schedule")
        for key in ("start", "end"):
            if not isinstance(schedule.get(key), str) or not _TIME.match(schedule[key]):
                raise ConfigError(f"config.schedule.{key}")
        config["schedule"] = {k: schedule[k] for k in ("enabled", "start", "end")}

    for key, kind in (("default_folder_format", "folder"), ("default_file_format", "file")):
        if key in raw:
            try:
                validate_format(raw[key], kind)
            except NamingError as exc:
                raise ConfigError(f"config.{key}", exc.key) from exc
            config[key] = raw[key]

    if "libraries" in raw:
        libraries = raw["libraries"]
        if not isinstance(libraries, list) or len(libraries) > MAX_LIBRARIES:
            raise ConfigError("config.libraries")
        config["libraries"] = [_library(lib, i) for i, lib in enumerate(libraries)]
        folders = [lib["folder"].lower() for lib in config["libraries"]]
        if len(set(folders)) != len(folders):
            raise ConfigError("config.libraries.duplicate_folder")

    return config, warnings
