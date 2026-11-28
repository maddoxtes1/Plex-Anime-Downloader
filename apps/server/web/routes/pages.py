"""Pages du site (D27). Phase 2 : accueil, setup, connexion, catalogue et admin vides."""
from __future__ import annotations

import time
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
    mode = get_setting(db, "registration_mode")
    link = None
    if mode == "public":
        from apps.server.core.clients import public_code
        env = current_app.config["ENV_CONFIG"]
        link = f"{env.public_url or request.host_url.rstrip('/')}/link/{public_code(db)}"
    return render_template("home.html", registration_mode=mode, public_link=link)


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


PAGE_SIZE = 48


@bp.get("/catalogue")
@login_required
def catalogue():
    from apps.server.core.catalog import search_series
    query = (request.args.get("q") or "").strip()[:100]
    page = max(request.args.get("page", 1, type=int) or 1, 1)
    rows, total = search_series(current_app.config["DB"], query, PAGE_SIZE, (page - 1) * PAGE_SIZE)
    context = {"series": rows, "total": total, "query": query, "page": page,
               "pages": max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)}
    # HTMX (recherche ou pagination) : seulement la grille.
    if request.headers.get("HX-Request") and request.headers.get("HX-Target") == "catalogue-results":
        return render_template("_catalogue_results.html", **context)
    from apps.server.core.catalog import planning_week
    today = time.localtime().tm_wday
    week = planning_week(current_app.config["DB"])
    return render_template("catalogue.html", today=today, today_items=week[today], **context)


@bp.get("/planning")
@login_required
def planning():
    from apps.server.core.catalog import WEEKDAYS, planning_week
    week = planning_week(current_app.config["DB"])
    order = list(range(8))
    return render_template("planning.html", week=week, days=order, weekdays=WEEKDAYS,
                           today=time.localtime().tm_wday)


def _episode_context(detail: dict, season_id: int | None, lang: str | None) -> dict:
    """Saison et langue choisies (par défaut : la première saison, sa première langue)."""
    from apps.server.core.catalog import episodes_for
    seasons = detail["seasons"]
    current = next((s for s in seasons if s["season"]["id"] == season_id), seasons[0] if seasons else None)
    if current is None:
        return {"current": None, "lang": None, "episodes": []}
    langs = [l["lang"] for l in current["langs"]]
    lang = lang if lang in langs else (langs[0] if langs else None)
    episodes = episodes_for(current_app.config["DB"], current["season"]["id"], lang) if lang else []
    return {"current": current, "lang": lang, "episodes": episodes}


@bp.get("/anime/<int:series_id>")
@login_required
def anime(series_id: int):
    from apps.server.core.catalog import series_detail
    # Seulement ce qui est associé à AniList (D37). Le reste se vérifie dans l'admin
    # (Indexation AniList, édition de la série).
    detail = series_detail(current_app.config["DB"], series_id)
    if detail is None or detail["series"]["anilist_id"] is None or not detail["seasons"]:   # D38
        abort(404)
    context = _episode_context(detail, request.args.get("season", type=int), request.args.get("lang"))
    return render_template("anime.html", **detail, **context)


@bp.get("/anime/<int:series_id>/episodes")
@login_required
def anime_episodes(series_id: int):
    """Fragment HTMX : sélecteurs saison / langue + rangée d'épisodes."""
    from apps.server.core.catalog import series_detail
    detail = series_detail(current_app.config["DB"], series_id)
    if detail is None or detail["series"]["anilist_id"] is None or not detail["seasons"]:   # D38
        abort(404)
    context = _episode_context(detail, request.args.get("season", type=int), request.args.get("lang"))
    return render_template("_anime_episodes.html", **detail, **context)


@bp.get("/claim/<int:client_id>")
def claim(client_id: int):
    """Réclamer un client : le secret est après « # » dans l'URL (jamais envoyé au serveur)."""
    db = current_app.config["DB"]
    client = db.one("SELECT id, name, claimed, revoked FROM clients WHERE id = ?", (client_id,))
    if client is None or client["revoked"]:
        abort(404)
    online = current_app.config["HUB"].is_online(client_id)
    return render_template("claim.html", client=client, online=online,
                           js_messages=JS_MESSAGE_PREFIXES + ("claim.",))


@bp.get("/clients")
@login_required
def my_clients():
    from apps.server.core.clients import for_user
    db, hub = current_app.config["DB"], current_app.config["HUB"]
    return render_template("clients.html", clients=for_user(db, g.user["id"]), online=hub.online_ids())


@bp.post("/web/theme")
def set_theme():
    theme = request.form.get("theme", "auto")
    if theme not in THEMES:
        theme = "auto"
    response = redirect(_safe_next(request.form.get("next") or request.referrer and urlparse(request.referrer).path))
    response.set_cookie("theme", theme, max_age=365 * 24 * 3600, samesite="Strict", httponly=False)
    return response
