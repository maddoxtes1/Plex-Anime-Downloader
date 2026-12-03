"""Pages du site (D27). Phase 2 : accueil, setup, connexion, catalogue et admin vides."""
from __future__ import annotations

import json

import time
from urllib.parse import urlparse

from flask import Blueprint, abort, flash, current_app, g, redirect, render_template, request, session, url_for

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
    """Catalogue et planning sur la même page : colonne de gauche (vue + tags), recherche, résultats."""
    # Plan v3 : catalogue et planning construits sur les franchises.
    from apps.server.core.browse import filtered_ids, planning_week, search, tag_counts
    from apps.server.core.catalog import WEEKDAYS, clean_filters, has_filters
    db = current_app.config["DB"]
    view = "planning" if request.args.get("view") == "planning" else "catalogue"
    query = (request.args.get("q") or "").strip()[:100]
    filters = clean_filters(request.args)
    context = {"view": view, "query": query, "filters": filters,
               "active": bool(query) or has_filters(filters)}
    if view == "planning":
        week = planning_week(db, langs=filters["langs"], franchise_ids=filtered_ids(db, filters, query))
        context.update(week=week, days=list(range(8)), weekdays=WEEKDAYS, today=time.localtime().tm_wday,
                       total=sum(len(v) for v in week.values()))
        partial = "_browse_planning.html"
    else:
        page = max(request.args.get("page", 1, type=int) or 1, 1)
        rows, total = search(db, query, PAGE_SIZE, (page - 1) * PAGE_SIZE, filters)
        context.update(series=rows, total=total, page=page, pages=max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1))
        partial = "_browse_catalogue.html"
    # HTMX (tags, recherche, pagination) : seulement les résultats.
    if request.headers.get("HX-Request") and request.headers.get("HX-Target") == "browse-results":
        return render_template(partial, **context)
    from apps.server.web import i18n
    labels = i18n.messages()
    tags = tag_counts(db)
    label = lambda prefix, name: labels.get(f"{prefix}.{name}", name.upper() if prefix == "lang" else name)
    choices = {key: [(name, n, label(prefix, name)) for name, n in tags[key]]
               for key, prefix in (("genres", "genre"), ("langs", "lang"), ("sources", "source"))}
    # Langues : sigle seul, la description s'affiche au survol.
    choices["langs"] = [(name, n, label_, labels.get(f"lang.desc.{name}", "")) for name, n, label_ in choices["langs"]]
    return render_template("browse.html", partial=partial, tags=choices, **context)


@bp.get("/planning")
@login_required
def planning():
    """Ancienne adresse : le planning est une vue du catalogue."""
    return redirect(url_for("pages.catalogue", view="planning", **request.args.to_dict(flat=False)))


CATEGORIES = ("tv", "ova", "special")      # onglets Saisons / OAV / Spéciaux (les films sont à part)


def _episode_context(detail: dict, media_id: int | None, lang: str | None, version: int | None = None,
                     cat: str | None = None) -> dict:
    """Œuvre et langue choisies (par défaut : la première saison, sa première langue). `version` :
    une variante de la saison choisie (mini-épisodes, Kai…), sinon la version originale. `cat` :
    l'onglet (Saisons / OAV / Spéciaux) ; changer d'onglet ouvre sa première œuvre."""
    from apps.server.core.browse import episodes_for
    seasons = detail["seasons"]
    variants = {v["season"]["id"]: v for v in detail.get("variant_entries", [])}
    parent = next((s for s in seasons if s["season"]["id"] == media_id), None)
    if parent is None and media_id in variants:          # lien direct vers une variante
        version = media_id
        parent = next((s for s in seasons if s["season"]["id"] == variants[media_id]["parent_id"]), variants[media_id])
    categories = [c for c in CATEGORIES if any(s["season"]["kind"] == c for s in seasons)]
    if cat in categories and (parent is None or parent["season"]["kind"] != cat):
        parent, version = next(s for s in seasons if s["season"]["kind"] == cat), None
    parent = parent or (seasons[0] if seasons else None)
    if parent is None:
        return {"current": None, "parent": None, "lang": None, "episodes": [], "hero": None,
                "categories": [], "cat": None, "cat_seasons": []}
    cat = parent["season"]["kind"] if parent["season"]["kind"] in CATEGORIES else "tv"
    current = parent
    if version in variants and variants[version] in parent.get("variants", []):
        current = variants[version]
    langs = [l["lang"] for l in current["langs"]]
    lang = lang if lang in langs else (langs[0] if langs else None)
    episodes = episodes_for(current_app.config["DB"], current["season"]["id"], lang) if lang else []
    # Haut de la page : la fiche AniList de la saison choisie (une variante sans fiche : sa saison
    # d'origine ; sinon celle de la série).
    shown = current.get("media") or parent.get("media") or detail.get("main_media")
    try:
        genres = json.loads(shown["genres"] or "[]") if shown and "genres" in shown.keys() else []
    except ValueError:
        genres = []
    hero = {"media": shown, "title": current.get("media_title") or detail["series"]["title"],
            "genres": genres or detail.get("genres") or [],
            "description": (shown["description"] if shown and shown["description"] else None)
                           or detail["series"]["description"]}
    return {"current": current, "parent": parent, "lang": lang, "episodes": episodes, "hero": hero,
            "categories": categories, "cat": cat,
            "cat_seasons": [s for s in seasons if s["season"]["kind"] == cat] or seasons}


