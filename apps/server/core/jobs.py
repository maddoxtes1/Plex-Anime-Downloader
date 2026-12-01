"""Côté serveur des téléchargements (phase 7, D5 / D19 / D29).

Le serveur ne garde pas la file des clients (elle vit sur le client). Il :
- relaie les actions signées des utilisateurs (et les garde si le client est hors ligne) ;
- connaît ce que suit chaque client (franchises / œuvres, sans savoir qui les a demandées) ;
- envoie au client les épisodes qui ont des liens prêts (le client ignore ceux qu'il a déjà) ;
- met à jour la note des liens d'après les résultats des clients (un vote par client et par lien).
"""
from __future__ import annotations

import json
import threading
import time

from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("jobs")
PENDING_ACTION_TTL_DAYS = 7
MAX_LINKS_PER_JOB = 8


# --- Actions signées ---------------------------------------------------------------------

def is_member(db: Database, client_id: int, user_id: int) -> bool:
    return db.one("SELECT 1 FROM client_members_public WHERE client_id = ? AND user_id = ?",
                  (client_id, user_id)) is not None


def keep_pending(db: Database, client_id: int, user_id: int, envelope: dict, ttl_days: int = PENDING_ACTION_TTL_DAYS) -> int:
    now = int(time.time())
    return db.execute("INSERT INTO pending_actions (client_id, user_id, envelope, created_at, expires_at) "
                      "VALUES (?, ?, ?, ?, ?)",
                      (client_id, user_id, json.dumps(envelope), now, now + ttl_days * 86400)).lastrowid


def take_pending(db: Database, client_id: int) -> list[dict]:
    """Actions gardées pendant que le client était hors ligne, à livrer à la reconnexion."""
    now = int(time.time())
    with db.transaction():
        db.execute("DELETE FROM pending_actions WHERE expires_at < ?", (now,))
        rows = db.all("SELECT id, envelope FROM pending_actions WHERE client_id = ? ORDER BY id", (client_id,))
        db.execute("DELETE FROM pending_actions WHERE client_id = ?", (client_id,))
    return [json.loads(r["envelope"]) for r in rows]


# --- Suivis (plan v3 : une franchise, ou une seule œuvre) ------------------------------------------

def _flag(value) -> int:
    return 1 if value is True or value == 1 else 0


def set_subscriptions(db: Database, client_id: int, items: list) -> int:
    """Remplace ce que suit ce client : `{franchise_id, media_id (None = toute la franchise), lang,
    mode, include_films, include_ova}`. Retourne le nombre gardé."""
    clean = []
    for item in items[:2000]:
        if not isinstance(item, dict):
            continue
        franchise_id, media_id, lang = item.get("franchise_id"), item.get("media_id"), item.get("lang")
        mode = item.get("mode", "auto")
        if not isinstance(lang, str) or not (media_id is None or isinstance(media_id, int)):
            continue
        if media_id is None and not isinstance(franchise_id, int):
            continue
        clean.append({"franchise_id": None if media_id is not None else franchise_id, "media_id": media_id,
                      "lang": lang[:10], "mode": mode if mode in ("auto", "once") else "auto",
                      "include_films": _flag(item.get("include_films")), "include_ova": _flag(item.get("include_ova"))})
    now = int(time.time())
    with db.transaction():
        # « une fois » : la date d'ajout est celle où le serveur l'a vu la première fois (gardée ensuite).
        since = {(r["franchise_id"], r["media_id"], r["lang"], r["mode"]): r["since"] for r in db.all(
            "SELECT franchise_id, media_id, lang, mode, since FROM client_follows WHERE client_id = ?", (client_id,))}
        db.execute("DELETE FROM client_follows WHERE client_id = ?", (client_id,))
        kept = 0
        for row in clean:
            if row["media_id"] is not None:
                known = db.one("SELECT 1 FROM works WHERE media_id = ?", (row["media_id"],))
            else:
                known = db.one("SELECT 1 FROM franchises WHERE id = ?", (row["franchise_id"],))
            if known is None:
                continue
            key = (row["franchise_id"], row["media_id"], row["lang"], row["mode"])
            kept += db.execute(
                "INSERT OR IGNORE INTO client_follows (client_id, franchise_id, media_id, lang, mode, include_films, "
                "include_ova, since) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (client_id, row["franchise_id"], row["media_id"], row["lang"], row["mode"], row["include_films"],
                 row["include_ova"], since.get(key) or now)).rowcount
    return kept


# --- Numéros des œuvres d'une franchise (dossiers Plex, bibliothèque) ------------------------------

