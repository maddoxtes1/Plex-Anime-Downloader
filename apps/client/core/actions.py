"""Actions signées reçues par le client (D19 / D20).

Le client ne fait confiance qu'aux signatures : une action est appliquée seulement si elle est
signée par un membre qu'il a lui-même enregistré, qu'elle le vise, qu'elle est récente, qu'elle n'a
jamais été vue (anti-rejeu, même après redémarrage) et que ce membre a la permission.
"""
from __future__ import annotations

import hashlib
import json
import time

from apps.client.core import members as members_mod
from apps.shared import crypto
from apps.shared.config_schema import LANGS, ConfigError, accepts
from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("client.actions")

# Permissions qui autorisent chaque action (une suffit). Le propriétaire a tout (D8 / D50).
# watchlist.add avec seulement « request » : devient une demande à approuver.
PERMISSIONS = {
    "watchlist.add": ("auto_approve", "manage_queue", "request"),
    "watchlist.remove": ("manage_queue",),
    "job.retry": ("manage_queue",),
    "request.approve": ("manage_queue",),
    "request.refuse": ("manage_queue",),
    "request.cancel": ("request", "auto_approve", "manage_queue"),   # la sienne seulement, sauf manage_queue
    "config.set": ("manage_client",),
    "invite.create": ("manage_client",),
    "invite.revoke": ("manage_client",),
    "member.set": ("manage_client",),
    "member.remove": ("manage_client",),     # ou soi-même (quitter le client)
    "library.scan": (),                      # D55 ; page Bibliothèque : propriétaire seulement
    "library.choose": ("manage_client",),
    "library.ignore": ("manage_client",),
    "library.reset": ("manage_client",),
    "library.delete": (),                    # propriétaire seulement (fichiers du disque)
    "library.map": ("manage_client",),         # page Approbation : tranches d'épisodes -> œuvres du catalogue      # supprimer une série / saison / des épisodes du disque
}


class ActionError(Exception):
    def __init__(self, key: str):
        super().__init__(key)
        self.key = key


def _member(db: Database, user_id) -> dict | None:
    row = db.one("SELECT * FROM members WHERE user_id = ?", (user_id,)) if isinstance(user_id, int) else None
    return dict(row) if row else None


def _allowed(member: dict, action: str, data=None) -> bool:
    if member["role"] == "owner":
        return True
    if action == "member.remove" and isinstance(data, dict) and data.get("user_id") == member["user_id"]:
        return True                                       # quitter le client
    permissions = members_mod.permissions_of(member)
    return any(permissions.get(p) for p in PERMISSIONS.get(action, ()))


def _seen(db: Database, nonce: str) -> bool:
    now = int(time.time())
    db.execute("DELETE FROM seen_nonces WHERE ts < ?", (now - crypto.NONCE_TTL,))
    try:
        db.execute("INSERT INTO seen_nonces (nonce, ts) VALUES (?, ?)", (nonce, now))
    except Exception:
        return True
    return False


def _log(db: Database, envelope: dict, result: str) -> None:
    body = envelope.get("body") if isinstance(envelope, dict) else {}
    body = body if isinstance(body, dict) else {}
    try:
        payload_hash = hashlib.sha256(crypto.canonical_json(body)).digest()
    except crypto.CryptoError:
        payload_hash = b""
    db.execute("INSERT INTO action_log (user_id, action, payload_hash, signature, ts, result) VALUES (?, ?, ?, ?, ?, ?)",
               (body.get("user_id") if isinstance(body.get("user_id"), int) else None, str(body.get("action"))[:40],
                payload_hash, str(envelope.get("sig", ""))[:120] if isinstance(envelope, dict) else "",
                int(time.time()), result[:60]))


def verify(db: Database, envelope: dict, client_id: int) -> tuple[dict, dict]:
    """Retourne (body, membre) si l'action est valable, sinon lève ActionError."""
    body = envelope.get("body") if isinstance(envelope, dict) else None
    member = _member(db, body.get("user_id")) if isinstance(body, dict) else None
    if member is None:
        raise ActionError("action.unknown_member")
    try:
        body = crypto.verify_envelope(envelope, member["sign_pk"], client_id)
    except crypto.CryptoError as exc:
        raise ActionError(exc.key) from exc
    if _seen(db, body["nonce"]):
        raise ActionError("action.replayed")
    if body["action"] not in PERMISSIONS:
        raise ActionError("action.unknown")
    if not _allowed(member, body["action"], body.get("data")):
        raise ActionError("action.forbidden")
    return body, member