def _split_films(detail: dict) -> dict:
    """Les films à part (cartes), les saisons / OAV / spéciaux en épisodes."""
    films = [s for s in detail["seasons"] if s["season"]["kind"] == "film"]
    return {**detail, "seasons": [s for s in detail["seasons"] if s["season"]["kind"] != "film"],
            "films": films, "all_seasons": detail["seasons"]}


def _franchise(franchise_id: int) -> dict:
    from apps.server.core.browse import franchise_detail
    detail = franchise_detail(current_app.config["DB"], franchise_id)
    if detail is None or not detail["seasons"]:
        abort(404)
    return _split_films(detail)


@bp.get("/anime/<int:franchise_id>")
@login_required
def anime(franchise_id: int):
    """Fiche d'un anime = sa franchise (plan v3)."""
    from apps.server.core.browse import airing_works
    from apps.shared.config_schema import LANGS
    detail = _franchise(franchise_id)
    context = _episode_context(detail, request.args.get("season", type=int), request.args.get("lang"),
                               request.args.get("version", type=int), request.args.get("cat"))
    airing = airing_works(current_app.config["DB"], franchise_id)
    # Popup « Ajouter » : une ligne par saison / OAV / spécial / film (langue, version, tous les
    # épisodes ou une sélection). Les variantes (mini-épisodes, Kai…) sont choisies dans la ligne de
    # leur saison ; « suivre » + toutes les saisons = tout l'anime, prochaines saisons comprises.
    def langs_of(entry):
        have = {l["lang"] for l in entry["langs"]}
        return [l for l in LANGS if l in have]

    def row(s):
        versions = [{"id": v["season"]["id"], "label": v["season"]["label"], "langs": langs_of(v),
                     "count": v["episode_count"]} for v in s.get("variants", []) if langs_of(v)]
        film = s["season"]["kind"] == "film"
        return {"id": s["season"]["id"], "kind": s["season"]["kind"], "variant": bool(s["season"].get("variant")),
                "label": (s["media_title"] or s["season"]["label"]) if film else (s.get("add_label") or s["season"]["label"]),
                "title": None if film else s["media_title"], "airing": s["season"]["id"] in airing,
                "langs": langs_of(s), "count": s["episode_count"], "versions": versions,
                "year": s["media"]["year"] if s.get("media") else None}
    add_rows = [r for r in (row(s) for s in detail["all_seasons"]) if r["langs"] or r["versions"]]
    for r in add_rows:
        if not r["langs"]:                     # seulement une variante en ligne : elle devient la ligne
            first = r["versions"].pop(0)
            r.update(id=first["id"], langs=first["langs"], count=first["count"], variant=True,
                     label=f"{r['label']} · {first['label']}")
    add_groups = [{"kind": k, "rows": [r for r in add_rows if r["kind"] == k]}
                  for k in ("tv", "ova", "special", "film") if any(r["kind"] == k for r in add_rows)]
    add_langs = [l for l in LANGS if any(l in r["langs"] or any(l in v["langs"] for v in r["versions"])
                                         for r in add_rows)]
    add_ids = {r["id"] for r in add_rows}
    # Langue proposée d'office : celle qu'ont le plus de saisons (une seule langue = tout l'anime possible).
    tv_rows = [r for r in add_rows if r["kind"] == "tv"] or add_rows
    add_lang = max(add_langs, key=lambda l: (sum(l in r["langs"] for r in tv_rows), -add_langs.index(l)), default=None)
    return render_template("anime.html", **detail, **context, add_groups=add_groups, add_langs=add_langs,
                           add_ids=add_ids, add_lang=add_lang,
                           js_messages=("action.", "error."))


