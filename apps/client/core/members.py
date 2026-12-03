"""Membres, permissions, invitations et demandes d'un client (phase 10, D8 / D50).

Le client est la seule autorité : il garde les membres et leurs clés, vérifie chaque action signée
et chaque invitation. Le serveur ne reçoit qu'une copie de la liste (qui est membre, sans les
permissions) pour savoir à qui montrer le client.
"""
from __future__ import annotations

import json
import time

from apps.shared import crypto
from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("client.members")

PERMISSIONS = ("request", "auto_approve", "manage_queue", "manage_client")
MAX_INVITE_SECONDS = 7 * 86400
MEMBER_FIELDS = ("user_id", "username", "sign_pk", "box_pk", "recovery_pk")


class MemberError(Exception):
    def __init__(self, key: str):
        super().__init__(key)
        self.key = key


def permissions_of(member: dict) -> dict:
    if member["role"] == "owner":
        return {p: True for p in PERMISSIONS}
    raw = json.loads(member["permissions"] or "{}")
    return {p: bool(raw.get(p)) for p in PERMISSIONS}


def clean_permissions(value, granted_by: dict) -> dict:
    """Permissions demandées -> dict propre. Seul le propriétaire donne `manage_client`."""
    if not isinstance(value, dict) or set(value) - set(PERMISSIONS):
        raise MemberError("member.bad_permissions")
    out = {p: bool(value.get(p)) for p in PERMISSIONS}
    if out["manage_client"] and granted_by["role"] != "owner":
        raise MemberError("member.owner_only")
    return out


def _target(db: Database, user_id) -> dict:
    row = db.one("SELECT * FROM members WHERE user_id = ?", (user_id,)) if isinstance(user_id, int) else None
    if row is None:
        raise MemberError("member.unknown")
    return dict(row)


def set_permissions(db: Database, actor: dict, user_id, permissions) -> None:
    target = _target(db, user_id)
    if target["role"] == "owner":
        raise MemberError("member.is_owner")
    # Un membre « gérer le client » ne peut pas retirer ce droit à un autre : seul le propriétaire.
    if actor["role"] != "owner" and json.loads(target["permissions"] or "{}").get("manage_client"):
        raise MemberError("member.owner_only")
    db.execute("UPDATE members SET permissions = ? WHERE user_id = ?",
               (json.dumps(clean_permissions(permissions, actor)), user_id))


def remove(db: Database, actor: dict, user_id) -> None:
    target = _target(db, user_id)
    if target["role"] == "owner":
        raise MemberError("member.is_owner")
    if actor["user_id"] != user_id and actor["role"] != "owner" \
            and json.loads(target["permissions"] or "{}").get("manage_client"):
        raise MemberError("member.owner_only")
    db.execute("DELETE FROM members WHERE user_id = ?", (user_id,))
    log.info("%s n'est plus membre (retiré par %s).", target["username"], actor["username"])


# --- Invitations ------------------------------------------------------------------------------

def create_invite(db: Database, actor: dict, data: dict) -> int:
    try:
        invite_pk = crypto.b64d(data.get("invite_pk") or "")
    except crypto.CryptoError as exc:
        raise MemberError("invite.bad_key") from exc
    seconds = data.get("expires_in")
    if len(invite_pk) != 32 or not isinstance(seconds, int) or not 60 <= seconds <= MAX_INVITE_SECONDS:
        raise MemberError("invite.bad_data")
    permissions = clean_permissions(data.get("permissions"), actor)
    now = int(time.time())
    try:
        return db.execute("INSERT INTO invites (invite_pk, permissions, label, created_by, created_at, expires_at) "
                          "VALUES (?, ?, ?, ?, ?, ?)", (invite_pk, json.dumps(permissions),
                                                         str(data.get("label") or "")[:60], actor["user_id"], now,
                                                         now + seconds)).lastrowid
    except Exception as exc:
        raise MemberError("invite.duplicate") from exc


def revoke_invite(db: Database, invite_id) -> None:
    if not isinstance(invite_id, int):
        raise MemberError("invite.bad_data")
    db.execute("DELETE FROM invites WHERE id = ? AND used_by IS NULL", (invite_id,))


def accept_invite(db: Database, client_id: int, member: dict, invite_pk: str, sig: str) -> str:
    """Invitation relayée par le serveur. Retourne '' si acceptée, sinon la clé d'erreur."""
    if not isinstance(member, dict) or set(MEMBER_FIELDS) - set(member) or not isinstance(member["user_id"], int):
        return "invite.bad_data"
    try:
        pk = crypto.b64d(invite_pk)
        keys = {k: crypto.b64d(member[k]) for k in ("sign_pk", "box_pk", "recovery_pk")}
        signature = crypto.b64d(sig)
    except (crypto.CryptoError, TypeError):
        return "invite.bad_data"
    if any(len(v) != 32 for v in keys.values()):
        return "invite.bad_data"
    now = int(time.time())
    with db.transaction():
        invite = db.one("SELECT * FROM invites WHERE invite_pk = ?", (pk,))
        if invite is None:
            return "invite.unknown"
        if invite["used_by"] is not None:
            return "invite.used"
        if invite["expires_at"] < now:
            return "invite.expired"
        if not crypto.verify_signature(pk, crypto.invite_message(client_id, invite_pk, member), signature):
            log.warning("Invitation refusée : signature invalide (lien modifié ?)")
            return "invite.bad_proof"
        if db.one("SELECT 1 FROM members WHERE user_id = ?", (member["user_id"],)):
            return "invite.already_member"
        db.execute("INSERT INTO members (user_id, username, sign_pk, box_pk, recovery_pk, role, permissions, "
                   "added_by, added_at) VALUES (?, ?, ?, ?, ?, 'member', ?, ?, ?)",
                   (member["user_id"], str(member["username"])[:60], keys["sign_pk"], keys["box_pk"],
                    keys["recovery_pk"], invite["permissions"], invite["created_by"], now))
        db.execute("UPDATE invites SET used_by = ?, used_at = ? WHERE id = ?", (member["user_id"], now, invite["id"]))
    log.info("%s a rejoint ce client par invitation.", member["username"])
    return ""