def handle(db: Database, envelope: dict, client_id: int, config: dict) -> str:
    """Vérifie puis applique. Lève ActionError (trace gardée dans action_log dans les deux cas).
    Retourne une info pour le navigateur ('' ou ex. « request.pending »)."""
    try:
        body, member = verify(db, envelope, client_id)
        try:
            info = APPLY[body["action"]](db, body["data"], member, config) or ""
        except members_mod.MemberError as exc:
            raise ActionError(exc.key) from exc
    except ActionError as exc:
        _log(db, envelope, f"refused:{exc.key}")
        log.warning("Action refusée : %s", exc.key)
        raise
    _log(db, envelope, "ok")
    log.info("Action « %s » de %s appliquée.", body["action"], member["username"])
    return info


# --- Actions ------------------------------------------------------------------------------------

def default_library(lang: str) -> str:
    return f"anime_{lang}"


def library_for(config: dict, lang: str, wanted: str | None, kind: str = "tv") -> str:
    """Bibliothèque de destination : celle demandée si elle accepte la langue et la catégorie, sinon
    la première qui les accepte, sinon `anime_<langue>` (aucune bibliothèque réglée, avant la phase 8).
    Des bibliothèques réglées mais aucune pour cette catégorie (ex. pas de case « Films ») : refusé."""
    libraries = config.get("libraries") or []
    if not libraries:
        return default_library(lang)
    for lib in libraries:
        if lib["folder"] == wanted and accepts(lib, lang, kind):
            return wanted
    for lib in libraries:
        if accepts(lib, lang, kind):
            return lib["folder"]
    raise ActionError("action.no_library")


def _watchlist_item(data: dict, config: dict) -> dict:
    """Plan v3 : une franchise (`media_id` absent : ses saisons TV, + films / OAV si cochés) ou une
    seule œuvre AniList (`media_id`)."""
    franchise_id, media_id, lang = data.get("franchise_id"), data.get("media_id"), data.get("lang")
    mode, title = data.get("mode", "auto"), str(data.get("title") or "")[:200]
    if not isinstance(franchise_id, int) or not (media_id is None or isinstance(media_id, int)):
        raise ActionError("action.bad_data")
    if lang not in LANGS or mode not in ("auto", "once"):
        raise ActionError("action.bad_data")
    kind = data.get("kind") or "tv"
    if kind not in ("tv", "ova", "film", "special"):
        raise ActionError("action.bad_data")
    films, ova = data.get("include_films") is True, data.get("include_ova") is True
    # Sélection d'épisodes (une seule œuvre) : numéros d'épisode, sinon tous.
    episodes = data.get("episodes")
    if episodes is not None:
        if media_id is None or not isinstance(episodes, list) or not episodes or len(episodes) > 5000 or not all(
                isinstance(n, int) and not isinstance(n, bool) and 0 <= n < 100000 for n in episodes):
            raise ActionError("action.bad_data")
        episodes = json.dumps(sorted(set(episodes)))
    return {"franchise_id": franchise_id, "media_id": media_id, "lang": lang, "mode": mode, "title": title,
            "include_films": int(films and media_id is None), "include_ova": int(ova and media_id is None),
            "episodes": episodes, "library_folder": library_for(config, lang, data.get("library_folder"), kind)}


def _watchlist_add(db: Database, data: dict, member: dict, config: dict) -> str:
    item = _watchlist_item(data, config)
    permissions = members_mod.permissions_of(member)
    if not (permissions["auto_approve"] or permissions["manage_queue"]):
        members_mod.add_request(db, member, item)          # seulement « demander » : à approuver
        log.info("Demande de %s : %s (en attente)", member["username"], item["title"])
        return "request.pending"
    _watchlist_put(db, item, member["user_id"])
    return ""


def _watchlist_put(db: Database, item: dict, added_by: int) -> None:
    episodes = item.get("episodes")
    if episodes is not None:
        # Une nouvelle sélection s'ajoute à l'ancienne (même œuvre, même bibliothèque) ; « tous » l'emporte.
        old = db.one("SELECT episodes FROM watchlist WHERE franchise_id = ? AND IFNULL(media_id, 0) = IFNULL(?, 0) "
                     "AND library_folder = ?", (item["franchise_id"], item["media_id"], item["library_folder"]))
        if old is not None:
            episodes = None if old["episodes"] is None else \
                json.dumps(sorted(set(json.loads(old["episodes"])) | set(json.loads(episodes))))
    db.execute(
        "INSERT INTO watchlist (franchise_id, media_id, lang, library_folder, mode, title_cache, include_films, "
        "include_ova, episodes, added_by, added_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(franchise_id, IFNULL(media_id, 0), library_folder) DO UPDATE SET lang = excluded.lang, "
        "mode = excluded.mode, title_cache = excluded.title_cache, include_films = excluded.include_films, "
        "include_ova = excluded.include_ova, episodes = excluded.episodes",
        (item["franchise_id"], item["media_id"], item["lang"], item["library_folder"], item["mode"], item["title"],
         item.get("include_films", 0), item.get("include_ova", 0), episodes, added_by, int(time.time())))


