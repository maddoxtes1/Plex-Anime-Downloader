"""API d'authentification (JSON). Le mot de passe n'arrive jamais ici (D20)."""
from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request, session

from apps.server.core import auth
from apps.server.web.security import start_session
from apps.shared.log import get_logger
from apps.shared.ratelimit import RateLimiter

log = get_logger("auth")
bp = Blueprint("auth_api", __name__, url_prefix="/api/v1/auth")



def make_limiters() -> dict[str, RateLimiter]:
    # Limites généreuses par IP (beaucoup de gens partagent une IP de VPN), plus strictes par compte.
    return {
        "ip": RateLimiter(limit=60, window_seconds=300),
        "user": RateLimiter(limit=10, window_seconds=300),
        "setup": RateLimiter(limit=10, window_seconds=600),
    }


def _limiter(name: str) -> RateLimiter:
    return current_app.config["LIMITERS"][name]


def _error(key: str, status: int):
    return jsonify(error=key), status


def _json() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


@bp.post("/kdf")
def kdf():
    """Sel + paramètres Argon2 du compte (un faux sel stable si le compte n'existe pas)."""
    if not _limiter("ip").hit(f"kdf:{request.remote_addr}"):
        return _error("auth.rate_limited", 429)
    username = _json().get("username")
    if not isinstance(username, str) or not auth.USERNAME.match(username):
        return _error("auth.bad_username", 400)
    return jsonify(auth.kdf_info(current_app.config["DB"], username, current_app.secret_key))


@bp.post("/challenge")
def challenge():
    username = _json().get("username")
    if not isinstance(username, str) or not auth.USERNAME.match(username):
        return _error("auth.bad_username", 400)
    if not _limiter("ip").hit(f"ch:{request.remote_addr}") or not _limiter("user").hit(username.lower()):
        return _error("auth.rate_limited", 429)
    challenge_id, value = current_app.config["CHALLENGES"].create(username)
    return jsonify(challenge_id=challenge_id, challenge=value, host=request.host)


@bp.post("/login")
def login():
    try:
        user = auth.verify_login(current_app.config["DB"], current_app.config["CHALLENGES"], _json(), request.host)
    except auth.AuthError as exc:
        return _error(exc.key, exc.status)
    start_session(user)
    _limiter("user").reset(user["username"].lower())
    log.info("Connexion : %s", user["username"])
    return jsonify(ok=True, user_id=user["id"], username=user["username"])


@bp.post("/password")
def password():
    """Changer de mot de passe (connecté). Les clients des membres reçoivent le certificat de
    changement de clé : tout de suite s'ils sont en ligne, sinon à leur prochaine connexion."""
    from flask import g

    from apps.server.web.security import start_session
    user = g.get("user")
    if user is None:
        return _error("auth.required", 401)
    if not _limiter("user").hit(f"password:{user['id']}"):
        return _error("auth.rate_limited", 429)
    db = current_app.config["DB"]
    try:
        updated = auth.change_password(db, user, _json(), request.host)
    except auth.AuthError as exc:
        return _error(exc.key, exc.status)
    start_session(updated)                              # cette session continue, les autres sont fermées
    hub = current_app.config.get("HUB")
    if hub is not None:
        for row in db.all("SELECT client_id FROM client_members_public WHERE user_id = ?", (user["id"],)):
            if hub.is_online(row["client_id"]):
                hub.send(row["client_id"], "member_rekey", certs=auth.key_changes_for_client(db, row["client_id"]))
    return jsonify(ok=True)


@bp.post("/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@bp.post("/setup")
def setup():
    """Création du premier admin, protégée par le code de setup des logs. 404 ensuite."""
    db = current_app.config["DB"]
    setup_code = current_app.config.get("SETUP_CODE")
    if setup_code is None or auth.count_users(db) > 0:
        return _error("not_found", 404)
    if not _limiter("setup").hit(f"setup:{request.remote_addr}"):
        return _error("auth.rate_limited", 429)
    payload = _json()
    if not setup_code.check(payload.get("setup_code")):
        return _error("setup.bad_code", 403)
    try:
        new_user = auth.parse_registration(payload, request.host)
        with db.transaction():
            if auth.count_users(db) > 0:  # deux requêtes en même temps
                return _error("not_found", 404)
            user_id = auth.create_user(db, new_user, is_server_admin=True)
    except auth.AuthError as exc:
        return _error(exc.key, exc.status)
    current_app.config["SETUP_CODE"] = None
    start_session(auth.get_user(db, user_id))
    # Mode both : le premier admin devient propriétaire du client local.
    import threading
    from apps.server.core.clients import try_local_claim
    threading.Thread(target=try_local_claim, args=(db, current_app.config["HUB"]), daemon=True).start()
    return jsonify(ok=True, user_id=user_id), 201
