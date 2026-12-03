"""Pages d'administration du serveur (D27). Phase 3 : vue d'ensemble, sorties, réglages."""
from __future__ import annotations

import re

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from apps.server.core import egress as eg
from apps.server.core import proxies as px
from apps.server.core.db import get_setting, set_setting
from apps.server.web.security import admin_required

bp = Blueprint("admin", __name__, url_prefix="/admin")

REGISTRATION_MODES = ("invite", "public", "closed")
RECOGNIZE_PAGE = 50                 # animes par page dans la liste d'indexation


def _db():
    return current_app.config["DB"]


def _ram_threshold() -> int:
    try:
        return int(get_setting(_db(), "ram_warning_threshold", "3"))
    except ValueError:
        return 3


def egress_context() -> dict:
    db = _db()
    egresses = eg.list_egresses(db)
    return {
        "egresses": egresses,
        "ram_mb": eg.ram_estimate_mb(len(egresses)),
        "ram_threshold": _ram_threshold(),
        "usable_count": len(eg.usable_egresses(db)),
        "proxies": px.list_proxies(db),
    }


def scrapers_paused() -> bool:
    """D11 : sans sortie Flaresolverr utilisable, les scrapers sont en pause."""
    return len(eg.usable_egresses(_db())) == 0


@bp.get("/", strict_slashes=False)
@admin_required
def index():
    """Vue d'ensemble : santé, chiffres clés, lecteurs, choses à faire, activité (en cache 30 s)."""
    from apps.server.core import admin_stats
    env = current_app.config["ENV_CONFIG"]
    data = admin_stats.overview(_db(), current_app.config.get("HUB"), env.server_db_path)
    return render_template("admin/index.html", **data, **egress_context())


@bp.get("/players")
@admin_required
def players():
    """Liens de lecteur : par lecteur (bons, morts, 24 h), file de résolution, erreurs."""
    from apps.server.core import admin_stats
    return render_template("admin/players.html", **admin_stats.links_page(_db()), **egress_context())


@bp.get("/planning")
@admin_required
def planning():
    from apps.server.core import admin_stats
    return render_template("admin/planning.html", **admin_stats.planning_page(_db()), **egress_context())


@bp.get("/users")
@admin_required
def users():
    db = _db()
    rows = db.all("SELECT u.id, u.username, u.is_server_admin, u.banned, u.created_at, "
                  "(SELECT COUNT(*) FROM client_members_public m WHERE m.user_id = u.id) AS clients "
                  "FROM users u ORDER BY u.is_server_admin DESC, u.username COLLATE NOCASE")
    return render_template("admin/users.html", users=rows, **egress_context())


@bp.post("/users/<int:user_id>/ban")
@admin_required
def users_ban(user_id: int):
    """Bloquer / débloquer un compte (pas le sien). Un compte bloqué perd ses sessions."""
    from flask import g
    db = _db()
    if user_id != g.user["id"] and db.one("SELECT 1 FROM users WHERE id = ?", (user_id,)):
        db.execute("UPDATE users SET banned = 1 - banned WHERE id = ?", (user_id,))
        flash("users.updated")
    return redirect(url_for("admin.users"))


@bp.get("/logs")
@admin_required
def logs():
    from apps.server.core import admin_stats
    level = request.args.get("level", "warning")
    levels = {"all": ("INFO", "WARNING", "ERROR"), "warning": ("WARNING", "ERROR"), "error": ("ERROR",)}
    level = level if level in levels else "warning"
    query = (request.args.get("q") or "").strip()[:100]
    return render_template("admin/logs.html", lines=admin_stats.log_lines(levels[level], 400, query),
                           level=level, query=query, **egress_context())


@bp.get("/egresses")
@admin_required
def egresses():
    return render_template("admin/egresses.html", **egress_context())


@bp.get("/egresses/list")
@admin_required
def egresses_list():
    return render_template("admin/_egress_list.html", **egress_context())


