"""Formats de nommage des dossiers et des fichiers (D14).

Le format est écrit par l'utilisateur sur le site. Il est validé par le serveur ET
par le client : le client ne fait jamais confiance au serveur pour construire un chemin.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

VARIABLES = ("series", "season", "episode", "lang", "episode_title", "year", "source", "part", "title")
NUMERIC_VARIABLES = ("season", "episode", "year")

DEFAULT_FOLDER_FORMAT = "{series}/Season {season}"
DEFAULT_FILE_FORMAT = "{series}_s{season}_{episode:02}"
EXTENSION = ".mp4"

# OAV / films (D53). {part} = « OAV 1 », « Film 2 » ; {title} = titre propre de l'OAV / du film.
OVA_SEASON_FORMATS = ("{series}/{part}", "{series} - {part} - {episode:02}")   # dans le dossier de la série
OVA_SERIES_FORMATS = ("{title}/Season 01", "{title} - S01E{episode:02}")       # comme une série à part
FILM_FORMATS = ("{title} ({year})", "{title} ({year})")                        # un dossier par film

PRESETS = {
    "defaut": (DEFAULT_FOLDER_FORMAT, DEFAULT_FILE_FORMAT),
    "plex": ("{series}/Season {season:02}", "{series} - S{season:02}E{episode:02}"),
    "dossier_par_saison": ("{series} S{season}", "{series}_{episode_title}_season_{season}_ep{episode:02}"),
}

MAX_FORMAT_LENGTH = 200
MAX_SEGMENT_LENGTH = 150
MAX_DEPTH = 5

_TOKEN = re.compile(r"\{([a-z_]+)(?::0?([1-4]))?\}")
_ANY_BRACE = re.compile(r"[{}]")
_FORBIDDEN_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_SEPARATORS = " _-."
_EMPTY = "\x00"
_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


class NamingError(ValueError):
    """Format ou chemin refusé. `key` sert aux traductions du site."""

    def __init__(self, key: str, detail: str = ""):
        super().__init__(f"{key}: {detail}" if detail else key)
        self.key = key
        self.detail = detail


@dataclass(frozen=True)
class EpisodeInfo:
    series: str
    season: int
    episode: int
    lang: str = ""
    episode_title: str = ""
    year: int | None = None
    source: str = ""
    part: str = ""
    title: str = ""

    def values(self) -> dict[str, object]:
        return {
            "series": self.series,
            "season": self.season,
            "episode": self.episode,
            "lang": self.lang,
            "episode_title": self.episode_title,
            "year": self.year,
            "source": self.source,
            "part": self.part,
            "title": self.title or self.series,
        }


def validate_format(fmt: str, kind: str) -> None:
    """kind = 'folder' (peut contenir /), 'file', ou 'film_file' (fichier sans {episode} permis :
    un film = un fichier). Lève NamingError si refusé."""
    if kind not in ("folder", "file", "film_file"):
        raise ValueError(kind)
    if not isinstance(fmt, str) or not fmt.strip():
        raise NamingError("naming.empty")
    if len(fmt) > MAX_FORMAT_LENGTH:
        raise NamingError("naming.too_long", str(MAX_FORMAT_LENGTH))
    if "\\" in fmt:
        raise NamingError("naming.backslash")
    if kind in ("file", "film_file") and "/" in fmt:
        raise NamingError("naming.slash_in_file")
    if fmt.startswith("/"):
        raise NamingError("naming.absolute")

    found = set()
    for match in _TOKEN.finditer(fmt):
        name, pad = match.group(1), match.group(2)
        if name not in VARIABLES:
            raise NamingError("naming.unknown_variable", name)
        if pad and name not in NUMERIC_VARIABLES:
            raise NamingError("naming.padding_on_text", name)
        found.add(name)

    literal = _TOKEN.sub("", fmt)
    if _ANY_BRACE.search(literal):
        raise NamingError("naming.bad_brace")
    if _FORBIDDEN_CHARS.sub("", literal.replace("/", "")) != literal.replace("/", ""):
        raise NamingError("naming.forbidden_char")

    segments = fmt.split("/")
    if len(segments) > MAX_DEPTH:
        raise NamingError("naming.too_deep", str(MAX_DEPTH))
    for segment in segments:
        if segment.strip() in ("", ".", ".."):
            raise NamingError("naming.bad_segment", segment)

    if kind == "file" and "episode" not in found:
        raise NamingError("naming.file_needs_episode")


def clean_value(value: str) -> str:
    """Nettoie une valeur venue du catalogue avant de l'insérer (un titre peut contenir '/')."""
    value = unicodedata.normalize("NFC", str(value))
    value = _FORBIDDEN_CHARS.sub(" ", value)
    return re.sub(r"\s+", " ", value).strip()


