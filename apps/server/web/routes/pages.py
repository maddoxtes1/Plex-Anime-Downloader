"""Pages du site (D27). Phase 2 : accueil, setup, connexion, catalogue et admin vides."""
from __future__ import annotations

from urllib.parse import urlparse

from flask import Blueprint, abort, current_app, g, redirect, render_template, request, session, url_for

from apps.server.core import auth
from apps.server.core.db import get_setting
from apps.server.web.security import login_required

bp = Blueprint("pages", __name__)
THEMES = ("auto", "noir", "blanc")
JS_MESSAGE_PREFIXES = ("auth.", "setup.", "password.", "login.", "security.", "error.", "not_found")


def _safe_next(target: str | None) -> str:
    """Évite les redirections ouvertes : seulement un chemin local."""
    if not target:
        return url_for("pages.catalogue")
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc or not target.startswith("/") or target.startswith("//"):
        return url_for("pages.catalogue")
    return target


@bp.get("/")
def home():
    if g.user is not None:
        return redirect(url_for("pages.catalogue"))
    if current_app.config.get("SETUP_CODE") is not None:
        return redirect(url_for("pages.setup"))
    db = current_app.config["DB"]
    return render_template("home.html", registration_mode=get_setting(db, "registration_mode"))


@bp.get("/setup")
def setup():
    if current_app.config.get("SETUP_CODE") is None or auth.count_users(current_app.config["DB"]) > 0:
        abort(404)
    return render_template("setup.html", js_messages=JS_MESSAGE_PREFIXES)


@bp.get("/login")
def login():
    if g.user is not None:
        return redirect(_safe_next(request.args.get("next")))
    return render_template("login.html", next_url=_safe_next(request.args.get("next")),
                           js_messages=JS_MESSAGE_PREFIXES)


@bp.post("/logout")
def logout():
    session.clear()
    response = redirect(url_for("pages.home"))
    return response


@bp.get("/catalogue")
@login_required
def catalogue():
    return render_template("catalogue.html")


@bp.post("/web/theme")
def set_theme():
    theme = request.form.get("theme", "auto")
    if theme not in THEMES:
        theme = "auto"
    response = redirect(_safe_next(request.form.get("next") or request.referrer and urlparse(request.referrer).path))
    response.set_cookie("theme", theme, max_age=365 * 24 * 3600, samesite="Strict", httponly=False)
    return response
