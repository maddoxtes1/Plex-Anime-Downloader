"""Tokens, signatures et chiffrement (D20).

Compatibilité navigateur : les signatures sont Ed25519 et le chiffrement est celui de
NaCl (`crypto_box` / `crypto_secretbox`), exactement ce que fait `tweetnacl` côté JS.
Le message signé est un JSON *canonique* : clés triées, sans espaces, UTF-8, entiers
seulement (pas de flottants, dont l'écriture diffère entre Python et JS).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time

ENVELOPE_VERSION = 1
MAX_CLOCK_SKEW = 300        # secondes de décalage d'horloge acceptées
NONCE_TTL = 24 * 3600       # durée pendant laquelle un nonce déjà vu est refusé


class CryptoError(ValueError):
    def __init__(self, key: str):
        super().__init__(key)
        self.key = key


# --- Tokens et codes --------------------------------------------------------

def new_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def new_code(groups: int = 2, size: int = 4) -> str:
    """Code lisible type 7F3K-92QX (alphabet sans 0/O/1/I)."""
    alphabet = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
    return "-".join("".join(secrets.choice(alphabet) for _ in range(size)) for _ in range(groups))


def hash_token(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


def tokens_equal(a: bytes, b: bytes) -> bool:
    return hmac.compare_digest(a, b)


# --- Encodage ---------------------------------------------------------------

def b64e(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64d(text: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except (ValueError, TypeError) as exc:
        raise CryptoError("crypto.bad_base64") from exc


def _check_no_float(value) -> None:
    if isinstance(value, float):
        raise CryptoError("crypto.float_in_payload")
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise CryptoError("crypto.non_string_key")
            _check_no_float(v)
    elif isinstance(value, list):
        for v in value:
            _check_no_float(v)


def canonical_json(obj) -> bytes:
    _check_no_float(obj)
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


# --- Paramètres de dérivation du mot de passe (fait dans le navigateur) -------

# Argon2id. Le navigateur dérive 64 octets : [0:32] graine Ed25519, [32:64] clé X25519.
KDF_PARAMS = {"alg": "argon2id", "v": 1, "m": 65536, "t": 3, "p": 1, "len": 64}
SALT_BYTES = 16
KEY_BYTES = 32


def validate_kdf_params(params) -> dict:
    """Le serveur n'accepte que les paramètres connus (pas de version affaiblie)."""
    if params != KDF_PARAMS:
        raise CryptoError("auth.bad_kdf_params")
    return dict(KDF_PARAMS)


def register_message(host: str, username: str, salt: str, sign_pk: str, box_pk: str, recovery_pk: str) -> bytes:
    return canonical_json({
        "purpose": "pad.register", "host": host, "username": username,
        "salt": salt, "sign_pk": sign_pk, "box_pk": box_pk, "recovery_pk": recovery_pk,
    })


def invite_seed(secret: str) -> bytes:
    """Clé d'une invitation (D50) : dérivée du secret qui est après « # » dans le lien."""
    return hashlib.sha512(("pad-invite:" + secret).encode("utf-8")).digest()[:32]


def invite_message(client_id: int, invite_pk: str, member: dict) -> bytes:
    """Signé avec la clé de l'invitation : le serveur, qui ne connaît pas le secret, ne peut pas
    y glisser d'autres clés que celles du vrai invité."""
    return canonical_json({"purpose": "pad.invite", "client_id": client_id, "invite_pk": invite_pk,
                           "username": member["username"],
                           "sign_pk": member["sign_pk"], "box_pk": member["box_pk"],
                           "recovery_pk": member["recovery_pk"]})


def password_message(host: str, username: str, salt: str, sign_pk: str, box_pk: str) -> bytes:
    """Nouveau mot de passe : la NOUVELLE clé signe ses propres infos (preuve qu'elle est à moi)."""
    return canonical_json({"purpose": "pad.password", "host": host, "username": username,
                           "salt": salt, "sign_pk": sign_pk, "box_pk": box_pk})


REKEY_FIELDS = {"purpose", "user_id", "old_sign_pk", "new_sign_pk", "new_box_pk", "ts"}


def check_rekey(cert, old_sign_pk: bytes) -> dict:
    """Certificat de changement de clé : l'ANCIENNE clé signe « je suis remplacée par celle-ci ».
    Pas de date limite (un client hors ligne longtemps doit pouvoir l'appliquer), mais il ne sert
    qu'une fois : seulement si la clé connue est encore l'ancienne. Retourne le body, sinon lève."""
    if not isinstance(cert, dict) or set(cert) != {"body", "sig"}:
        raise CryptoError("rekey.malformed")
    body = cert["body"]
    if not isinstance(body, dict) or set(body) != REKEY_FIELDS or body["purpose"] != "pad.rekey":
        raise CryptoError("rekey.malformed")
    if not isinstance(body["user_id"], int) or not isinstance(body["ts"], int):
        raise CryptoError("rekey.malformed")
    for key in ("old_sign_pk", "new_sign_pk", "new_box_pk"):
        if not isinstance(body[key], str) or len(b64d(body[key])) != 32:
            raise CryptoError("rekey.malformed")
    if b64d(body["old_sign_pk"]) != bytes(old_sign_pk):
        raise CryptoError("rekey.not_current")
    signature = b64d(cert["sig"]) if isinstance(cert["sig"], str) else b""
    if not verify_signature(bytes(old_sign_pk), canonical_json(body), signature):
        raise CryptoError("rekey.bad_signature")
    return body


def login_message(host: str, username: str, challenge: str) -> bytes:
    # `host` empêche un serveur malveillant de relayer le défi d'un autre serveur.
    return canonical_json({"purpose": "pad.login", "host": host, "username": username, "challenge": challenge})