@bp.post("/egresses")
@admin_required
def egresses_add():
    error = None
    try:
        new_id = eg.add_egress(_db(), request.form.get("name"), request.form.get("url"))
    except eg.EgressError as exc:
        error = exc.key
    else:
        monitor = current_app.config.get("EGRESS_MONITOR")
        if monitor is not None:
            monitor.check_now()
        current_app.logger.info("Sortie ajoutée : %s", new_id)
    # Toujours 200 : HTMX n'insère pas les réponses 4xx, l'erreur est affichée dans le formulaire.
    # Le formulaire remplace le formulaire ; la liste est mise à jour à côté (hx-swap-oob).
    context = egress_context()
    form = render_template("admin/_egress_form.html", form_error=error,
                           form_values=request.form if error else None)
    listing = render_template("admin/_egress_list.html", oob=True, **context)
    return form + listing


@bp.post("/egresses/<int:egress_id>/test")
@admin_required
def egresses_test(egress_id: int):
    db = _db()
    row = db.one("SELECT * FROM egresses WHERE id = ?", (egress_id,))
    result = None
    if row is not None:
        # Un test manuel lève la pause : l'admin veut savoir si ça remarche.
        row = db.one("SELECT * FROM egresses WHERE id = ?", (egress_id,))
        result = eg.check_egress(db, row, get_setting(db, "ip_check_url", eg.DEFAULT_IP_CHECK_URL),
                                 client_factory=current_app.config.get("FLARESOLVERR_CLIENT", eg.FlaresolverrClient))
    return render_template("admin/_egress_list.html", tested_id=egress_id, test_result=result, **egress_context())


@bp.post("/egresses/<int:egress_id>/delete")
@admin_required
def egresses_delete(egress_id: int):
    eg.delete_egress(_db(), egress_id)
    return render_template("admin/_egress_list.html", **egress_context())


@bp.get("/proxies/list")
@admin_required
def proxies_list():
    return render_template("admin/_proxy_list.html", **egress_context())


@bp.post("/proxies")
@admin_required
def proxies_add():
    error = None
    try:
        px.add_proxy(_db(), request.form.get("name"), request.form.get("url"))
    except eg.EgressError as exc:
        error = exc.key
    else:
        monitor = current_app.config.get("EGRESS_MONITOR")
        if monitor is not None:
            monitor.check_now()
    form = render_template("admin/_proxy_form.html", form_error=error, form_values=request.form if error else None)
    return form + render_template("admin/_proxy_list.html", oob=True, **egress_context())


@bp.post("/proxies/<int:proxy_id>/test")
@admin_required
def proxies_test(proxy_id: int):
    db = _db()
    result = None
    if db.one("SELECT 1 FROM proxies WHERE id = ?", (proxy_id,)):
        row = db.one("SELECT * FROM proxies WHERE id = ?", (proxy_id,))
        result = px.check_proxy(db, row, get_setting(db, "ip_check_url", eg.DEFAULT_IP_CHECK_URL),
                                ip_lookup=current_app.config.get("PROXY_IP_LOOKUP", px.public_ip))
    return render_template("admin/_proxy_list.html", tested_id=proxy_id, test_result=result, **egress_context())


@bp.post("/proxies/<int:proxy_id>/delete")
@admin_required
def proxies_delete(proxy_id: int):
    px.delete_proxy(_db(), proxy_id)
    return render_template("admin/_proxy_list.html", **egress_context())