def work_numbers(db: Database, franchise_id: int) -> dict[int, tuple[str, int]]:
    """{media_id: (catégorie, numéro)} : saisons TV 1, 2, 3… par date de sortie, et de même pour
    les OAV, les spéciaux et les films. C'est la « Saison N » des dossiers Plex."""
    numbers, counters = {}, {}
    for w in db.all("SELECT media_id, kind FROM works WHERE franchise_id = ? AND variant_of IS NULL "
                    "ORDER BY start_date IS NULL, start_date, media_id", (franchise_id,)):
        counters[w["kind"]] = counters.get(w["kind"], 0) + 1
        numbers[w["media_id"]] = (w["kind"], counters[w["kind"]])
    return numbers


# --- Bibliothèque des clients (D55) -----------------------------------------------------------------

MAX_LOOKUP = 200


def library_lookup(db: Database, anilist_ids) -> dict:
    """ID AniList trouvés dans les bibliothèques d'un client -> franchise, œuvre reconnue et épisodes
    de toute la franchise ({ID: {...}} ; un ID inconnu n'est pas dans la réponse).
    Le client n'envoie que des ID : les noms de ses dossiers ne quittent pas sa machine."""
    out, by_franchise = {}, {}
    for anilist_id in [i for i in anilist_ids if isinstance(i, int) and not isinstance(i, bool)][:MAX_LOOKUP]:
        work = db.one("SELECT franchise_id FROM works WHERE media_id = ?", (anilist_id,))
        if work is None:
            continue
        franchise_id = work["franchise_id"]
        numbers = work_numbers(db, franchise_id)
        if franchise_id not in by_franchise:
            seasons = []
            for media_id, (kind, number) in numbers.items():
                episodes = [[e["number"], e["id"]] for e in db.all(
                    "SELECT id, number FROM work_episodes WHERE media_id = ? ORDER BY number", (media_id,))]
                seasons.append({"kind": kind, "number": number, "media_id": media_id, "episodes": episodes})
            by_franchise[franchise_id] = seasons
        kind, number = numbers.get(anilist_id, ("tv", 1))
        out[str(anilist_id)] = {"franchise_id": franchise_id, "matched": {"kind": kind, "number": number},
                                "seasons": by_franchise[franchise_id]}
    return out


# --- Épisodes prêts --------------------------------------------------------------------------------

def _episode_payload(db: Database, row, numbers: dict) -> dict:
    kind, number = numbers.get(row["media_id"], (row["kind"], 1))
    series = row["franchise_title"]
    if row["variant_of"]:
        # Variante (mini-épisodes, Kai…) : une série à part dans Plex, « Titre (Mini-épisodes) / Season 01 ».
        kind, number, series = "tv", 1, f"{row['franchise_title']} ({row['variant_label'] or 'Variante'})"
    label = f"{KIND_LABELS.get(kind, 'Saison')} {number}"
    return {
        "id": row["id"], "franchise_id": row["franchise_id"], "media_id": row["media_id"],
        "series_title": series, "season_number": number,
        "episode_number": row["number"], "episode_title": row["title"] or "",
        "lang": row["lang"], "year": row["franchise_year"] or 0,
        # Catégorie (tv / ova / film / special), « OAV 1 », et le titre propre de l'OAV / du film.
        "season_kind": kind, "season_label": label,
        "season_title": series if row["variant_of"] else (row["work_title"] or row["franchise_title"]),
        "season_year": row["work_year"] or row["franchise_year"] or 0,
    }


KIND_LABELS = {"tv": "Saison", "ova": "OAV", "special": "Spécial", "film": "Film"}


