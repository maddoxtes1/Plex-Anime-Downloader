"""Sécurité du site : même origine, sessions, en-têtes (CSP), accès admin."""
from __future__ import annotations

from functools import wraps
from urllib.parse import urlparse

from flask import Flask, abort, current_app, g, jsonify, redirect, request, session, url_for

from apps.server.core.auth import get_user

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

CSP = (
    "default-src 'self'; "
    "script-src 'self' 'wasm-unsafe-eval'; "      # Argon2 en WebAssembly
    "style-src 'self'; "
    "img-src 'self' https: data:; "               # affiches des animes
    "connect-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


def _same_origin() -> bool:
    """CSRF : une requête qui modifie quelque chose doit venir de notre propre site.

    Origin (ou Referer) doit correspondre à l'hôte. Sans les deux, on exige un en-tête
    que seul notre JS envoie (HX-Request / X-Requested-With) : un autre site ne peut pas
    en ajouter sans passer par CORS, que nous n'autorisons pas.
    """
    source = request.headers.get("Origin") or request.headers.get("Referer")
    if source:
        return urlparse(source).netloc == request.host
    return bool(request.headers.get("HX-Request") or request.headers.get("X-Requested-With"))


# Pages permises avant d'avoir lu l'avertissement des nouveaux comptes.
NOTICE_FREE = {"pages.welcome", "pages.welcome_accept", "pages.logout", "static"}


def init_security(app: Flask) -> None:
    @app.before_request
    def _load_user_and_check_origin():
        g.user = None
        user_id = session.get("user_id")
        if user_id is not None:
            user = get_user(current_app.config["DB"], user_id)
            # Un changement de clé ou un bannissement invalide les sessions existantes.
            if user is None or user["banned"] or session.get("key_ts") != (user["key_changed_at"] or 0):
                session.clear()
            else:
                g.user = user
                # Nouveau compte : l'avertissement d'abord (une seule fois), quel que soit le chemin
                # (inscription, invitation, réclamation d'un client, premier admin).
                if (not user["notice_accepted_at"] and request.method == "GET" and not request.headers.get("HX-Request")
                        and request.endpoint not in NOTICE_FREE and not request.path.startswith(("/api/", "/static/"))):
                    return redirect(url_for("pages.welcome"))
        # Toutes les routes qui modifient quelque chose (le WebSocket du client est un GET).
        # /api/v1/pair et /api/v1/client/… : appelés par le client (jeton « Bearer », pas un navigateur,
        # pas de cookie) -> pas de CSRF possible.
        machine = request.path == "/api/v1/pair" or request.path.startswith("/api/v1/client/")
        if request.method in UNSAFE_METHODS and not machine:
            if not _same_origin():
                return jsonify(error="security.cross_origin"), 403
        return None

    @app.after_request
    def _headers(response):
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if request.path.startswith("/api/") or g.get("user") is not None:
            response.headers.setdefault("Cache-Control", "no-store")
        return response


def start_session(user) -> None:
    session.clear()
    session.permanent = True
    session["user_id"] = user["id"]
    session["key_ts"] = user["key_changed_at"] or 0


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if g.get("user") is None:
            if request.path.startswith("/api/"):
                return jsonify(error="auth.required"), 401
            return redirect(url_for("pages.login", next=request.path))
        return view(*args, **kwargs)
    return wrapper


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapper(*args, **kwargs):
        if not g.user["is_server_admin"]:
            abort(403)
        return view(*args, **kwargs)
    return wrapper
