"""Création de l'application Flask du serveur (modes server et both)."""
from __future__ import annotations

import threading

from flask import Flask

from apps.server.core.db import open_server_db
from apps.server.core.secrets_store import load_or_create_secret_key
from apps.shared.env import Env, load_env
from apps.shared.log import get_logger, setup_logging

log = get_logger("server")
_client_thread: threading.Thread | None = None


def create_app(env: Env | None = None, start_local_client: bool = True,
               start_background: bool | None = None) -> Flask:
    """start_background : threads de fond (surveillance des sorties). Par défaut comme start_local_client."""
    if start_background is None:
        start_background = start_local_client
    env = env or load_env()
    setup_logging(env.logs_dir, env.log_level, "server.log")

    app = Flask(__name__, template_folder="web/templates", static_folder="web/static")
    app.config.update(
        ENV_CONFIG=env,
        SECRET_KEY=load_or_create_secret_key(env.data_dir),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_SECURE=bool(env.public_url and env.public_url.startswith("https://")),
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    )
    app.config["DB"] = open_server_db(env.server_db_path)
    from apps.server.web.speed import init_speed
    init_speed(app)
    from apps.server.core import admin_stats
    admin_stats.LOG_DIR = env.logs_dir                  # page « Journaux » de l'admin                                     # cache des fichiers statiques, pages compressées

    if env.trust_proxy:
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    from datetime import timedelta

    from apps.server.api.auth import bp as auth_bp, make_limiters
    from apps.server.api.info import bp as info_bp
    from apps.server.core.auth import ChallengeStore, SetupCode, count_users
    from apps.server.core.db import get_setting
    from apps.server.web import i18n
    from apps.server.web.routes.pages import THEMES, bp as pages_bp
    from apps.server.web.security import init_security

    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)
    app.config["CHALLENGES"] = ChallengeStore()
    app.config["LIMITERS"] = make_limiters()
    app.config["SETUP_CODE"] = None
    if count_users(app.config["DB"]) == 0:
        app.config["SETUP_CODE"] = SetupCode(env.admin_setup_code)
        base = env.public_url or f"http://localhost:{env.port}"
        # Affiché directement (pas via le logger : le filtre masquerait le code).
        print("=" * 60, flush=True)
        print(f"Premier démarrage. Ouvre {base}/setup", flush=True)
        print(f"Code de setup : {app.config['SETUP_CODE'].code}", flush=True)
        print("=" * 60, flush=True)

    init_security(app)
    app.register_blueprint(info_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(pages_bp)
    from apps.server.api.clients import bp as clients_api_bp, register_ws
    from apps.server.core.hub import Hub
    app.config["HUB"] = Hub()
    app.register_blueprint(clients_api_bp)
    register_ws(app)
    from apps.server.web.routes.admin import bp as admin_bp
    app.register_blueprint(admin_bp)

    import time as _time

    @app.template_filter("hour")
    def _hour(ts):
        """Heure de sortie : écrite en UTC, puis convertie à l'heure du navigateur par app.js."""
        from markupsafe import Markup
        if not ts:
            return ""
        utc = _time.gmtime(int(ts))
        return Markup('<time datetime="{}" data-local-time>{} UTC</time>'.format(
            _time.strftime("%Y-%m-%dT%H:%M:%SZ", utc), _time.strftime("%H:%M", utc)))

    LANG_ORDER = ("vostfr", "vf", "vf1", "vf2", "vqc", "vosten", "va", "vastfr", "vj", "vkr", "vcn", "var")

    @app.template_filter("langsort")
    def _langsort(langs):
        """VOSTFR, VF, VF1, VF2, puis les autres langues."""
        return sorted(langs, key=lambda l: (LANG_ORDER.index(l) if l in LANG_ORDER else 99, l))

    @app.template_filter("b64")
    def _b64(data):
        import base64
        return base64.b64encode(bytes(data)).decode("ascii") if data else ""

    @app.template_filter("thousands")
    def _thousands(n):
        """48920 -> « 48 920 » (espace fine insécable)."""
        try:
            return f"{int(n):,}".replace(",", " ")
        except (TypeError, ValueError):
            return n

    @app.template_filter("datetime")
    def _datetime(ts):
        return _time.strftime("%Y-%m-%d %H:%M", _time.localtime(int(ts))) if ts else ""

    from apps.server.core.egress import DEFAULT_IP_CHECK_URL, EgressMonitor
    from apps.server.core.bootstrap import seed_network
    seed_network(app.config["DB"], env)
    if start_background:
        monitor = EgressMonitor(app.config["DB"], ip_check_url=get_setting(app.config["DB"], "ip_check_url", DEFAULT_IP_CHECK_URL))
        monitor.start()
        app.config["EGRESS_MONITOR"] = monitor
        from apps.server.scheduler.catalog_crawler import CatalogCrawlerManager
        crawlers = CatalogCrawlerManager(app.config["DB"])
        crawlers.start()
        app.config["CRAWLERS"] = crawlers
        from apps.server.core.anilist import AniListClient
        # Un seul client AniList (un seul débit) : reconnaissance, franchises, choix de l'admin.
        anilist_client = AniListClient()
        app.config["ANILIST_CLIENT"] = anilist_client
        from apps.server.core.recognize import Recognizer
        recognizer = Recognizer(app.config["DB"], anilist_client)
        recognizer.start()
        app.config["RECOGNIZER"] = recognizer
        from apps.server.core.browse import start_warmer
        start_warmer(app.config["DB"])                  # caches du catalogue prêts avant les visiteurs
        from apps.server.core import admin_stats
        admin_stats.start_warmer(app.config["DB"], app.config.get("HUB"), env.server_db_path)
        from apps.server.core.jobs import JobDispatcher
        dispatcher = JobDispatcher(app.config["DB"], app.config["HUB"])
        dispatcher.start()
        app.config["JOB_DISPATCHER"] = dispatcher
    else:
        from apps.server.scheduler.catalog_crawler import CatalogCrawlerManager
        CatalogCrawlerManager(app.config["DB"]).ensure_rows()

    @app.context_processor
    def _template_globals():
        from flask import g, request
        theme = request.cookies.get("theme", "auto")
        from apps.server.web.routes.pages import selected_client
        nav_clients, current_client = selected_client()
        # Pastilles du menu de l'avatar : téléchargements en cours (direct du client), saisons à indexer.
        counts = {"downloads": 0, "admin": 0}
        user = g.get("user")
        if user is not None:
            if current_client is not None and app.config.get("HUB") is not None:
                counts["downloads"] = sum(1 for j in app.config["HUB"].jobs(current_client["id"])
                                          if j.get("status") in ("running", "queued"))
            if user["is_server_admin"]:
                counts["admin"] = app.config["DB"].one(
                    "SELECT COUNT(DISTINCT site_page_id) AS n FROM site_seasons WHERE match_state = 'pending' "
                    "AND checked_at IS NOT NULL")["n"]
        return {
            "nav_counts": counts,
            "nav_clients": nav_clients,
            "current_client": current_client,
            "t": i18n.t,
            "client_messages": i18n.client_messages,
            "theme": theme if theme in THEMES else "auto",
            "server_name": get_setting(app.config["DB"], "server_name", "Plex Anime Downloader"),
        }

    from flask import render_template, request as _request
    from werkzeug.exceptions import HTTPException

    @app.errorhandler(HTTPException)
    def _http_error(exc: HTTPException):
        if _request.path.startswith("/api/"):
            from flask import jsonify
            return jsonify(error="not_found" if exc.code == 404 else f"http.{exc.code}"), exc.code
        key = f"error.{exc.code}" if exc.code in (403, 404) else "error.generic"
        return render_template("error.html", code=exc.code, message=i18n.t(key)), exc.code

    if env.public_url_is_insecure():
        log.warning("PUBLIC_URL est en http:// sur Internet : utilise HTTPS (tunnel ou Caddy).")

    if env.mode == "both":
        from apps.server.core.clients import prepare_local_link
        prepare_local_link(app.config["DB"], env.data_dir)

    if env.mode == "both" and start_local_client:
        _start_local_client(env)

    log.info("Serveur prêt (mode %s, base v%s)", env.mode, app.config["DB"].version)
    return app


def _start_local_client(env: Env) -> None:
    """Mode both : le client tourne dans le même process, comme un client distant (D17)."""
    global _client_thread
    if _client_thread and _client_thread.is_alive():
        return
    from apps.client.app import run_client
    _client_thread = threading.Thread(target=run_client, args=(env,), name="local-client", daemon=True)
    _client_thread.start()
