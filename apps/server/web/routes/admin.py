"""Pages d'administration du serveur (D27). Phase 3 : vue d'ensemble, sorties, réglages."""
from __future__ import annotations

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from apps.server.core import egress as eg
from apps.server.core import proxies as px
from apps.server.core.db import get_setting, set_setting
from apps.server.web.security import admin_required

bp = Blueprint("admin", __name__, url_prefix="/admin")

REGISTRATION_MODES = ("invite", "public", "closed")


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
    db = _db()
    stats = {
        "users": db.one("SELECT COUNT(*) AS n FROM users")["n"],
        "clients": db.one("SELECT COUNT(*) AS n FROM clients WHERE revoked = 0")["n"],
        "series": db.one("SELECT COUNT(*) AS n FROM series")["n"],
        "links_pending": db.one("SELECT COUNT(*) AS n FROM episode_links WHERE status = 'pending'")["n"],
    }
    from apps.server.core.catalog import hidden_by_rule
    return render_template("admin/index.html", stats=stats, visibility=hidden_by_rule(db), **egress_context())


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
        db.execute("UPDATE egresses SET paused_until = NULL WHERE id = ?", (egress_id,))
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
        db.execute("UPDATE proxies SET paused_until = NULL WHERE id = ?", (proxy_id,))   # test manuel : lève la pause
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


@bp.get("/crawlers")
@admin_required
def crawlers():
    from apps.server.core.catalog import crawler_cursor
    db = _db()
    rows = db.all("SELECT c.*, s.name AS source_name FROM crawlers c JOIN sources s ON s.id = c.source_id "
                  "ORDER BY s.name, c.kind, c.id")
    from apps.server.core import links
    items = [{**dict(r), "cursor": crawler_cursor(r),
              "needs_solver": r["kind"] == "links" and getattr(links.RESOLVERS.get(r["source_name"]),
                                                               "needs_flaresolverr", False)} for r in rows]
    sources = db.all("SELECT id, name FROM sources WHERE name IN (%s)" % ",".join("?" * len(links.RESOLVERS)),
                     tuple(links.RESOLVERS))
    progress = {s["id"]: links.progress(db, s["id"]) for s in sources}
    return render_template("admin/crawlers.html", crawlers=items, link_sources=sources, progress=progress,
                           **egress_context())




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


@bp.get("/anilist")
@admin_required
def anilist():
    from apps.server.core import anilist as al
    db = _db()
    from apps.server.core import merge
    return render_template("admin/anilist.html", queue=al.review_queue(db), stats=al.stats(db),
                           merges=merge.pending(db),
                           auto=get_setting(db, "anilist_auto_threshold", "85"),
                           review=get_setting(db, "anilist_review_threshold", "55"))


@bp.post("/anilist/<int:season_id>")
@admin_required
def anilist_decide(season_id: int):
    import re

    from flask import g

    from apps.server.core import anilist as al
    db = _db()
    action = request.form.get("action")
    try:
        if action == "approve":
            al.approve(db, season_id, int(request.form.get("anilist_id", "0")), g.user["id"])
        elif action == "manual":
            # Accepte un ID ou un lien https://anilist.co/anime/<id>/...
            match = re.search(r"(\d+)", request.form.get("manual_id") or "")
            if not match:
                raise al.AniListError("anilist.bad_id")
            client = current_app.config.get("ANILIST_CLIENT") or al.AniListClient()
            al.set_manual_id(db, client, season_id, int(match.group(1)), g.user["id"])
        elif action == "reject":
            al.reject(db, season_id, g.user["id"])
        flash("anilist.saved")
    except al.AniListError as exc:
        flash(str(exc) if str(exc).startswith("anilist.") else "anilist.error")
    except ValueError:
        flash("anilist.error")
    return redirect(url_for("admin.anilist"))


# --- Plan v3 : reconnaissance des pages de site ----------------------------------------------

@bp.get("/recognize")
@admin_required
def recognize():
    from apps.server.core import recognize as rc
    db = _db()
    query = (request.args.get("q") or "").strip()[:100]
    return render_template("admin/recognize.html", queue=[] if query else rc.review_queue(db), stats=rc.stats(db),
                           recent=[] if query else rc.recent_decisions(db), query=query,
                           results=rc.search_pages(db, query) if query else [])


@bp.get("/recognize/page/<int:page_id>")
@admin_required
def recognize_page(page_id: int):
    from apps.server.core import recognize as rc
    view = rc.page_view(_db(), page_id, all_works=True)
    if view is None:
        return redirect(url_for("admin.recognize"))
    return render_template("admin/recognize_page.html", view=view)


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
            rc.search_for_season(db, client, season_id, request.form.get("query") or "")
            flash("recognize.searched")
            return _recognize_back()
        elif action == "offset":
            rc.set_offset(db, season_id, int(request.form.get("offset") or 0), g.user["id"])
        else:
            raise ValueError(action)
        flash("recognize.saved")
    except Exception:  # AniList injoignable, ID inconnu, saison disparue…
        current_app.logger.exception("Reconnaissance : choix refusé")
        flash("recognize.error")
    return _recognize_back()


