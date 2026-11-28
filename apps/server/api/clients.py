"""API des clients : jumelage (`POST /api/v1/pair`) et canal WebSocket (`/ws/client`)."""
from __future__ import annotations

import threading
import time

from flask import Blueprint, current_app, jsonify, request

from apps.server.core import clients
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
    elif kind == "claim_result":
        hub.answer(message)
    elif kind == "pong":
        pass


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
