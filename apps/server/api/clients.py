"""API des clients : jumelage (`POST /api/v1/pair`) et canal WebSocket (`/ws/client`)."""
from __future__ import annotations

import json

import threading
import time

from flask import Blueprint, current_app, jsonify, request

from apps.server.core import clients, jobs
from apps.server.core.db import get_setting
from apps.shared import protocol
from apps.shared.log import get_logger
from apps.shared.ratelimit import RateLimiter

log = get_logger("ws")
bp = Blueprint("clients_api", __name__)

PING_EVERY = 30
SILENCE_LIMIT = 90
_pair_limiter = RateLimiter(limit=20, window_seconds=600)


def _bearer() -> str | None:
    header = request.headers.get("Authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else None


@bp.post("/api/v1/pair")
def pair():
    if not _pair_limiter.hit(f"pair:{request.remote_addr}"):
        return jsonify(error="auth.rate_limited"), 429
    data = request.get_json(silent=True) or {}
    try:
        client_id, token = clients.pair(current_app.config["DB"], data.get("code"), data.get("name"),
                                        data.get("platform", ""), data.get("client_version", ""))
        clients.note_local_pairing(current_app.config["DB"], str(data.get("code")), client_id)
    except clients.ClientError as exc:
        return jsonify(error=exc.key), exc.status
    return jsonify(client_id=client_id, token=token, protocol=protocol.PROTOCOL_VERSION,
                   server_name=get_setting(current_app.config["DB"], "server_name"))


@bp.get("/api/v1/client/me")
def client_me():
    """Le client vérifie son token avant de se connecter (401 = révoqué / inconnu)."""
    client = clients.authenticate(current_app.config["DB"], _bearer())
    if client is None:
        return jsonify(error="auth.bad_token"), 401
    return jsonify(client_id=client["id"], name=client["name"], claimed=bool(client["claimed"]))


@bp.post("/api/v1/client/library/lookup")
def library_lookup():
    """D55 : le client a reconnu des animes de ses bibliothèques sur AniList ; il demande la série du
    catalogue de chaque ID (rien n'est gardé côté serveur)."""
    db = current_app.config["DB"]
    client = clients.authenticate(db, _bearer())
    if client is None:
        return jsonify(error="auth.bad_token"), 401
    ids = (request.get_json(silent=True) or {}).get("anilist_ids")
    if not isinstance(ids, list):
        return jsonify(error="bad_request"), 400
    return jsonify(found=jobs.library_lookup(db, ids))


@bp.post("/api/v1/client/library/episodes")
def library_episodes():
    """Répartition manuelle d'un dossier (page Approbation) : le client demande les épisodes des
    œuvres choisies (saisons, versions Kai…), par ID d'œuvre du catalogue."""
    from apps.server.core.client_meta import episodes_of_works
    db = current_app.config["DB"]
    client = clients.authenticate(db, _bearer())
    if client is None:
        return jsonify(error="auth.bad_token"), 401
    ids = (request.get_json(silent=True) or {}).get("media_ids")
    if not isinstance(ids, list):
        return jsonify(error="bad_request"), 400
    return jsonify(found=episodes_of_works(db, ids))


def check_ws_auth():
    """Avant la poignée de main WebSocket : 401 si le token est inconnu ou révoqué."""
    if request.path != "/ws/client":
        return None
    client = clients.authenticate(current_app.config["DB"], _bearer())
    if client is None:
        return jsonify(error="auth.bad_token"), 401
    request.environ["pad.client"] = client
    return None


def register_ws(app) -> None:
    from flask_sock import Sock
    sock = Sock(app)
    app.before_request(check_ws_auth)

    @sock.route("/ws/client")
    def client_socket(ws):
        db, hub = current_app.config["DB"], current_app.config["HUB"]
        client = request.environ["pad.client"]
        connection = hub.register(client["id"])
        last_seen = [time.monotonic()]
        log.info("Client #%s connecté (%s)", client["id"], client["name"])

        def sender():
            while not connection.closed.is_set():
                try:
                    raw = connection.outbox.get(timeout=PING_EVERY)
                except Exception:
                    raw = protocol.encode("ping", "to_client")
                if raw is None:
                    break
                try:
                    ws.send(raw)
                except Exception:
                    break
            connection.close()

        threading.Thread(target=sender, name=f"ws-send-{client['id']}", daemon=True).start()
        connection.send("hello", protocol=protocol.PROTOCOL_VERSION,
                        server_name=get_setting(db, "server_name") or "", client_id=client["id"],
                        claimed=bool(client["claimed"]),
                        public_url=current_app.config["ENV_CONFIG"].public_url or "")
        try:
            while not connection.closed.is_set():
                raw = ws.receive(timeout=5)
                if raw is None:
                    if time.monotonic() - last_seen[0] > SILENCE_LIMIT:
                        log.info("Client #%s silencieux, connexion fermée", client["id"])
                        break
                    continue
                last_seen[0] = time.monotonic()
                try:
                    message = protocol.decode(raw, "to_server")
                except protocol.ProtocolError as exc:
                    log.warning("Client #%s : message refusé (%s)", client["id"], exc)
                    continue
                handle_message(db, hub, client, message)
        except Exception as exc:  # connexion coupée
            log.info("Client #%s déconnecté (%s)", client["id"], type(exc).__name__)
        finally:
            hub.unregister(connection)
            clients.touch(db, client["id"])


def handle_message(db, hub, client, message: dict) -> None:
    kind = message["type"]
    if kind == "hello":
        if message["protocol"] != protocol.PROTOCOL_VERSION:
            log.warning("Client #%s : protocole %s incompatible", client["id"], message["protocol"])
            hub.disconnect(client["id"])
            return
        clients.touch(db, client["id"], message["client_version"], message["platform"])
        if not client["claimed"]:
            # Pas dans ce thread : la réponse du client arrive par cette même boucle de réception.
            threading.Thread(target=clients.try_local_claim, args=(db, hub), daemon=True).start()
        # Mots de passe changés pendant qu'il était hors ligne : nouvelles clés des membres (avant les actions).
        from apps.server.core.auth import key_changes_for_client
        certs = key_changes_for_client(db, client["id"])
        if certs:
            hub.send(client["id"], "member_rekey", certs=certs)
        # Actions gardées pendant que le client était hors ligne (D19) : livrées maintenant.
        threading.Thread(target=_deliver_pending, args=(db, hub, client["id"]), daemon=True).start()
    elif kind in ("claim_result", "action_result", "invite_result"):
        hub.answer(message)
    elif kind == "member_list":
        clients.set_members(db, client["id"], message["list"].get("members"))
    elif kind == "subscriptions":
        count = jobs.set_subscriptions(db, client["id"], message["items"])
        sent = jobs.send_jobs(db, hub, client["id"])
        log.info("Client #%s suit %d anime(s) ; %d épisode(s) prêt(s) envoyé(s)", client["id"], count, sent)
    elif kind == "link_result":
        reason = message.get("reason") if isinstance(message.get("reason"), str) else None
        jobs.record_link_result(db, client["id"], message["link_id"], message["ok"], reason)
    elif kind == "job_status":
        hub.job_status(client["id"], message)       # avec « percent » pendant un téléchargement
    elif kind == "snapshot":
        store_snapshot(db, client["id"], message["version"], message["sealed"])
    elif kind == "pong":
        pass


SNAPSHOT_KEYS = {"v", "eph_pk", "nonce", "ciphertext", "keys"}


def store_snapshot(db, client_id: int, version: int, sealed: dict) -> None:
    """Le serveur garde la copie telle quelle : il ne peut pas la lire (clé pour chaque membre)."""
    if set(sealed) != SNAPSHOT_KEYS or not isinstance(sealed.get("keys"), dict):
        log.warning("Client #%s : copie chiffrée mal formée, ignorée", client_id)
        return
    db.execute("INSERT INTO client_snapshots (client_id, version, blob, updated_at) VALUES (?, ?, ?, ?) "
               "ON CONFLICT(client_id) DO UPDATE SET version = excluded.version, blob = excluded.blob, "
               "updated_at = excluded.updated_at", (client_id, version, json.dumps(sealed), int(time.time())))


def _deliver_pending(db, hub, client_id: int) -> None:
    for envelope in jobs.take_pending(db, client_id):
        answer = hub.request(client_id, "action", envelope=envelope, timeout=20)
        log.info("Client #%s : action en attente « %s » livrée (%s)", client_id,
                 envelope.get("body", {}).get("action"), "ok" if answer and answer.get("ok") else
                 (answer or {}).get("error", "pas de réponse"))


@bp.post("/api/v1/clients/<int:client_id>/claim")
def claim(client_id: int):
    """Le navigateur demande à devenir propriétaire. Le serveur relaie au client, qui vérifie
    la preuve avec SON secret (le serveur ne le connaît pas) et décide."""
    from flask import g, session

    from apps.server.core import auth
    from apps.server.web.security import start_session

    db, hub = current_app.config["DB"], current_app.config["HUB"]
    if not _pair_limiter.hit(f"claim:{request.remote_addr}"):
        return jsonify(error="auth.rate_limited"), 429
    data = request.get_json(silent=True) or {}
    client = db.one("SELECT * FROM clients WHERE id = ? AND revoked = 0", (client_id,))
    if client is None:
        return jsonify(error="claim.unknown"), 404
    if client["claimed"]:
        return jsonify(error="claim.already"), 409
    if not hub.is_online(client_id):
        return jsonify(error="claim.offline"), 409
    proof = data.get("proof")
    if not isinstance(proof, str) or len(proof) != 128:
        return jsonify(error="claim.bad_proof"), 400

    new_user_id = None
    if data.get("mode") == "register":
        try:
            # `proof` = preuve de réclamation (HMAC) ; `proof_key` = preuve de possession de la clé.
            new_user = auth.parse_registration({**data, "proof": data.get("proof_key")}, request.host)
            new_user_id = auth.create_user(db, new_user)
        except auth.AuthError as exc:
            return jsonify(error=exc.key), exc.status
        user = auth.get_user(db, new_user_id)
    else:
        user = g.get("user")
        if user is None:
            return jsonify(error="auth.required"), 401

    answer = hub.request(client_id, "claim_offer", owner=clients.owner_payload(user), proof=proof)
    if not answer or not answer.get("ok"):
        if new_user_id is not None:
            db.execute("DELETE FROM users WHERE id = ?", (new_user_id,))   # compte créé pour rien : retiré
        return jsonify(error=(answer or {}).get("error") or "claim.no_answer"), 403
    clients.set_owner(db, client_id, user["id"])
    if new_user_id is not None:
        session.clear()
        start_session(user)
    log.info("Client #%s réclamé par %s", client_id, user["username"])
    return jsonify(ok=True, client_id=client_id)


@bp.post("/api/v1/clients/<int:client_id>/action")
def client_action(client_id: int):
    """Action signée dans le navigateur (D19/D20). Le serveur relaie ; le CLIENT vérifie la signature
    et les permissions. Client hors ligne : l'action est gardée et livrée à sa reconnexion."""
    from flask import g
    db, hub = current_app.config["DB"], current_app.config["HUB"]
    user = g.get("user")
    if user is None:
        return jsonify(error="auth.required"), 401
    if not jobs.is_member(db, client_id, user["id"]):
        return jsonify(error="action.not_member"), 403
    envelope = (request.get_json(silent=True) or {}).get("envelope")
    body = envelope.get("body") if isinstance(envelope, dict) else None
    if not isinstance(body, dict) or body.get("user_id") != user["id"] or body.get("client_id") != client_id:
        return jsonify(error="action.malformed"), 400
    if not hub.is_online(client_id):
        jobs.keep_pending(db, client_id, user["id"], envelope)
        return jsonify(ok=True, pending=True), 202
    answer = hub.request(client_id, "action", envelope=envelope, timeout=20)
    if answer is None:
        jobs.keep_pending(db, client_id, user["id"], envelope)
        return jsonify(ok=True, pending=True), 202
    if not answer.get("ok"):
        return jsonify(error=answer.get("error") or "action.refused"), 403
    return jsonify(ok=True, info=answer.get("info") or "")


@bp.post("/api/v1/clients/<int:client_id>/invite")
def accept_invite(client_id: int):
    """Rejoindre un client par invitation (D50). Le navigateur signe avec la clé tirée du secret de
    l'invitation (après « # », jamais envoyé) ; le CLIENT vérifie cette signature et décide."""
    from flask import g, session

    from apps.server.core import auth
    from apps.server.core.db import get_setting
    from apps.server.web.security import start_session

    db, hub = current_app.config["DB"], current_app.config["HUB"]
    if not _pair_limiter.hit(f"invite:{request.remote_addr}"):
        return jsonify(error="auth.rate_limited"), 429
    if get_setting(db, "registration_mode") == "closed":
        return jsonify(error="invite.closed"), 403
    data = request.get_json(silent=True) or {}
    client = db.one("SELECT * FROM clients WHERE id = ? AND revoked = 0", (client_id,))
    if client is None:
        return jsonify(error="invite.unknown"), 404
    if not hub.is_online(client_id):
        return jsonify(error="invite.offline"), 409
    invite_pk, sig = data.get("invite_pk"), data.get("sig")
    if not isinstance(invite_pk, str) or not isinstance(sig, str):
        return jsonify(error="invite.bad_data"), 400

    new_user_id = None
    if data.get("mode") == "register":
        try:
            new_user = auth.parse_registration({**data, "proof": data.get("proof_key")}, request.host)
            new_user_id = auth.create_user(db, new_user)
        except auth.AuthError as exc:
            return jsonify(error=exc.key), exc.status
        user = auth.get_user(db, new_user_id)
    else:
        user = g.get("user")
        if user is None:
            return jsonify(error="auth.required"), 401

    answer = hub.request(client_id, "invite_accept", member=clients.owner_payload(user), invite_pk=invite_pk, sig=sig)
    if not answer or not answer.get("ok"):
        if new_user_id is not None:
            db.execute("DELETE FROM users WHERE id = ?", (new_user_id,))   # compte créé pour rien : retiré
        return jsonify(error=(answer or {}).get("error") or "invite.no_answer"), 403
    db.execute("INSERT OR IGNORE INTO client_members_public (client_id, user_id) VALUES (?, ?)", (client_id, user["id"]))
    if new_user_id is not None:
        session.clear()
        start_session(user)
    log.info("%s a rejoint le client #%s par invitation", user["username"], client_id)
    return jsonify(ok=True, client_id=client_id, user_id=user["id"])


@bp.get("/api/v1/clients/<int:client_id>/snapshot")
def client_snapshot(client_id: int):
    """Copie chiffrée de l'état du client ; seul le navigateur d'un membre peut l'ouvrir."""
    from flask import g
    db, hub = current_app.config["DB"], current_app.config["HUB"]
    if g.get("user") is None or not jobs.is_member(db, client_id, g.user["id"]):
        return jsonify(error="action.not_member"), 403
    row = db.one("SELECT version, blob, updated_at FROM client_snapshots WHERE client_id = ?", (client_id,))
    if row is None:
        return jsonify(online=hub.is_online(client_id), snapshot=None)
    return jsonify(online=hub.is_online(client_id), version=row["version"], updated_at=row["updated_at"],
                   snapshot=json.loads(row["blob"]))


@bp.get("/api/v1/clients/<int:client_id>/jobs")
def client_jobs(client_id: int):
    """Derniers états de téléchargement (en mémoire, envoyés par le client)."""
    from flask import g
    db, hub = current_app.config["DB"], current_app.config["HUB"]
    if g.get("user") is None or not jobs.is_member(db, client_id, g.user["id"]):
        return jsonify(error="action.not_member"), 403
    return jsonify(online=hub.is_online(client_id), jobs=hub.jobs(client_id))