@bp.post("/recognize/undo/<int:history_id>")
@admin_required
def recognize_undo(history_id: int):
    from flask import g

    from apps.server.core import recognize as rc
    try:
        rc.undo(_db(), history_id, g.user["id"])
        flash("recognize.undone")
    except ValueError:
        flash("recognize.error")
    return _recognize_back()


@bp.post("/merges/<int:merge_id>")
@admin_required
def merge_decide(merge_id: int):
    from flask import g

    from apps.server.core import merge
    if request.form.get("action") == "approve":
        merge.approve(_db(), merge_id, g.user["id"])
        flash("merge.done")
    else:
        merge.reject(_db(), merge_id, g.user["id"])
        flash("merge.rejected")
    return redirect(url_for("admin.anilist"))


# --- Séries : toute la base, édition, historique (D35) -----------------------------------

@bp.get("/series")
@admin_required
def series_list():
    from apps.server.core import admin_edit
    query = (request.args.get("q") or "").strip()[:100]
    page = max(request.args.get("page", 1, type=int) or 1, 1)
    rows, total = admin_edit.list_series(_db(), query, 50, (page - 1) * 50)
    return render_template("admin/series_list.html", rows=rows, total=total, query=query, page=page,
                           pages=max((total + 49) // 50, 1))


@bp.get("/series/<int:series_id>")
@admin_required
def series_edit(series_id: int):
    from apps.server.core import admin_edit
    data = admin_edit.series_for_edit(_db(), series_id)
    if data is None:
        from flask import abort
        abort(404)
    return render_template("admin/series_edit.html", **data)


@bp.post("/series/<int:series_id>")
@admin_required
def series_edit_post(series_id: int):
    import re

    from flask import g

    from apps.server.core import admin_edit
    from apps.server.core import anilist as al
    db, user_id = _db(), g.user["id"]
    action = request.form.get("action")
    season_id = request.form.get("season_id", type=int)
    target = url_for("admin.series_edit", series_id=series_id)
    try:
        if action == "title":
            admin_edit.set_title(db, series_id, request.form.get("title"), user_id)
        elif action == "season":
            admin_edit.update_season(db, season_id, request.form.get("number", type=int) or 0,
                                     request.form.get("label", ""), user_id)
        elif action in ("hide", "show"):
            admin_edit.set_hidden(db, season_id, action == "hide", user_id)
        elif action == "reset":
            admin_edit.reset_season(db, season_id, user_id)
        elif action == "anilist":
            match = re.search(r"(\d+)", request.form.get("anilist_id") or "")
            if not match:
                raise admin_edit.EditError("anilist.bad_id")
            client = current_app.config.get("ANILIST_CLIENT") or al.AniListClient()
            al.set_manual_id(db, client, season_id, int(match.group(1)), user_id)
        elif action == "detach":
            new_id = admin_edit.detach_entry(db, request.form.get("entry_id", type=int), user_id)
            flash("edit.detached")
            return redirect(url_for("admin.series_edit", series_id=new_id))
        flash("edit.saved")
    except admin_edit.EditError as exc:
        flash(exc.key)
    except al.AniListError as exc:
        flash(str(exc) if str(exc).startswith("anilist.") else "anilist.error")
    # La série peut avoir été fusionnée dans une autre (association manuelle -> fusion auto).
    if db.one("SELECT 1 FROM series WHERE id = ?", (series_id,)) is None:
        return redirect(url_for("admin.series_list"))
    return redirect(target)


@bp.get("/history")
@admin_required
def history():
    from apps.server.core import admin_edit
    include_auto = request.args.get("auto") == "1"
    return render_template("admin/history.html", items=admin_edit.recent_activity(_db(), 150, include_auto),
                           include_auto=include_auto)


@bp.post("/history/undo")
@admin_required
def history_undo():
    from flask import g

    from apps.server.core import admin_edit
    kind, item_id = request.form.get("kind"), request.form.get("id", type=int)
    try:
        if kind == "anilist":
            admin_edit.undo_anilist(_db(), item_id, g.user["id"])
        elif kind == "merge":
            admin_edit.undo_merge(_db(), item_id, g.user["id"])
        flash("history.undone")
    except admin_edit.EditError as exc:
        flash(exc.key)
    return redirect(url_for("admin.history", auto=request.form.get("auto") or None))


# --- Liens de client et clients (phase 6, D9) ---------------------------------------------------

def public_base() -> str:
    env = current_app.config["ENV_CONFIG"]
    return env.public_url or request.host_url.rstrip("/")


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
                           new_code=None, public=clients.public_code(db) if mode == "public" else None)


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
                           mode=get_setting(db, "registration_mode"), new_code=code, public=None)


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