@bp.get("/anime/<int:franchise_id>/add-episodes")
@login_required
def add_episodes(franchise_id: int):
    """Fragment du popup « Ajouter » : les épisodes d'une œuvre dans une langue (cases à cocher)."""
    from apps.server.core.browse import episodes_for
    db = current_app.config["DB"]
    media_id, lang = request.args.get("media", type=int), request.args.get("lang", "")
    if db.one("SELECT 1 FROM works WHERE media_id = ? AND franchise_id = ?", (media_id, franchise_id)) is None:
        abort(404)
    return render_template("_add_episodes.html", episodes=episodes_for(db, media_id, lang[:10]))


@bp.get("/anime/<int:franchise_id>/episodes")
@login_required
def anime_episodes(franchise_id: int):
    """Fragment HTMX : sélecteurs œuvre / langue + rangée d'épisodes."""
    detail = _franchise(franchise_id)
    context = _episode_context(detail, request.args.get("season", type=int), request.args.get("lang"),
                               request.args.get("version", type=int), request.args.get("cat"))
    return render_template("_anime_episodes.html", **detail, **context, oob_hero=True)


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


@bp.get("/welcome")
@login_required
def welcome():
    """Avertissement montré une fois à chaque nouveau compte, avant le reste du site."""
    if g.user["notice_accepted_at"]:
        return redirect(url_for("pages.catalogue"))
    return render_template("welcome.html")


@bp.post("/welcome")
@login_required
def welcome_accept():
    current_app.config["DB"].execute("UPDATE users SET notice_accepted_at = ? WHERE id = ? AND notice_accepted_at IS NULL",
                                     (int(time.time()), g.user["id"]))
    return redirect(url_for("pages.catalogue"))


@bp.get("/account")
@login_required
def account():
    """Mon compte : profil, thème, mes clients, sécurité."""
    from apps.server.core.clients import for_user
    db, hub = current_app.config["DB"], current_app.config["HUB"]
    selected_client()
    return render_template("account.html", clients=for_user(db, g.user["id"]), online=hub.online_ids(),
                           js_messages=("acc.pw.", "auth.", "rekey."))


@bp.post("/account/clients/<int:client_id>/rename")
@login_required
def account_rename_client(client_id: int):
    from apps.server.core.clients import rename_for
    if rename_for(current_app.config["DB"], client_id, g.user["id"], request.form.get("alias", "")):
        flash("acc.renamed")
    return redirect(url_for("pages.account") + "#clients")


@bp.post("/account/clients/<int:client_id>/remove")
@login_required
def account_remove_client(client_id: int):
    """Propriétaire : le client est révoqué (déconnecté, il lui faudra un nouveau lien). Sinon :
    seulement retiré de ma liste."""
    from apps.server.core.clients import remove_for
    result = remove_for(current_app.config["DB"], client_id, g.user["id"])
    if result == "revoked":
        hub = current_app.config["HUB"]
        hub.send(client_id, "revoked")
        hub.disconnect(client_id)
        flash("acc.client_revoked")
    elif result == "hidden":
        flash("acc.client_hidden")
    return redirect(url_for("pages.account") + "#clients")


@bp.get("/clients")
@login_required
def my_clients():
    """Ancienne page « Mes clients » : maintenant dans Mon compte."""
    return redirect(url_for("pages.account") + "#clients")


