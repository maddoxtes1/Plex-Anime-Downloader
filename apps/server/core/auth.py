"""Comptes sans mot de passe côté serveur (D20) : sel, clés publiques, défis signés."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass

from apps.shared import crypto
from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("auth")

USERNAME = re.compile(r"^[A-Za-z0-9_.\-]{3,32}$")
CHALLENGE_TTL = 120


class AuthError(Exception):
    def __init__(self, key: str, status: int = 400):
        super().__init__(key)
        self.key = key
        self.status = status


@dataclass(frozen=True)
class NewUser:
    username: str
    salt: bytes
    sign_pk: bytes
    box_pk: bytes
    recovery_pk: bytes


def count_users(db: Database) -> int:
    return db.one("SELECT COUNT(*) AS n FROM users")["n"]


def get_user(db: Database, user_id: int):
    return db.one("SELECT * FROM users WHERE id = ?", (user_id,))


def get_user_by_name(db: Database, username: str):
    return db.one("SELECT * FROM users WHERE username = ?", (username,))


def _b64_key(value, name: str) -> bytes:
    if not isinstance(value, str):
        raise AuthError(f"auth.bad_{name}")
    try:
        raw = crypto.b64d(value)
    except crypto.CryptoError as exc:
        raise AuthError(f"auth.bad_{name}") from exc
    expected = crypto.SALT_BYTES if name == "salt" else crypto.KEY_BYTES
    if len(raw) != expected:
        raise AuthError(f"auth.bad_{name}")
    return raw


def parse_registration(payload: dict, host: str) -> NewUser:
    """Valide une demande de création de compte et la preuve de possession de la clé."""
    if not isinstance(payload, dict):
        raise AuthError("auth.malformed")
    username = payload.get("username")
    if not isinstance(username, str) or not USERNAME.match(username):
        raise AuthError("auth.bad_username")
    try:
        crypto.validate_kdf_params(payload.get("kdf_params"))
    except crypto.CryptoError as exc:
        raise AuthError(exc.key) from exc

    salt = _b64_key(payload.get("salt"), "salt")
    sign_pk = _b64_key(payload.get("sign_pk"), "sign_pk")
    box_pk = _b64_key(payload.get("box_pk"), "box_pk")
    recovery_pk = _b64_key(payload.get("recovery_pk"), "recovery_pk")
    signature = payload.get("proof")

    message = crypto.register_message(host, username, payload["salt"], payload["sign_pk"],
                                      payload["box_pk"], payload["recovery_pk"])
    proof = crypto.b64d(signature) if isinstance(signature, str) else b""
    if not crypto.verify_signature(sign_pk, message, proof):
        raise AuthError("auth.bad_proof", 401)
    return NewUser(username, salt, sign_pk, box_pk, recovery_pk)


def create_user(db: Database, user: NewUser, is_server_admin: bool = False) -> int:
    try:
        cursor = db.execute(
            "INSERT INTO users (username, kdf_salt, kdf_params, sign_pk, box_pk, recovery_pk, "
            "is_server_admin, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (user.username, user.salt, json.dumps(crypto.KDF_PARAMS), user.sign_pk, user.box_pk,
             user.recovery_pk, int(is_server_admin), int(time.time())),
        )
    except sqlite3.IntegrityError as exc:
        raise AuthError("auth.username_taken", 409) from exc
    log.info("Compte créé : %s%s", user.username, " (admin du serveur)" if is_server_admin else "")
    return cursor.lastrowid


def change_password(db: Database, user, payload: dict, host: str, now: int | None = None):
    """Nouveau mot de passe = nouvelles clés (elles sont tirées du mot de passe). Il faut :
    - `cert` : le certificat « ancienne clé -> nouvelle clé », signé par l'ANCIENNE clé (preuve
      que c'est bien moi, et que mes clients pourront vérifier) ;
    - `proof` : les nouvelles infos signées par la NOUVELLE clé (preuve que je l'ai).
    Retourne la ligne `users` à jour. Les autres sessions sont fermées (key_changed_at)."""
    now = int(time.time()) if now is None else now
    if not isinstance(payload, dict):
        raise AuthError("auth.malformed")
    try:
        crypto.validate_kdf_params(payload.get("kdf_params"))
        body = crypto.check_rekey(payload.get("cert"), user["sign_pk"])
    except crypto.CryptoError as exc:
        raise AuthError(exc.key, 401 if exc.key in ("rekey.bad_signature", "rekey.not_current") else 400) from exc
    salt = _b64_key(payload.get("salt"), "salt")
    sign_pk = _b64_key(payload.get("sign_pk"), "sign_pk")
    box_pk = _b64_key(payload.get("box_pk"), "box_pk")
    if (body["user_id"] != user["id"] or body["new_sign_pk"] != payload["sign_pk"]
            or body["new_box_pk"] != payload["box_pk"]):
        raise AuthError("auth.malformed")
    if sign_pk == bytes(user["sign_pk"]):
        raise AuthError("auth.same_password")
    message = crypto.password_message(host, user["username"], payload["salt"], payload["sign_pk"], payload["box_pk"])
    proof = crypto.b64d(payload["proof"]) if isinstance(payload.get("proof"), str) else b""
    if not crypto.verify_signature(sign_pk, message, proof):
        raise AuthError("auth.bad_proof", 401)
    with db.transaction():
        db.execute("UPDATE users SET kdf_salt = ?, kdf_params = ?, sign_pk = ?, box_pk = ?, key_changed_at = ? "
                   "WHERE id = ?", (salt, json.dumps(payload["kdf_params"]), sign_pk, box_pk, now, user["id"]))
        db.execute("INSERT INTO key_changes (user_id, cert, created_at) VALUES (?, ?, ?)",
                   (user["id"], json.dumps(payload["cert"]), now))
    log.info("Mot de passe changé : %s", user["username"])
    return get_user(db, user["id"])


def key_changes_for_client(db: Database, client_id: int) -> list[dict]:
    """Certificats de changement de clé des membres d'un client, dans l'ordre (à livrer au client)."""
    return [json.loads(r["cert"]) for r in db.all(
        "SELECT kc.cert FROM key_changes kc JOIN client_members_public m ON m.user_id = kc.user_id "
        "WHERE m.client_id = ? ORDER BY kc.id", (client_id,))]


def kdf_info(db: Database, username: str, secret_key: bytes) -> dict:
    """Sel et paramètres d'un compte. Pour un nom inconnu, un faux sel stable : on ne
    révèle pas quels comptes existent."""
    user = get_user_by_name(db, username) if isinstance(username, str) else None
    if user is not None:
        salt = user["kdf_salt"]
    else:
        digest = hmac.new(secret_key, f"fake-salt:{str(username).lower()}".encode(), hashlib.sha256)
        salt = digest.digest()[: crypto.SALT_BYTES]
    return {"salt": crypto.b64e(salt), "kdf_params": crypto.KDF_PARAMS}


class ChallengeStore:
    """Défis de connexion à usage unique, en mémoire (un seul worker gunicorn)."""

    def __init__(self, ttl: int = CHALLENGE_TTL):
        self.ttl = ttl
        self._items: dict[str, tuple[str, str, float]] = {}
        self._lock = threading.Lock()

    def create(self, username: str) -> tuple[str, str]:
        challenge_id = secrets.token_urlsafe(16)
        challenge = crypto.b64e(secrets.token_bytes(32))
        now = time.monotonic()
        with self._lock:
            self._items = {k: v for k, v in self._items.items() if now - v[2] < self.ttl}
            self._items[challenge_id] = (username, challenge, now)
        return challenge_id, challenge

    def take(self, challenge_id: str) -> tuple[str, str] | None:
        with self._lock:
            item = self._items.pop(challenge_id, None) if isinstance(challenge_id, str) else None
        if item is None or time.monotonic() - item[2] >= self.ttl:
            return None
        return item[0], item[1]


def verify_login(db: Database, store: ChallengeStore, payload: dict, host: str):
    """Retourne la ligne `users` si la signature du défi est valide."""
    if not isinstance(payload, dict):
        raise AuthError("auth.malformed")
    taken = store.take(payload.get("challenge_id"))
    if taken is None:
        raise AuthError("auth.challenge_expired", 401)
    username, challenge = taken
    user = get_user_by_name(db, username)
    signature = payload.get("signature")
    proof = b""
    if isinstance(signature, str):
        try:
            proof = crypto.b64d(signature)
        except crypto.CryptoError:
            proof = b""
    if user is None or not crypto.verify_signature(
        user["sign_pk"], crypto.login_message(host, username, challenge), proof
    ):
        raise AuthError("auth.bad_credentials", 401)
    if user["banned"]:
        raise AuthError("auth.banned", 403)
    return user


class SetupCode:
    """Code de premier démarrage, affiché dans les logs (system_client_server.md §9)."""

    def __init__(self, fixed: str | None):
        self.code = (fixed or crypto.new_code(3)).strip().upper()
        self._hash = crypto.hash_token(self.code)

    def check(self, candidate) -> bool:
        if not isinstance(candidate, str):
            return False
        return crypto.tokens_equal(self._hash, crypto.hash_token(candidate.strip().upper()))