def jobs_for_client(db: Database, client_id: int, since: int = 0) -> list[dict]:
    """Épisodes des œuvres suivies qui ont au moins une URL envoyable (note > 0), avec leurs URL.

    Une franchise suivie = ses saisons TV, plus ses films et / ou ses OAV / spéciaux si les cases
    sont cochées (y compris ce qui sortira plus tard). `since` : seulement les épisodes qui ont une
    URL apparue depuis ce moment (envoi incrémental)."""
    rows = db.all(
        "SELECT DISTINCT we.id, we.number, we.title, w.media_id, w.kind, w.franchise_id, cf.lang, "
        "w.variant_of, w.variant_label, "
        "f.title AS franchise_title, fm.year AS franchise_year, wm.year AS work_year, "
        "COALESCE(wm.title_english, wm.title_romaji) AS work_title "
        "FROM client_follows cf "
        "JOIN works w ON (cf.media_id = w.media_id) OR (cf.media_id IS NULL AND cf.franchise_id = w.franchise_id "
        "  AND w.variant_of IS NULL AND (w.kind = 'tv' OR (w.kind = 'film' AND cf.include_films = 1) "
        "       OR (w.kind IN ('ova', 'special') AND cf.include_ova = 1))) "
        "JOIN franchises f ON f.id = w.franchise_id LEFT JOIN anilist_media fm ON fm.id = f.cover_media_id "
        "LEFT JOIN anilist_media wm ON wm.id = w.media_id "
        "JOIN work_episodes we ON we.media_id = w.media_id "
        "JOIN player_urls pu ON pu.episode_id = we.id AND pu.lang = cf.lang AND pu.status = 'ok' AND pu.score > 0 "
        "WHERE cf.client_id = ? AND f.hidden = 0 AND pu.first_seen >= ? "
        # « une fois » : seulement les épisodes qui existaient (dans cette langue) quand l'anime a été ajouté.
        "AND (cf.mode = 'auto' OR EXISTS (SELECT 1 FROM player_urls x WHERE x.episode_id = we.id "
        "AND x.lang = cf.lang AND x.first_seen <= cf.since)) "
        "ORDER BY w.franchise_id, w.kind != 'tv', w.start_date, we.number", (client_id, since))
    from apps.server.core.sites import urls_for_episode
    jobs, numbers = [], {}
    for row in rows:
        if row["franchise_id"] not in numbers:
            numbers[row["franchise_id"]] = work_numbers(db, row["franchise_id"])
        links = [{"id": u["id"], "url": u["url"], "host": u["host"], "score": u["score"]}
                 for u in urls_for_episode(db, row["id"], row["lang"], MAX_LINKS_PER_JOB)]
        if links:
            jobs.append({"episode": _episode_payload(db, row, numbers[row["franchise_id"]]), "links": links})
    return jobs


def send_jobs(db: Database, hub, client_id: int, since: int = 0) -> int:
    jobs = jobs_for_client(db, client_id, since)
    for job in jobs:
        if not hub.send(client_id, "job", episode=job["episode"], links=job["links"]):
            break
    return len(jobs)


# --- Note des URL (D29) ----------------------------------------------------------------------------

# Raisons d'échec de mp4mdl 0.2.0 qui veulent dire « cette URL ne marche plus ». Les autres
# (coupure réseau, blocage, disque plein…) ne disent rien sur l'URL : pas de vote contre elle.
DEAD_REASONS = {"not_found", "no_video"}


def record_link_result(db: Database, client_id: int, link_id: int, ok: bool, reason: str | None = None) -> int | None:
    """Un vote par client et par URL : un nouveau vote du même client remplace l'ancien.
    La note reste entre 0 et 10 ; à 0, l'URL n'est plus envoyée. Un échec ne compte que si le
    client dit que l'URL est morte (ou s'il ne donne pas de raison). Retourne la nouvelle note."""
    if not ok and reason is not None and reason not in DEAD_REASONS:
        return None
    vote = 1 if ok else -1
    now = int(time.time())
    with db.transaction():
        url = db.one("SELECT score FROM player_urls WHERE id = ?", (link_id,))
        if url is None:
            return None
        previous = db.one("SELECT vote FROM player_votes WHERE url_id = ? AND client_id = ?", (link_id, client_id))
        delta = vote - (previous["vote"] if previous else 0)
        db.execute("INSERT INTO player_votes (url_id, client_id, vote, ts) VALUES (?, ?, ?, ?) "
                   "ON CONFLICT(url_id, client_id) DO UPDATE SET vote = excluded.vote, ts = excluded.ts",
                   (link_id, client_id, vote, now))
        score = max(0, min(10, url["score"] + delta))
        db.execute(f"UPDATE player_urls SET score = ?, {'last_ok' if ok else 'last_fail'} = ? WHERE id = ?",
                   (score, now, link_id))
    return score


class JobDispatcher:
    """Toutes les minutes : envoie aux clients connectés les épisodes devenus prêts depuis le dernier passage."""

    def __init__(self, db: Database, hub, interval: int = 60):
        self.db = db
        self.hub = hub
        self.interval = interval
        self.stop = threading.Event()
        self._last: dict[int, int] = {}

    def run_once(self) -> None:
        now = int(time.time())
        for client_id in self.hub.online_ids():
            since = self._last.get(client_id, now - self.interval * 2)
            try:
                count = send_jobs(self.db, self.hub, client_id, since)
                if count:
                    log.info("Client #%s : %d nouvel(s) épisode(s) prêt(s) envoyé(s)", client_id, count)
            except Exception:
                log.exception("Envoi des jobs au client %s", client_id)
            self._last[client_id] = now

    def start(self) -> None:
        def loop():
            while not self.stop.wait(self.interval):
                self.run_once()
        threading.Thread(target=loop, name="job-dispatcher", daemon=True).start()
