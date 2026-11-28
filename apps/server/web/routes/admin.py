"""Pages d'administration du serveur (D27). Phase 3 : vue d'ensemble, sorties, réglages."""
from __future__ import annotations

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from apps.server.core import egress as eg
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
    return render_template("admin/index.html", stats=stats, **egress_context())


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