@bp.get("/clients/<int:client_id>")
@login_required
def client_page(client_id: int):
    from apps.server.core.jobs import is_member
    db, hub = current_app.config["DB"], current_app.config["HUB"]
    client = db.one("SELECT * FROM clients WHERE id = ? AND revoked = 0", (client_id,))
    if client is None or not is_member(db, client_id, g.user["id"]):
        abort(404)
    selected_client()
    g.current_client = client
    from apps.server.core.client_meta import describe_jobs
    # En cours seulement : les terminés et les échecs sont dans « Historique ».
    active = [j for j in hub.jobs(client_id) if j.get("status") in ("running", "queued", "waiting_links")]
    active.sort(key=lambda j: (j.get("status") != "running", -j.get("at", 0)))
    context = {"client": client, "online": hub.is_online(client_id), "jobs": describe_jobs(db, active)}
    if request.headers.get("HX-Request"):
        return render_template("_client_jobs.html", **context)
    return render_template("client.html", **context)


@bp.get("/clients/<int:client_id>/history")
@login_required
def client_history(client_id: int):
    """Historique : téléchargés et échecs (copie chiffrée du client) + titres et images du catalogue."""
    client = _member_client(client_id)
    return render_template("client_history.html", client=client, js_messages=("cl.", "cs.", "job."))


@bp.get("/clients/<int:client_id>/follows")
@login_required
def client_follows(client_id: int):
    """Animes suivis par le client (copie chiffrée) + prochaine sortie au planning."""
    client = _member_client(client_id)
    return render_template("client_follows.html", client=client, js_messages=("cl.", "cs.", "planning.day"))


@bp.get("/clients/<int:client_id>/approval")
@login_required
def client_approval(client_id: int):
    """Approbation : dossiers des bibliothèques à relier à AniList (comme l'indexation)."""
    client = _member_client(client_id)
    return render_template("client_approval.html", client=client,
                           js_messages=("cl.", "cs.", "library.", "ap.", "anilist.score", "anime.version_original"))


@bp.get("/clients/<int:client_id>/find")
@login_required
def client_find(client_id: int):
    """Approbation d'un dossier : chercher l'anime dans le catalogue (`q`, ou une franchise `f`) ou sur
    AniList (`anilist=1`). Infos publiques seulement ; le nom du dossier reste dans le navigateur."""
    from apps.server.core import client_meta as meta
    _member_client(client_id)
    db = current_app.config["DB"]
    franchise = request.args.get("f", type=int)
    if franchise:
        found = meta.franchise_works(db, franchise)
        return {"catalog": [found] if found else []}
    text = request.args.get("q") or ""
    if request.args.get("anilist"):
        from apps.server.core.anilist import AniListClient, AniListError
        try:
            return {"anilist": meta.search_anilist(db, AniListClient(), text)}
        except AniListError:
            return {"anilist": [], "error": "ap.anilist_down"}
    return {"catalog": meta.search_catalog(db, text)}


@bp.get("/clients/<int:client_id>/meta")
@login_required
def client_meta(client_id: int):
    """Infos publiques du catalogue pour des ID donnés par la copie du client (titres, images,
    « Saison 2 », prochaine sortie). `e` = épisodes, `f` = franchises, `m` = œuvres (listes « 1,2,3 »)."""
    from apps.server.core import client_meta as meta
    _member_client(client_id)
    db = current_app.config["DB"]
    split = lambda key: [v for v in (request.args.get(key) or "").split(",") if v]
    return {"episodes": meta.episodes(db, split("e")), "franchises": meta.franchises(db, split("f")),
            "works": meta.works(db, split("m"))}


def _member_client(client_id: int):
    """Client visible par l'utilisateur (membre), devenu le client choisi dans l'en-tête ; sinon 404."""
    from apps.server.core.jobs import is_member
    db = current_app.config["DB"]
    client = db.one("SELECT * FROM clients WHERE id = ? AND revoked = 0", (client_id,))
    if client is None or not is_member(db, client_id, g.user["id"]):
        abort(404)
    selected_client()
    g.current_client = client
    return client


@bp.get("/clients/<int:client_id>/members")
@login_required
def client_members(client_id: int):
    """Membres : maintenant dans les Paramètres (carte « Membres »)."""
    _member_client(client_id)
    return redirect(url_for("pages.client_settings", client_id=client_id) + "#members")


@bp.get("/clients/<int:client_id>/requests")
@login_required
def client_requests(client_id: int):
    client = _member_client(client_id)
    return render_template("client_requests.html", client=client,
                           js_messages=("requests.", "cs.", "request.", "cl."))