# --- Signatures (PyNaCl importé à la demande) --------------------------------

def _nacl():
    try:
        import nacl.exceptions
        import nacl.public
        import nacl.secret
        import nacl.signing
        import nacl.utils
    except ImportError as exc:  # pragma: no cover - dépend de l'installation
        raise RuntimeError("PyNaCl est requis (pip install pynacl)") from exc
    return nacl


def verify_signature(public_key: bytes, message: bytes, signature: bytes) -> bool:
    nacl = _nacl()
    try:
        nacl.signing.VerifyKey(public_key).verify(message, signature)
        return True
    except (nacl.exceptions.BadSignatureError, ValueError, TypeError):
        return False


def sign(seed: bytes, message: bytes) -> bytes:
    """Utilisé par les tests et par le client (qui signe ses listes de membres)."""
    return _nacl().signing.SigningKey(seed).sign(message).signature


def public_key_from_seed(seed: bytes) -> bytes:
    return bytes(_nacl().signing.SigningKey(seed).verify_key)


def make_envelope(seed: bytes, user_id: int, client_id: int, action: str, data: dict,
                  ts: int | None = None, nonce: bytes | None = None) -> dict:
    body = {
        "v": ENVELOPE_VERSION,
        "user_id": user_id,
        "client_id": client_id,
        "action": action,
        "data": data,
        "ts": int(time.time()) if ts is None else ts,
        "nonce": b64e(nonce or secrets.token_bytes(16)),
    }
    return {"body": body, "sig": b64e(sign(seed, canonical_json(body)))}


class NonceCache:
    """Anti-rejeu en mémoire. Le client persiste aussi les nonces dans sa base."""

    def __init__(self, ttl: int = NONCE_TTL):
        self.ttl = ttl
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def check_and_add(self, nonce: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            if len(self._seen) > 10_000:
                self._seen = {n: t for n, t in self._seen.items() if now - t < self.ttl}
            if nonce in self._seen and now - self._seen[nonce] < self.ttl:
                return False
            self._seen[nonce] = now
            return True


def verify_envelope(envelope: dict, public_key: bytes, expected_client_id: int,
                    now: float | None = None) -> dict:
    """Vérifie forme, signature, client visé et fraîcheur. Retourne le body.

    Le nonce n'est PAS vérifié ici : l'appelant le fait (cache + base), pour pouvoir
    refuser un rejeu même après un redémarrage.
    """
    if not isinstance(envelope, dict) or set(envelope) != {"body", "sig"}:
        raise CryptoError("envelope.malformed")
    body = envelope["body"]
    required = {"v", "user_id", "client_id", "action", "data", "ts", "nonce"}
    if not isinstance(body, dict) or set(body) != required:
        raise CryptoError("envelope.malformed")
    if body["v"] != ENVELOPE_VERSION:
        raise CryptoError("envelope.version")
    if not isinstance(body["action"], str) or not isinstance(body["data"], dict):
        raise CryptoError("envelope.malformed")
    if not isinstance(body["ts"], int) or not isinstance(body["user_id"], int):
        raise CryptoError("envelope.malformed")
    if body["client_id"] != expected_client_id:
        raise CryptoError("envelope.wrong_client")
    now = time.time() if now is None else now
    if abs(now - body["ts"]) > MAX_CLOCK_SKEW:
        raise CryptoError("envelope.expired")
    signature = b64d(envelope["sig"]) if isinstance(envelope["sig"], str) else b""
    if not verify_signature(public_key, canonical_json(body), signature):
        raise CryptoError("envelope.bad_signature")
    return body


# --- Chiffrement pour plusieurs destinataires (copie hors ligne, logs) --------

def seal_for_recipients(plaintext: bytes, recipients: dict[int, bytes]) -> dict:
    """Chiffre `plaintext` une fois, puis la clé pour chaque destinataire (clé X25519).

    Côté navigateur : nacl.box.open(keys[uid].box, keys[uid].nonce, eph_pk, ma_clé_privée)
    puis nacl.secretbox.open(ciphertext, nonce, clé).
    """
    nacl = _nacl()
    data_key = nacl.utils.random(nacl.secret.SecretBox.KEY_SIZE)
    data_nonce = nacl.utils.random(nacl.secret.SecretBox.NONCE_SIZE)
    ciphertext = nacl.secret.SecretBox(data_key).encrypt(plaintext, data_nonce).ciphertext

    ephemeral = nacl.public.PrivateKey.generate()
    keys = {}
    for user_id, box_pk in recipients.items():
        nonce = nacl.utils.random(nacl.public.Box.NONCE_SIZE)
        box = nacl.public.Box(ephemeral, nacl.public.PublicKey(box_pk))
        keys[str(user_id)] = {"nonce": b64e(nonce), "box": b64e(box.encrypt(data_key, nonce).ciphertext)}
    return {
        "v": 1,
        "eph_pk": b64e(bytes(ephemeral.public_key)),
        "nonce": b64e(data_nonce),
        "ciphertext": b64e(ciphertext),
        "keys": keys,
    }


def open_sealed(sealed: dict, user_id: int, box_sk: bytes) -> bytes:
    """Inverse de seal_for_recipients (utilisé par les tests ; le vrai lecteur est le navigateur)."""
    nacl = _nacl()
    entry = sealed["keys"][str(user_id)]
    box = nacl.public.Box(nacl.public.PrivateKey(box_sk), nacl.public.PublicKey(b64d(sealed["eph_pk"])))
    data_key = box.decrypt(b64d(entry["box"]), b64d(entry["nonce"]))
    return nacl.secret.SecretBox(data_key).decrypt(b64d(sealed["ciphertext"]), b64d(sealed["nonce"]))