@bp.route("/settings", methods=["GET", "POST"])
@admin_required
def settings():
    db = _db()
    errors = {}
    if request.method == "POST":
        name = (request.form.get("server_name") or "").strip()
        mode = request.form.get("registration_mode")
        ttl = request.form.get("unclaimed_client_ttl_days", "")
        ram = request.form.get("ram_warning_threshold", "")
        if not 1 <= len(name) <= 60:
            errors["server_name"] = "settings.bad_server_name"
        if mode not in REGISTRATION_MODES:
            errors["registration_mode"] = "settings.bad_mode"
        if not ttl.isdigit() or not 1 <= int(ttl) <= 365:
            errors["unclaimed_client_ttl_days"] = "settings.bad_number"
        if not ram.isdigit() or not 1 <= int(ram) <= 50:
            errors["ram_warning_threshold"] = "settings.bad_number"
        if not errors:
            for key, value in (("server_name", name), ("registration_mode", mode),
                               ("unclaimed_client_ttl_days", ttl), ("ram_warning_threshold", ram)):
                set_setting(db, key, value)
            flash("settings.saved")
            return redirect(url_for("admin.settings"))
    values = request.form if request.method == "POST" else {
        key: get_setting(db, key, "") for key in
        ("server_name", "registration_mode", "unclaimed_client_ttl_days", "ram_warning_threshold")
    }
    return render_template("admin/settings.html", values=values, errors=errors,
                           modes=REGISTRATION_MODES), (400 if errors else 200)


def _crawlers_data():
    from apps.server.core.catalog import crawler_cursor
    db = _db()
    rows = db.all("SELECT c.*, s.name AS source_name FROM crawlers c JOIN sources s ON s.id = c.source_id "
                  "ORDER BY s.name, c.kind, c.id")
    from apps.server.core import links, resolve
    items = [{**dict(r), "cursor": crawler_cursor(r),
              "needs_solver": r["kind"] == "links" and getattr(links.RESOLVERS.get(r["source_name"]),
                                                               "needs_flaresolverr", False)} for r in rows]
    sources = db.all("SELECT id, name FROM sources WHERE name IN (%s)" % ",".join("?" * len(links.RESOLVERS)),
                     tuple(links.RESOLVERS))
    from apps.server.core import admin_stats
    every, age = admin_stats.cached_progress()            # bonnes / mortes : calculé en fond (plus cher)
    live = admin_stats.live_progress(db)                  # file, débit, dernier lien : en direct
    progress = {s["id"]: live.get(s["id"]) or resolve.EMPTY_PROGRESS for s in sources}
    return items, sources, progress, every, age


@bp.get("/crawlers")
@admin_required
def crawlers():
    items, sources, progress, every, age = _crawlers_data()
    return render_template("admin/crawlers.html", crawlers=items, link_sources=sources, progress=progress,
                           progress_ready=every is not None, progress_age=int(age or 0), **egress_context())


@bp.get("/crawlers/live")
@admin_required
def crawlers_live():
    """Stats des crawlers (toutes les 5 s) : seulement les chiffres, en hx-swap-oob."""
    items, sources, progress, _, _ = _crawlers_data()
    return render_template("admin/_crawlers_live_response.html", crawlers=items, link_sources=sources,
                           progress=progress)




@bp.post("/crawlers/<int:crawler_id>")
@admin_required
def crawlers_update(crawler_id: int):
    db = _db()
    row = db.one("SELECT * FROM crawlers WHERE id = ?", (crawler_id,))
    if row is None:
        return redirect(url_for("admin.crawlers"))
    egress_id = proxy_id = None
    if row["kind"] == "links":               # liens : direct ou un proxy HTTP
        raw = request.form.get("proxy_id") or ""
        if raw.isdigit() and db.one("SELECT 1 FROM proxies WHERE id = ?", (int(raw),)):
            proxy_id = int(raw)
        # FrAnime : + une sortie Flaresolverr pour la page watch2 (vide = la première OK).
        raw = request.form.get("egress_id") or ""
        if raw.isdigit() and db.one("SELECT 1 FROM egresses WHERE id = ?", (int(raw),)):
            egress_id = int(raw)
    else:                                    # catalogue : direct ou une sortie Flaresolverr
        raw = request.form.get("egress_id") or ""
        if raw.isdigit() and db.one("SELECT 1 FROM egresses WHERE id = ?", (int(raw),)):
            egress_id = int(raw)
    delay = request.form.get("delay_ms", "")
    delay_ms = min(max(int(delay), 200), 60000) if delay.isdigit() else row["delay_ms"]
    db.execute("UPDATE crawlers SET egress_id = ?, proxy_id = ?, delay_ms = ?, enabled = ? WHERE id = ?",
               (egress_id, proxy_id, delay_ms, 1 if request.form.get("enabled") else 0, crawler_id))
    flash("settings.saved")
    return redirect(url_for("admin.crawlers"))