def _watchlist_remove(db: Database, data: dict, member: dict, config: dict) -> None:
    if not isinstance(data.get("id"), int):
        raise ActionError("action.bad_data")
    db.execute("DELETE FROM watchlist WHERE id = ?", (data["id"],))


def _job_retry(db: Database, data: dict, member: dict, config: dict) -> None:
    if not isinstance(data.get("job_id"), int):
        raise ActionError("action.bad_data")
    db.execute("UPDATE jobs SET status = 'queued', error = NULL, step = '', updated_at = ? WHERE id = ? "
               "AND status IN ('failed', 'waiting_links', 'cancelled')", (int(time.time()), data["job_id"]))


def _config_set(db: Database, data: dict, member: dict, config: dict) -> None:
    """Remplace la config. `base_version` = version que le navigateur a modifiée : si quelqu'un l'a
    changée entre-temps, refus (pas d'écrasement silencieux)."""
    from apps.client.core.db import save_config
    new, base = data.get("config"), data.get("base_version")
    if not isinstance(new, dict) or not isinstance(base, int):
        raise ActionError("action.bad_data")
    current = db.one("SELECT version FROM config WHERE id = 1")["version"]
    if base != current:
        raise ActionError("config.conflict")
    try:
        save_config(db, new, member["user_id"])
    except ConfigError as exc:
        raise ActionError(exc.key) from exc


def _request_approve(db: Database, data: dict, member: dict, config: dict) -> None:
    row = members_mod.decide_request(db, member, data.get("id"), approve=True)
    _watchlist_put(db, {"franchise_id": row["franchise_id"], "media_id": row["media_id"], "lang": row["lang"],
                        "mode": row["mode"], "title": row["title_cache"], "library_folder": row["library_folder"],
                        "include_films": row["include_films"], "include_ova": row["include_ova"],
                        "episodes": row["episodes"]}, row["user_id"])


def _request_refuse(db: Database, data: dict, member: dict, config: dict) -> None:
    members_mod.decide_request(db, member, data.get("id"), approve=False)


def _request_cancel(db: Database, data: dict, member: dict, config: dict) -> None:
    members_mod.cancel_request(db, member, data.get("id"))


def _invite_create(db: Database, data: dict, member: dict, config: dict) -> None:
    members_mod.create_invite(db, member, data)


def _library(fn):
    def apply(db: Database, data: dict, member: dict, config: dict) -> None:
        from apps.client.core import library
        try:
            fn(library, db, data)
        except ValueError as exc:
            raise ActionError(str(exc)) from exc
        library.wake()
    return apply


APPLY = {"watchlist.add": _watchlist_add, "watchlist.remove": _watchlist_remove, "job.retry": _job_retry,
         "config.set": _config_set,
         "request.approve": _request_approve, "request.refuse": _request_refuse, "request.cancel": _request_cancel,
         "invite.create": _invite_create,
         "invite.revoke": lambda db, d, m, c: members_mod.revoke_invite(db, d.get("id")),
         "member.set": lambda db, d, m, c: members_mod.set_permissions(db, m, d.get("user_id"), d.get("permissions")),
         "member.remove": lambda db, d, m, c: members_mod.remove(db, m, d.get("user_id")),
         "library.scan": _library(lambda lib, db, d: lib.request_scan()),
         "library.choose": _library(lambda lib, db, d: lib.choose(db, d.get("item_id"), d.get("anilist_id"))),
         "library.ignore": _library(lambda lib, db, d: lib.set_status(db, d.get("item_id"), "ignored")),
         "library.reset": _library(lambda lib, db, d: lib.set_status(db, d.get("item_id"), "new")),
         "library.map": _library(lambda lib, db, d: lib.map_item(db, d)),
         "library.delete": _library(lambda lib, db, d: lib.delete(
             db, lib._scanner.plex_dir if lib._scanner is not None else None, d))}


def subscriptions(db: Database) -> list[dict]:
    return [{"franchise_id": r["franchise_id"], "media_id": r["media_id"], "lang": r["lang"], "mode": r["mode"],
             "include_films": bool(r["include_films"]), "include_ova": bool(r["include_ova"])}
            for r in db.all("SELECT franchise_id, media_id, lang, mode, include_films, include_ova FROM watchlist")]
