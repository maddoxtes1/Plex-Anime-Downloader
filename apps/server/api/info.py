"""Routes publiques de base : /api/v1/info et /healthz."""
from __future__ import annotations

from flask import Blueprint, current_app, jsonify

from apps.server.core.db import get_setting
from apps.shared.protocol import APP_VERSION, PROTOCOL_VERSION

bp = Blueprint("info", __name__)


@bp.get("/api/v1/info")
def info():
    db = current_app.config["DB"]
    return jsonify(
        name=get_setting(db, "server_name"),
        version=APP_VERSION,
        protocol=PROTOCOL_VERSION,
        registration_mode=get_setting(db, "registration_mode"),
    )


@bp.get("/healthz")
def healthz():
    current_app.config["DB"].one("SELECT 1")
    return jsonify(ok=True)
