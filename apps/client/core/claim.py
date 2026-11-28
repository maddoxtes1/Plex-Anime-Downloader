"""Réclamation du client par son propriétaire (D9 / D20).

Le CLIENT génère le secret et l'affiche dans ses logs, après `#` dans l'URL : la partie après `#`
n'est jamais envoyée au serveur. Le navigateur du futur propriétaire calcule
HMAC-SHA512(secret, ses clés publiques) ; le client vérifie avec son secret. Le serveur relaie
mais ne peut pas glisser sa propre clé : il ne connaît pas le secret.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time

from apps.shared import crypto
from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("client.claim")
OWNER_FIELDS = ("user_id", "username", "sign_pk", "box_pk", "recovery_pk")


def claim_message(client_id: int, owner: dict) -> bytes:
    # Même message que apps/server/core/clients.claim_message (et que le JavaScript du site).
    return crypto.canonical_json({"purpose": "pad.claim", "client_id": client_id, "username": owner["username"],
                                  "sign_pk": owner["sign_pk"], "box_pk": owner["box_pk"]})


class ClaimSecret:
    def __init__(self):
        self.value = base64.urlsafe_b64encode(secrets.token_bytes(24)).decode().rstrip("=")

    def url(self, server_url: str, client_id: int) -> str:
        return f"{server_url}/claim/{client_id}#{self.value}"

    def check(self, client_id: int, owner: dict, proof: str) -> bool:
        expected = hmac.new(self.value.encode(), claim_message(client_id, owner), hashlib.sha512).hexdigest()
        return isinstance(proof, str) and hmac.compare_digest(expected, proof.lower())


def has_owner(db: Database) -> bool:
    return db.one("SELECT 1 FROM members WHERE role = 'owner'") is not None


def _valid_owner(owner: dict) -> bool:
    if not isinstance(owner, dict) or set(OWNER_FIELDS) - set(owner):
        return False
    if not isinstance(owner["user_id"], int) or not isinstance(owner["username"], str):
        return False
    try:
        return all(len(crypto.b64d(owner[k])) == 32 for k in ("sign_pk", "box_pk", "recovery_pk"))
    except crypto.CryptoError:
        return False


def set_owner(db: Database, owner: dict) -> None:
    with db.transaction():
        if has_owner(db):
            raise ValueError("claim.already")
        db.execute("INSERT INTO members (user_id, username, sign_pk, box_pk, recovery_pk, role, permissions, added_at) "
                   "VALUES (?, ?, ?, ?, ?, 'owner', '{}', ?)",
                   (owner["user_id"], owner["username"], crypto.b64d(owner["sign_pk"]), crypto.b64d(owner["box_pk"]),
                    crypto.b64d(owner["recovery_pk"]), int(time.time())))
    log.info("Client réclamé par %s : c'est maintenant son propriétaire.", owner["username"])


def handle_offer(db: Database, secret: ClaimSecret | None, client_id: int, owner: dict, proof: str) -> str:
    """Retourne '' si accepté, sinon la clé d'erreur."""
    if has_owner(db):
        return "claim.already"
    if secret is None or not _valid_owner(owner) or not secret.check(client_id, owner, proof):
        log.warning("Réclamation refusée : preuve invalide (mauvais lien de réclamation ?)")
        return "claim.bad_proof"
    set_owner(db, owner)
    return ""


def handle_local(db: Database, owner: dict, trusted: bool) -> str:
    """Mode both : le serveur et le client sont le même conteneur ; le premier admin devient propriétaire."""
    if has_owner(db):
        return "claim.already"
    if not trusted or not _valid_owner(owner):
        return "claim.not_local"
    set_owner(db, owner)
    return ""