# --- Demandes ---------------------------------------------------------------------------------

def add_request(db: Database, member: dict, item: dict) -> int:
    return db.execute(
        "INSERT INTO requests (user_id, franchise_id, media_id, lang, library_folder, mode, title_cache, "
        "include_films, include_ova, episodes, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (member["user_id"], item["franchise_id"], item["media_id"], item["lang"], item["library_folder"],
         item["mode"], item["title"], item.get("include_films", 0), item.get("include_ova", 0),
         item.get("episodes"), int(time.time()))).lastrowid


def decide_request(db: Database, actor: dict, request_id, approve: bool):
    """Retourne la demande (dict) si elle était en attente."""
    if not isinstance(request_id, int):
        raise MemberError("request.unknown")
    row = db.one("SELECT * FROM requests WHERE id = ? AND status = 'pending'", (request_id,))
    if row is None:
        raise MemberError("request.unknown")
    db.execute("UPDATE requests SET status = ?, decided_by = ?, decided_at = ? WHERE id = ?",
               ("approved" if approve else "refused", actor["user_id"], int(time.time()), request_id))
    return dict(row)


def cancel_request(db: Database, actor: dict, request_id) -> dict:
    """Retirer une demande en attente : la sienne, ou n'importe laquelle avec « gérer la file »."""
    if not isinstance(request_id, int):
        raise MemberError("request.unknown")
    row = db.one("SELECT * FROM requests WHERE id = ? AND status = 'pending'", (request_id,))
    if row is None:
        raise MemberError("request.unknown")
    if row["user_id"] != actor["user_id"] and not permissions_of(actor).get("manage_queue"):
        raise MemberError("request.not_yours")
    db.execute("DELETE FROM requests WHERE id = ?", (request_id,))
    log.info("Demande %s annulée par %s.", request_id, actor.get("username"))
    return dict(row)


# --- Ce qui part au serveur et dans la copie chiffrée --------------------------------------------

def public_list(db: Database) -> list[dict]:
    """Copie pour le serveur : qui est membre (sans les permissions)."""
    return [{"user_id": r["user_id"], "username": r["username"], "role": r["role"]}
            for r in db.all("SELECT user_id, username, role FROM members ORDER BY role DESC, username")]


def apply_rekeys(db: Database, certs) -> int:
    """Un membre a changé de mot de passe (donc de clés) : chaque certificat est signé par son
    ANCIENNE clé, que ce client connaît. Appliqué seulement si la clé connue est encore l'ancienne
    (les certificats déjà appliqués ou d'un autre client sont ignorés). Retourne le nombre appliqué."""
    from apps.shared import crypto
    done = 0
    for cert in certs if isinstance(certs, list) else []:
        body = cert.get("body") if isinstance(cert, dict) else None
        user_id = body.get("user_id") if isinstance(body, dict) else None
        row = db.one("SELECT user_id, username, sign_pk FROM members WHERE user_id = ?", (user_id,))             if isinstance(user_id, int) else None
        if row is None:
            continue
        try:
            body = crypto.check_rekey(cert, row["sign_pk"])
        except crypto.CryptoError:
            continue                                    # déjà appliqué, ou pas valable
        db.execute("UPDATE members SET sign_pk = ?, box_pk = ? WHERE user_id = ?",
                   (crypto.b64d(body["new_sign_pk"]), crypto.b64d(body["new_box_pk"]), user_id))
        log.info("Nouvelles clés pour %s (mot de passe changé).", row["username"])
        done += 1
    return done


def state(db: Database) -> dict:
    """Pour la copie chiffrée : membres + permissions, invitations actives, demandes en attente."""
    now = int(time.time())
    names = {r["user_id"]: r["username"] for r in db.all("SELECT user_id, username FROM members")}
    return {
        "members": [{"user_id": r["user_id"], "username": r["username"], "role": r["role"],
                     "permissions": permissions_of(dict(r)), "added_at": r["added_at"]}
                    for r in db.all("SELECT * FROM members ORDER BY role DESC, username")],
        "invites": [{"id": r["id"], "label": r["label"], "permissions": json.loads(r["permissions"]),
                     "expires_at": r["expires_at"], "created_by": names.get(r["created_by"], "?")}
                    for r in db.all("SELECT * FROM invites WHERE used_by IS NULL AND expires_at > ? "
                                    "ORDER BY created_at DESC", (now,))],
        "requests": [{"id": r["id"], "user_id": r["user_id"], "username": names.get(r["user_id"], "?"),
                      "franchise_id": r["franchise_id"], "media_id": r["media_id"], "lang": r["lang"],
                      "mode": r["mode"], "title": r["title_cache"], "created_at": r["created_at"]}
                     for r in db.all("SELECT * FROM requests WHERE status = 'pending' ORDER BY created_at")],
    }
