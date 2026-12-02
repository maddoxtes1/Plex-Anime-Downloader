"""Clients côté serveur (D9) : liens de client, jumelage, tokens d'appareil.

Le serveur ne garde que ce qu'il faut pour router : nom, token (haché), état. Le propriétaire et
les permissions vivent sur le client (D19) ; le serveur en garde une copie pour l'affichage.
"""
from __future__ import annotations

import re
import time

from apps.shared import crypto
from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("clients")

LINK_TTL = 10 * 60
NAME = re.compile(r"^[\w .\-'()]{1,60}$", re.U)


class ClientError(Exception):
    def __init__(self, key: str, status: int = 400):
        super().__init__(key)
        self.key = key
        self.status = status


def create_link(db: Database, created_by: int | None, ttl: int = LINK_TTL) -> str:
    """Code à usage unique (10 min). Retourne le code en clair (seul son hash est gardé)."""
    code = crypto.new_code(3)
    db.execute("INSERT INTO client_links (code_hash, created_by, expires_at) VALUES (?, ?, ?)",
               (crypto.hash_token(code), created_by, int(time.time()) + ttl))
    return code


def active_links(db: Database):
    return db.all("SELECT l.*, u.username FROM client_links l LEFT JOIN users u ON u.id = l.created_by "
                  "WHERE l.used_at IS NULL AND l.expires_at > ? ORDER BY l.expires_at DESC", (int(time.time()),))