def clean_segment(segment: str) -> str:
    segment = _FORBIDDEN_CHARS.sub(" ", segment)
    segment = re.sub(r"\s+", " ", segment).strip(_SEPARATORS)
    segment = segment[:MAX_SEGMENT_LENGTH].rstrip(" .")
    if segment.upper().split(".")[0] in _WINDOWS_RESERVED:
        segment += "_"
    return segment


def _render(fmt: str, values: dict[str, object]) -> str:
    def replace(match: re.Match) -> str:
        name, pad = match.group(1), match.group(2)
        value = values.get(name)
        if value is None or value == "":
            return _EMPTY
        if name in NUMERIC_VARIABLES:
            number = int(value)
            return str(number).zfill(int(pad)) if pad else str(number)
        return clean_value(str(value)) or _EMPTY

    rendered = _TOKEN.sub(replace, fmt)
    # Une variable vide emporte les séparateurs qui la précèdent : "a_{vide}_b" -> "a_b".
    return re.sub(f"[{re.escape(_SEPARATORS)}]*{_EMPTY}", "", rendered)


def render_relative(folder_fmt: str, file_fmt: str, info: EpisodeInfo, file_kind: str = "file") -> PurePosixPath:
    validate_format(folder_fmt, "folder")
    validate_format(file_fmt, file_kind)
    values = info.values()

    parts = [clean_segment(s) for s in _render(folder_fmt, values).split("/")]
    if file_kind == "film_file" and "{episode" not in file_fmt and info.episode > 1:
        file_fmt += " - {episode:02}"           # plusieurs films dans une même « saison » : pas d'écrasement
    file_name = clean_segment(_render(file_fmt, values))
    if not file_name or any(not p or p in (".", "..") for p in parts):
        raise NamingError("naming.empty_result")
    return PurePosixPath(*parts, file_name + EXTENSION)


def validate_library_folder(name: str) -> str:
    """Nom du dossier d'une bibliothèque : un seul segment, sans chemin."""
    if not isinstance(name, str):
        raise NamingError("naming.library_folder")
    cleaned = clean_segment(name)
    if not cleaned or cleaned != name.strip() or "/" in name or "\\" in name:
        raise NamingError("naming.library_folder", name)
    return cleaned


def build_path(root: Path, library_folder: str, folder_fmt: str, file_fmt: str, info: EpisodeInfo,
               file_kind: str = "file") -> Path:
    """Chemin final absolu, garanti sous `root`."""
    library = validate_library_folder(library_folder)
    relative = render_relative(folder_fmt, file_fmt, info, file_kind)
    root_resolved = root.resolve()
    final = (root_resolved / library / Path(*relative.parts)).resolve()
    if root_resolved not in final.parents:
        raise NamingError("naming.outside_root")
    return final


def preview(folder_fmt: str, file_fmt: str, library_folder: str = "anime_vf") -> str:
    """Aperçu pour le site (exemple fixe)."""
    info = EpisodeInfo(series="Fool Night", season=1, episode=5, lang="vf",
                       episode_title="Le marché des fleurs", year=2024, source="anime-sama")
    return str(PurePosixPath(library_folder) / render_relative(folder_fmt, file_fmt, info))