# --- Plan v3 : reconnaissance des pages de site ----------------------------------------------

@bp.get("/recognize")
@admin_required
def recognize():
    from apps.server.core import recognize as rc
    db = _db()
    query = (request.args.get("q") or "").strip()[:100]
    show = request.args.get("show") if request.args.get("show") in ("linked", "new") else "all"
    src = request.args.get("src") if request.args.get("src") in ("anime-sama", "franime", "nakanime", "anikoto", "both") else ""
    page = max(request.args.get("page", 1, type=int) or 1, 1)
    queue, total, pages = [], 0, 1
    if not query:
        everything = rc.review_list(db)
        if show != "all":
            everything = [i for i in everything if i["linked"] == (show == "linked")]
        if src == "both":
            everything = [i for i in everything if len(i["sources"]) > 1]
        elif src:
            everything = [i for i in everything if src in i["sources"]]
        total = len(everything)
        pages = max((total + RECOGNIZE_PAGE - 1) // RECOGNIZE_PAGE, 1)
        page = min(page, pages)
        queue = everything[(page - 1) * RECOGNIZE_PAGE:page * RECOGNIZE_PAGE]
    stats = rc.stats(db)
    seasons = sum(stats.get(k, 0) for k in ("auto", "admin", "pending", "unknown", "ignored"))
    done = stats.get("auto", 0) + stats.get("admin", 0)
    return render_template("admin/recognize.html", queue=queue, total=total, page=page, pages=pages, show=show,
                           src=src, stats=stats, done_pct=round(100 * done / seasons) if seasons else 0,
                           recent=[] if query else rc.recent_decisions(db), query=query,
                           results=rc.search_pages(db, query) if query else [])


@bp.get("/recognize/page/<int:page_id>")
@admin_required
def recognize_page(page_id: int):
    from apps.server.core import recognize as rc
    db = _db()
    group = rc.group_for(db, page_id, main=page_id, all_works=True)
    if group is None:
        return redirect(url_for("admin.recognize"))
    pending = sum(1 for v in group["views"] for e in v["seasons"] if e["season"]["match_state"] == "pending")
    return render_template("admin/recognize_page.html", group=group, page_id=page_id, pending=pending,
                           next_item=rc.next_in_list(db, page_id), js_messages=("rcd.", "rc.state."))


@bp.get("/recognize/season/<int:season_id>/editor")
@admin_required
def recognize_editor(season_id: int):
    """Fragment HTMX : l'éditeur d'une saison (ouvert à la demande, même pour une saison reconnue)."""
    return _editor_fragment(season_id)


def _recognize_back():
    """Retour après un choix : la page de la fiche si on en vient, sinon la file."""
    target = request.form.get("next") or ""
    return redirect(target if target.startswith("/admin/recognize") else url_for("admin.recognize"))


@bp.post("/recognize/<int:season_id>")
@admin_required
def recognize_decide(season_id: int):
    import re

    from flask import g

    from apps.server.core import recognize as rc
    db = _db()
    client = current_app.config.get("ANILIST_CLIENT")
    action = request.form.get("action")
    try:
        if action in ("choose", "manual"):
            raw = request.form.get("media_id") if action == "choose" else request.form.get("manual_id")
            match = re.search(r"(\d+)", raw or "")
            if not match:
                raise ValueError("id")
            if client is None:
                from apps.server.core.anilist import AniListClient
                client = AniListClient()
            rc.approve(db, client, season_id, int(match.group(1)), g.user["id"])
        elif action in ("unknown", "ignored", "pending"):
            rc.set_state(db, season_id, action, g.user["id"])
        elif action == "search":
            if client is None:
                from apps.server.core.anilist import AniListClient
                client = AniListClient()
            text = (request.form.get("query") or "").strip()
            found = rc.search_for_season(db, client, season_id, text)
            if request.headers.get("HX-Request"):
                used = getattr(rc.search_for_season, "used", text)
                return _editor_fragment(season_id, searched=text, found=len(found),
                                        used=used if used != text else None)
            flash("recognize.searched")
            return _recognize_back()
        elif action == "add_part":
            raw = request.form.get("part_manual") or request.form.get("part_media") or ""
            match = re.search(r"(\d+)", raw)
            if not match:
                raise ValueError("id")
            if client is None:
                from apps.server.core.anilist import AniListClient
                client = AniListClient()
            rc.add_part(db, client, season_id, int(match.group(1)), int(request.form.get("part_from") or 0),
                        int(request.form.get("part_to") or 0) or None, g.user["id"],
                        start=int(request.form.get("part_start") or 1))
        elif action == "clear_parts":
            rc.clear_parts(db, season_id, g.user["id"])
        elif action == "offset":
            rc.set_offset(db, season_id, int(request.form.get("offset") or 0), g.user["id"])
        elif action == "variant":
            rc.make_variant(db, season_id, int(request.form.get("parent") or 0), request.form.get("variant_label"),
                            request.form.get("variant_note"), g.user["id"])
        elif action == "unvariant":
            rc.clear_variant(db, season_id, g.user["id"])
        else:
            raise ValueError(action)
        notice, failed = "recognize.saved", False
    except Exception:  # AniList injoignable, ID inconnu, saison disparue…
        current_app.logger.exception("Reconnaissance : choix refusé")
        if request.headers.get("HX-Request") and action == "search":
            return _editor_fragment(season_id, searched=request.form.get("query") or "", error=True)
        notice, failed = "recognize.error", True
    if request.headers.get("X-Draft"):          # sauvegarde du brouillon (recognize.js)
        return ("", 204) if not failed else ("refusé", 422)
    if request.headers.get("HX-Request"):
        return _page_fragment(season_id, notice, failed)
    flash(notice)
    return _recognize_back()


def _page_fragment(season_id: int, notice: str, failed: bool = False):
    """Réponse HTMX d'un choix : la demande entière (toutes les fiches du même anime), à jour (les
    saisons reconnues par la chaîne apparaissent aussi), la saison modifiée restant ouverte avec le message."""
    from apps.server.core import recognize as rc
    db = _db()
    row = db.one("SELECT site_page_id FROM site_seasons WHERE id = ?", (season_id,))
    back = request.form.get("next") or ""
    if not back.startswith("/admin/recognize"):
        back = url_for("admin.recognize")
    main = re.match(r"/admin/recognize/page/(\d+)", back)
    main = int(main.group(1)) if main else None
    shown = [int(x) for x in (request.form.get("shown") or "").split(",") if x.strip().isdigit()]
    group = rc.group_for(db, main or row["site_page_id"], main=main, all_works=bool(main),
                         keep=shown or None) if row else None
    if group is None:  # fiche disparue : rechargement complet
        flash(notice)
        return "", 200, {"HX-Redirect": back}
    # Les saisons qui étaient à choisir restent ouvertes (même reconnues entre-temps par la chaîne).
    keep_open = [int(x) for x in (request.form.get("open") or "").split(",") if x.strip().isdigit()]
    return render_template("admin/_recognize_page_fragment.html", group=group, main=main, back=back,
                           open_season=season_id, notice=notice, notice_error=failed, keep_open=keep_open)


def _editor_fragment(season_id: int, **extra):
    """L'éditeur d'une saison seul (réponse HTMX), avec le résultat de la recherche."""
    from apps.server.core import recognize as rc
    entry = rc.season_view(_db(), season_id)
    if entry is None:
        return "", 404
    back = request.form.get("next") or request.args.get("next") or ""
    return render_template("admin/_recognize_editor.html", entry=entry, standalone=True,
                           back=back if back.startswith("/admin/recognize") else url_for("admin.recognize"),
                           **extra)


@bp.post("/recognize/undo/<int:history_id>")
@admin_required
def recognize_undo(history_id: int):
    from flask import g

    from apps.server.core import recognize as rc
    row = _db().one("SELECT site_season_id FROM match_history WHERE id = ?", (history_id,))
    try:
        rc.undo(_db(), history_id, g.user["id"])
        notice, failed = "recognize.undone", False
    except ValueError:
        notice, failed = "recognize.error", True
    if request.headers.get("X-Draft"):
        return ("", 204) if not failed else ("refusé", 422)
    if request.headers.get("HX-Request") and row:
        return _page_fragment(row["site_season_id"], notice, failed)
    flash(notice)
    return _recognize_back()


# --- Liens de client et clients (phase 6, D9) ---------------------------------------------------

def public_base() -> str:
    env = current_app.config["ENV_CONFIG"]
    return env.public_url or request.host_url.rstrip("/")


def _follows(db) -> dict[int, int]:
    """Nombre d'animes suivis par client (page Clients)."""
    return {r["client_id"]: r["n"] for r in db.all("SELECT client_id, COUNT(*) AS n FROM client_follows GROUP BY client_id")}


@bp.get("/links")
@admin_required
def client_links():
    from apps.server.core import clients
    db = _db()
    try:
        clients.purge_unclaimed(db, int(get_setting(db, "unclaimed_client_ttl_days", "7")))
    except ValueError:
        pass
    mode = get_setting(db, "registration_mode")
    return render_template("admin/links.html", links=clients.active_links(db), all_clients=clients.all_clients(db),
                           online=current_app.config["HUB"].online_ids(), base=public_base(), mode=mode,
                           new_code=None, public=clients.public_code(db) if mode == "public" else None,
                           follows=_follows(db))


@bp.post("/links")
@admin_required
def client_links_create():
    from flask import g

    from apps.server.core import clients
    db = _db()
    if get_setting(db, "registration_mode") == "closed":
        flash("links.closed")
        return redirect(url_for("admin.client_links"))
    if get_setting(db, "registration_mode") == "public":
        return redirect(url_for("admin.client_links"))   # en public : le lien fixe suffit
    code = clients.create_link(db, g.user["id"])
    # Le code n'est montré qu'une fois (seul son hash est gardé).
    return render_template("admin/links.html", links=clients.active_links(db), all_clients=clients.all_clients(db),
                           online=current_app.config["HUB"].online_ids(), base=public_base(),
                           mode=get_setting(db, "registration_mode"), new_code=code, public=None,
                           follows=_follows(db))


@bp.post("/links/public/rotate")
@admin_required
def client_links_rotate():
    """Change le lien fixe du mode public (l'ancien arrête de marcher ; les clients déjà jumelés restent)."""
    from apps.server.core import clients
    clients.public_code(_db(), rotate=True)
    flash("links.rotated")
    return redirect(url_for("admin.client_links"))


@bp.post("/clients/<int:client_id>/revoke")
@admin_required
def client_revoke(client_id: int):
    from apps.server.core import clients
    clients.revoke(_db(), client_id)
    hub = current_app.config["HUB"]
    hub.send(client_id, "revoked")
    hub.disconnect(client_id)
    flash("links.revoked")
    return redirect(url_for("admin.client_links"))
