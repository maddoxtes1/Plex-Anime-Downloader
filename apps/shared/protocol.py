"""Protocole client <-> serveur par WebSocket (D10, system_client_server.md §8).

Chaque message est un objet JSON avec un champ `type`. Ce module ne fait que valider
la forme ; le sens de chaque message est géré par le serveur et le client.
"""
from __future__ import annotations

import json

PROTOCOL_VERSION = 2   # 2 : plan v3 (franchises / œuvres au lieu de séries / saisons)
MAX_MESSAGE_BYTES = 4 * 1024 * 1024  # 4 Mo (copies chiffrées avec la bibliothèque scannée, D55)
APP_VERSION = "2.0.0-dev"


class ProtocolError(ValueError):
    pass


# type -> champs obligatoires et leur type Python
_INT = int
_STR = str
_LIST = list
_DICT = dict
_BOOL = bool

SERVER_TO_CLIENT = {
    "hello": {"protocol": _INT, "server_name": _STR, "client_id": _INT, "claimed": _BOOL,
              "public_url": _STR},   # adresse à mettre dans le lien de réclamation ("" = inconnue)
    # Réclamation (D9/D20) : le serveur relaie la demande du navigateur ; c'est le CLIENT qui la
    # vérifie avec son secret (jamais envoyé au serveur) et qui décide.
    "claim_offer": {"request_id": _STR, "owner": _DICT, "proof": _STR},
    "local_claim": {"request_id": _STR, "owner": _DICT},   # mode both : premier admin, même conteneur
    "config": {"version": _INT, "config": _DICT},
    "job": {"episode": _DICT, "links": _LIST},      # D5 : liste de liens triés par note
    "action": {"request_id": _STR, "envelope": _DICT},   # action signée par un utilisateur (D19/D20)
    # Invitation acceptée (D50) : le CLIENT vérifie la signature faite avec la clé de l'invitation.
    "invite_accept": {"request_id": _STR, "member": _DICT, "invite_pk": _STR, "sig": _STR},
    "cancel": {"job_id": _INT},
    # Changement de mot de passe d'un membre : certificats « ancienne clé -> nouvelle » (signés par l'ancienne).
    "member_rekey": {"certs": _LIST},
    "revoked": {},
    "ping": {},
}

CLIENT_TO_SERVER = {
    "hello": {"protocol": _INT, "client_version": _STR, "platform": _STR, "active_jobs": _LIST},
    "claim_result": {"request_id": _STR, "ok": _BOOL, "error": _STR},
    "config_applied": {"version": _INT},
    "config_error": {"version": _INT, "error": _STR},
    "action_result": {"request_id": _STR, "ok": _BOOL, "error": _STR},   # + "info" facultatif
    "invite_result": {"request_id": _STR, "ok": _BOOL, "error": _STR},
    "job_status": {"job_id": _INT, "episode_id": _INT, "status": _STR, "step": _STR, "title": _STR},  # + "percent"
    "link_result": {"link_id": _INT, "ok": _BOOL},  # D29 : vote sur une URL (+ « reason » de mp4mdl, facultatif)
    "subscriptions": {"items": _LIST},              # D20 : franchises / œuvres suivies
    "member_list": {"version": _INT, "list": _DICT, "sig": _STR},
    "snapshot": {"version": _INT, "sealed": _DICT}, # copie chiffrée (D20)
    "logs": {"sealed": _DICT},                      # D30
    "pong": {},
}


def _validate(message: dict, table: dict) -> dict:
    if not isinstance(message, dict):
        raise ProtocolError("message.not_object")
    kind = message.get("type")
    if kind not in table:
        raise ProtocolError(f"message.unknown_type:{kind}")
    for field, expected in table[kind].items():
        value = message.get(field)
        # bool est une sous-classe de int : on refuse un bool là où on attend un int.
        if not isinstance(value, expected) or (expected is int and isinstance(value, bool)):
            raise ProtocolError(f"message.bad_field:{kind}.{field}")
    return message


def decode(raw: str | bytes, direction: str) -> dict:
    """direction = 'to_client' ou 'to_server'."""
    if len(raw) > MAX_MESSAGE_BYTES:
        raise ProtocolError("message.too_big")
    try:
        message = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise ProtocolError("message.bad_json") from exc
    table = SERVER_TO_CLIENT if direction == "to_client" else CLIENT_TO_SERVER
    return _validate(message, table)


def encode(kind: str, direction: str, **fields) -> str:
    table = SERVER_TO_CLIENT if direction == "to_client" else CLIENT_TO_SERVER
    message = _validate({"type": kind, **fields}, table)
    raw = json.dumps(message, separators=(",", ":"), ensure_ascii=False)
    if len(raw.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ProtocolError("message.too_big")
    return raw