@bp.get("/clients/<int:client_id>/library")
@login_required
def client_library(client_id: int):
    """D55 : animes déjà présents dans les bibliothèques du client (liste dans sa copie chiffrée)."""
    client = _member_client(client_id)
    return render_template("client_library.html", client=client,
                           js_messages=("library.", "cs.", "cl.", "add.cancel"))


@bp.get("/invite/<int:client_id>")
def invite(client_id: int):
    """Rejoindre un client par invitation : le secret est après « # » (jamais envoyé au serveur)."""
    db = current_app.config["DB"]
    client = db.one("SELECT id, name, revoked FROM clients WHERE id = ?", (client_id,))
    if client is None or client["revoked"]:
        abort(404)
    return render_template("invite.html", client=client, online=current_app.config["HUB"].is_online(client_id),
                           closed=get_setting(db, "registration_mode") == "closed",
                           js_messages=JS_MESSAGE_PREFIXES + ("claim.", "invite.", "action."))


@bp.get("/clients/<int:client_id>/settings")
@login_required
def client_settings(client_id: int):
    """Réglages d'un client. La page est une coquille : le navigateur déchiffre la copie du client,
    affiche le formulaire, puis signe la nouvelle config (le serveur ne lit ni n'écrit la config)."""
    from apps.server.core.jobs import is_member
    from apps.shared.config_schema import LANGS
    from apps.shared.naming import FILM_FORMATS, OVA_SEASON_FORMATS, OVA_SERIES_FORMATS, PRESETS, VARIABLES
    db, hub = current_app.config["DB"], current_app.config["HUB"]
    client = db.one("SELECT * FROM clients WHERE id = ? AND revoked = 0", (client_id,))
    if client is None or not is_member(db, client_id, g.user["id"]):
        abort(404)
    selected_client()
    g.current_client = client
    from apps.client.core.members import PERMISSIONS
    return render_template("client_settings.html", client=client, online=hub.is_online(client_id), langs=LANGS,
                           presets=PRESETS, variables=VARIABLES, film_formats=FILM_FORMATS,
                           ova_formats=(OVA_SEASON_FORMATS, OVA_SERIES_FORMATS), permissions=list(PERMISSIONS),
                           js_messages=("action.", "error.", "config.", "cs.", "naming.", "langs.", "st.",
                                        "members.", "perm.", "invite."))


CLIENT_COOKIE = "client"


def selected_client():
    """(clients de l'utilisateur, client choisi dans l'en-tête). Le choix est gardé dans un cookie ;
    par défaut le premier client. Mis en cache pour la requête."""
    if g.get("user") is None:
        return [], None
    if "nav_clients" not in g:
        from apps.server.core.clients import for_user
        clients = for_user(current_app.config["DB"], g.user["id"])
        wanted = request.cookies.get(CLIENT_COOKIE, type=int)
        g.nav_clients = clients
        g.current_client = next((c for c in clients if c["id"] == wanted), clients[0] if clients else None)
    return g.nav_clients, g.current_client


@bp.post("/web/client")
@login_required
def set_client():
    """Choix du client dans l'en-tête (« manage » = page Mes clients)."""
    value = request.form.get("client", "")
    if value == "manage":
        return redirect(url_for("pages.my_clients"))
    target = _safe_next(request.form.get("next"))
    # Sur la page d'un client (Téléchargements / Réglages), on suit le client choisi.
    clients, _ = selected_client()
    chosen = next((c for c in clients if str(c["id"]) == value), None)
    if chosen is not None and target.startswith("/clients/"):
        page = "pages.client_settings" if target.rstrip("/").endswith("/settings") else "pages.client_page"
        target = url_for(page, client_id=chosen["id"])
    response = redirect(target)
    if chosen is not None:
        response.set_cookie(CLIENT_COOKIE, str(chosen["id"]), max_age=365 * 24 * 3600, samesite="Strict", httponly=True)
    return response


@bp.post("/web/theme")
def set_theme():
    theme = request.form.get("theme", "auto")
    if theme not in THEMES:
        theme = "auto"
    response = redirect(_safe_next(request.form.get("next") or request.referrer and urlparse(request.referrer).path))
    response.set_cookie("theme", theme, max_age=365 * 24 * 3600, samesite="Strict", httponly=False)
    return response