def pair(db: Database, code: str, name: str, platform: str, client_version: str) -> tuple[int, str]:
    """Échange un code de lien contre un token d'appareil. Retourne (client_id, token)."""
    if not isinstance(code, str) or not code.strip():
        raise ClientError("pair.bad_code", 403)
    name = (name or "").strip()[:60] or "Client"
    if not NAME.match(name):
        name = "Client"
    now = int(time.time())
    code = code.strip().upper()
    with db.transaction():
        if not is_public_code(db, code):
            link = db.one("SELECT * FROM client_links WHERE code_hash = ?", (crypto.hash_token(code),))
            if link is None or link["used_at"] is not None or link["expires_at"] <= now:
                raise ClientError("pair.bad_code", 403)
            db.execute("UPDATE client_links SET used_at = ? WHERE code_hash = ?", (now, link["code_hash"]))
        token = crypto.new_token(32)
        client_id = db.execute(
            "INSERT INTO clients (token_hash, name, platform, client_version, created_at, last_seen) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (crypto.hash_token(token), name, str(platform)[:60], str(client_version)[:30], now, now)).lastrowid
    log.info("Client jumelé : %s (#%s)", name, client_id)
    return client_id, token


# --- Lien fixe du mode public (D41) ----------------------------------------------------------------

def public_code(db: Database, rotate: bool = False) -> str:
    """Code permanent et réutilisable du mode « public ». Créé au premier besoin ; `rotate` en
    tire un nouveau (l'ancien ne marche plus). Gardé en clair : il est affiché à tout le monde."""
    from apps.server.core.db import get_setting, set_setting
    code = get_setting(db, "public_link_code")
    if rotate or not code:
        code = crypto.new_code(3)
        set_setting(db, "public_link_code", code)
    return code


def is_public_code(db: Database, code: str) -> bool:
    from apps.server.core.db import get_setting
    stored = get_setting(db, "public_link_code")
    return (get_setting(db, "registration_mode") == "public" and bool(stored)
            and crypto.tokens_equal(crypto.hash_token(stored), crypto.hash_token(code)))


def authenticate(db: Database, token: str | None):
    """Client correspondant au token, ou None (inconnu / révoqué)."""
    if not token:
        return None
    row = db.one("SELECT * FROM clients WHERE token_hash = ?", (crypto.hash_token(token),))
    if row is None or row["revoked"]:
        return None
    return row


def touch(db: Database, client_id: int, version: str | None = None, platform: str | None = None) -> None:
    db.execute("UPDATE clients SET last_seen = ?, client_version = COALESCE(?, client_version), "
               "platform = COALESCE(?, platform) WHERE id = ?", (int(time.time()), version, platform, client_id))


def set_owner(db: Database, client_id: int, user_id: int) -> None:
    """Le client a accepté la réclamation : copie pour l'affichage (l'autorité reste sur le client)."""
    with db.transaction():
        db.execute("UPDATE clients SET claimed = 1, owner_id = ? WHERE id = ?", (user_id, client_id))
        db.execute("INSERT OR IGNORE INTO client_members_public (client_id, user_id) VALUES (?, ?)", (client_id, user_id))


def set_members(db: Database, client_id: int, members) -> None:
    """Copie de la liste des membres envoyée par le client (D50) : sert à « Mes clients » et à savoir
    à qui montrer le client. Jamais d'autorité : les permissions restent sur le client."""
    if not isinstance(members, list):
        return
    ids = {m["user_id"] for m in members[:500] if isinstance(m, dict) and isinstance(m.get("user_id"), int)}
    if not ids:
        return                     # client pas encore réclamé : on ne vide pas la liste
    owner = next((m["user_id"] for m in members[:500] if isinstance(m, dict) and m.get("role") == "owner"
                  and m.get("user_id") in ids), None)
    with db.transaction():
        if owner is not None and db.one("SELECT 1 FROM users WHERE id = ?", (owner,)):
            db.execute("UPDATE clients SET owner_id = ? WHERE id = ?", (owner, client_id))
        # Les membres partis sont retirés ; ceux qui restent gardent leur nom perso et « retiré de ma liste ».
        db.execute(f"DELETE FROM client_members_public WHERE client_id = ? AND user_id NOT IN ({','.join('?' * len(ids))})",
                   (client_id, *ids))
        for user_id in ids:
            if db.one("SELECT 1 FROM users WHERE id = ?", (user_id,)):
                db.execute("INSERT OR IGNORE INTO client_members_public (client_id, user_id) VALUES (?, ?)",
                           (client_id, user_id))


def revoke(db: Database, client_id: int) -> None:
    db.execute("UPDATE clients SET revoked = 1 WHERE id = ?", (client_id,))


def for_user(db: Database, user_id: int):
    """Mes clients : `name` = mon nom à moi s'il y en a un (`real_name` = le nom du client).
    `can_delete` : propriétaire, ou admin du serveur si le propriétaire n'est pas encore connu."""
    # Colonnes nommées (pas c.*) : sinon `name` serait en double et sqlite3.Row rendrait le premier.
    return db.all("SELECT c.id, c.platform, c.client_version, c.claimed, c.revoked, c.created_at, c.last_seen, "
                  "c.owner_id, COALESCE(NULLIF(m.alias, ''), c.name) AS name, c.name AS real_name, m.alias, "
                  "(c.owner_id = ?) AS is_owner, (c.owner_id = ? OR (c.owner_id IS NULL AND "
                  "(SELECT is_server_admin FROM users WHERE id = ?) = 1)) AS can_delete "
                  "FROM clients c JOIN client_members_public m ON m.client_id = c.id "
                  "WHERE m.user_id = ? AND c.revoked = 0 AND m.hidden = 0 "
                  "ORDER BY COALESCE(NULLIF(m.alias, ''), c.name) COLLATE NOCASE", (user_id, user_id, user_id, user_id))


def rename_for(db: Database, client_id: int, user_id: int, alias: str) -> bool:
    """Mon nom pour ce client (vide = son vrai nom). Les autres membres ne le voient pas."""
    alias = " ".join((alias or "").split())[:40] or None
    return db.execute("UPDATE client_members_public SET alias = ? WHERE client_id = ? AND user_id = ?",
                      (alias, client_id, user_id)).rowcount > 0


def remove_for(db: Database, client_id: int, user_id: int) -> str | None:
    """Supprimer un client de ma liste. Propriétaire : le client est révoqué (comme dans l'admin).
    Simple membre : il est seulement retiré de ma liste. Retourne « revoked », « hidden » ou None."""
    row = db.one("SELECT c.owner_id, (SELECT is_server_admin FROM users WHERE id = ?) AS admin FROM clients c "
                 "JOIN client_members_public m ON m.client_id = c.id WHERE c.id = ? AND m.user_id = ? AND c.revoked = 0",
                 (user_id, client_id, user_id))
    if row is None:
        return None
    if row["owner_id"] == user_id or (row["owner_id"] is None and row["admin"]):
        revoke(db, client_id)
        return "revoked"
    db.execute("UPDATE client_members_public SET hidden = 1 WHERE client_id = ? AND user_id = ?", (client_id, user_id))
    return "hidden"


def all_clients(db: Database):
    return db.all(
        "SELECT c.*, (SELECT GROUP_CONCAT(u.username, ', ') FROM client_members_public m JOIN users u ON u.id = m.user_id "
        "WHERE m.client_id = c.id) AS members FROM clients c ORDER BY c.revoked, c.created_at DESC")


def purge_unclaimed(db: Database, ttl_days: int) -> int:
    """Clients jamais réclamés après N jours : supprimés (réglage admin)."""
    return db.execute("DELETE FROM clients WHERE claimed = 0 AND created_at < ?",
                      (int(time.time()) - ttl_days * 86400,)).rowcount


def claim_message(client_id: int, username: str, sign_pk: str, box_pk: str) -> bytes:
    """Ce que le navigateur authentifie avec le secret de réclamation (HMAC-SHA512, D20).
    Le client recalcule la même chose avec son secret ; le serveur ne connaît pas le secret.
    Seulement ce que le navigateur retrouve depuis le mot de passe (pas la clé de récupération)."""
    return crypto.canonical_json({"purpose": "pad.claim", "client_id": client_id, "username": username,
                                  "sign_pk": sign_pk, "box_pk": box_pk})


# --- Mode both : client local du même conteneur (D17) --------------------------------------------

def owner_payload(user) -> dict:
    return {"user_id": user["id"], "username": user["username"], "sign_pk": crypto.b64e(user["sign_pk"]),
            "box_pk": crypto.b64e(user["box_pk"]), "recovery_pk": crypto.b64e(user["recovery_pk"])}


def prepare_local_link(db: Database, data_dir) -> None:
    """Dépose un lien à usage unique pour le client local, s'il n'est pas encore jumelé."""
    import os
    from apps.server.core.db import get_setting, set_setting
    if get_setting(db, "local_client_id"):
        return
    path = data_dir / "local_link"
    code = create_link(db, None, ttl=10 * 365 * 86400)
    set_setting(db, "local_link_hash", crypto.hash_token(code).hex())
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(code)


def note_local_pairing(db: Database, code: str, client_id: int) -> None:
    from apps.server.core.db import get_setting, set_setting
    if get_setting(db, "local_link_hash") == crypto.hash_token(code.strip().upper()).hex():
        set_setting(db, "local_client_id", str(client_id))
        db.execute("UPDATE clients SET name = 'Client local' WHERE id = ?", (client_id,))


def try_local_claim(db: Database, hub) -> bool:
    """Le premier admin devient propriétaire du client local (mode both), sans aucun geste."""
    from apps.server.core.db import get_setting
    local = get_setting(db, "local_client_id")
    if not local:
        return False
    client = db.one("SELECT * FROM clients WHERE id = ?", (int(local),))
    admin = db.one("SELECT * FROM users WHERE is_server_admin = 1 ORDER BY id LIMIT 1")
    if client is None or client["claimed"] or admin is None or not hub.is_online(client["id"]):
        return False
    answer = hub.request(client["id"], "local_claim", owner=owner_payload(admin))
    if answer and answer.get("ok"):
        set_owner(db, client["id"], admin["id"])
        log.info("Client local réclamé par l'admin %s.", admin["username"])
        return True
    return False
