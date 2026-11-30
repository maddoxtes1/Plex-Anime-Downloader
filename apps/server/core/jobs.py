"""Côté serveur des téléchargements (phase 7, D5 / D19 / D29).

Le serveur ne garde pas la file des clients (elle vit sur le client). Il :
- relaie les actions signées des utilisateurs (et les garde si le client est hors ligne) ;
- connaît les séries suivies par chaque client (abonnements, sans savoir qui les a demandées) ;
- envoie au client les épisodes qui ont des liens prêts (le client ignore ceux qu'il a déjà) ;
- met à jour la note des liens d'après les résultats des clients (un vote par client et par lien).
"""
from __future__ import annotations

import json
import threading
import time

from apps.server.core.catalog import visible_season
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


# --- Abonnements -----------------------------------------------------------------------------

def set_subscriptions(db: Database, client_id: int, items: list) -> int:
    """Remplace les séries suivies par ce client. Retourne le nombre gardé."""
    clean = []
    for item in items[:2000]:
        if not isinstance(item, dict):
            continue
        series_id, season_id, lang = item.get("series_id"), item.get("season_id"), item.get("lang")
        mode = item.get("mode", "auto")
        if not isinstance(series_id, int) or not isinstance(lang, str) or not (season_id is None or isinstance(season_id, int)):
            continue
        clean.append((client_id, series_id, season_id, lang[:10], mode if mode in ("auto", "once") else "auto"))
    now = int(time.time())
    with db.transaction():
        # « une fois » : la date d'ajout est celle où le serveur l'a vu la première fois (gardée ensuite).
        since = {(r["series_id"], r["season_id"], r["lang"], r["mode"]): r["since"] for r in db.all(
            "SELECT series_id, season_id, lang, mode, since FROM client_subscriptions WHERE client_id = ?", (client_id,))}
        db.execute("DELETE FROM client_subscriptions WHERE client_id = ?", (client_id,))
        for row in clean:
            if db.one("SELECT 1 FROM series WHERE id = ?", (row[1],)) is not None:
                db.execute("INSERT OR IGNORE INTO client_subscriptions (client_id, series_id, season_id, lang, mode, since) "
                           "VALUES (?, ?, ?, ?, ?, ?)", (*row, since.get(row[1:]) or now))
    return len(clean)


# --- Jobs ------------------------------------------------------------------------------------

MAX_LOOKUP = 200


def library_lookup(db: Database, anilist_ids) -> dict:
    """D55 : ID AniList trouvés dans les bibliothèques d'un client -> série du catalogue, saison reconnue
    et épisodes de la série ({ID: {...}} ; un ID absent du catalogue n'est pas dans la réponse).
    Le client n'envoie que des ID : les noms de ses dossiers ne quittent pas sa machine."""
    out, by_series = {}, {}
    for anilist_id in [i for i in anilist_ids if isinstance(i, int) and not isinstance(i, bool)][:MAX_LOOKUP]:
        row = db.one("SELECT s.series_id, s.kind, s.number FROM seasons s WHERE s.anilist_id = ? "
                     "AND s.anilist_status IN ('matched', 'manual') AND s.hidden = 0 "
                     "ORDER BY s.kind != 'tv', s.number LIMIT 1", (anilist_id,))
        if row is None:
            continue
        series_id = row["series_id"]
        if series_id not in by_series:
            seasons = []
            for season in db.all("SELECT id, kind, number FROM seasons WHERE series_id = ? AND hidden = 0 "
                                 "ORDER BY kind, number", (series_id,)):
                episodes = [[e["number"], e["id"]] for e in db.all(
                    "SELECT id, number FROM episodes WHERE season_id = ? ORDER BY number", (season["id"],))]
                seasons.append({"kind": season["kind"], "number": season["number"], "episodes": episodes})
            by_series[series_id] = seasons
        out[str(anilist_id)] = {"series_id": series_id, "matched": {"kind": row["kind"], "number": row["number"]},
                                "seasons": by_series[series_id]}
    return out


def _episode_payload(db: Database, episode) -> dict:
    return {
        "id": episode["id"], "series_id": episode["series_id"], "season_id": episode["season_id"],
        "series_title": episode["series_title"], "season_number": episode["season_number"],
        "episode_number": episode["number"], "episode_title": episode["title"] or "",
        "lang": episode["lang"], "year": episode["year"] or 0,
        # D53 : catégorie (tv / ova / film / special), « OAV 1 », et le titre propre de l'OAV / du film.
        "season_kind": episode["season_kind"], "season_label": episode["season_label"],
        "season_title": episode["season_title"] or episode["series_title"],
        "season_year": episode["season_year"] or episode["year"] or 0,
    }


def jobs_for_client(db: Database, client_id: int, since: int = 0) -> list[dict]:
    """Épisodes des séries suivies qui ont au moins un lien prêt (note > 0), avec leurs liens triés.

    `since` : seulement les épisodes dont un lien a été résolu depuis ce moment (envoi incrémental).
    """
    episodes = db.all(
        "SELECT DISTINCT e.id, e.number, e.title, s.id AS season_id, s.number AS season_number, "
        "s.kind AS season_kind, s.label AS season_label, "
        "COALESCE(m.title_english, m.title_romaji) AS season_title, m.year AS season_year, "
        "sr.id AS series_id, sr.title AS series_title, sr.year, cs.lang "
        "FROM client_subscriptions cs JOIN series sr ON sr.id = cs.series_id "
        "JOIN seasons s ON s.series_id = sr.id AND (cs.season_id IS NULL OR cs.season_id = s.id) "
        "LEFT JOIN anilist_media m ON m.id = s.anilist_id "
        "JOIN episodes e ON e.season_id = s.id "
        "JOIN episode_links el ON el.episode_id = e.id AND el.lang = cs.lang AND el.status = 'ok' AND el.score > 0 "
        f"WHERE cs.client_id = ? AND {visible_season('s')} AND IFNULL(el.resolved_at, 0) >= ? "
        # « une fois » : seulement les épisodes qui existaient (dans cette langue) quand l'anime a été ajouté.
        "AND (cs.mode = 'auto' OR EXISTS (SELECT 1 FROM episode_links x WHERE x.episode_id = e.id "
        "AND x.lang = cs.lang AND x.created_at <= cs.since)) "
        "ORDER BY sr.id, s.number, e.number", (client_id, since))
    jobs = []
    for episode in episodes:
        links = db.all("SELECT id, url, host, score FROM episode_links WHERE episode_id = ? AND lang = ? "
                       "AND status = 'ok' AND score > 0 ORDER BY score DESC, last_ok DESC, id LIMIT ?",
                       (episode["id"], episode["lang"], MAX_LINKS_PER_JOB))
        jobs.append({"episode": _episode_payload(db, episode), "links": [dict(l) for l in links]})
    return jobs


def send_jobs(db: Database, hub, client_id: int, since: int = 0) -> int:
    jobs = jobs_for_client(db, client_id, since)
    for job in jobs:
        if not hub.send(client_id, "job", episode=job["episode"], links=job["links"]):
            break
    return len(jobs)


# --- Note des liens (D29) -----------------------------------------------------------------------

def record_link_result(db: Database, client_id: int, link_id: int, ok: bool) -> int | None:
    """Un vote par client et par lien : un nouveau vote du même client remplace l'ancien.
    La note reste entre 0 et 10 ; à 0, le lien n'est plus envoyé. Retourne la nouvelle note."""
    vote = 1 if ok else -1
    now = int(time.time())
    with db.transaction():
        link = db.one("SELECT score FROM episode_links WHERE id = ?", (link_id,))
        if link is None:
            return None
        previous = db.one("SELECT vote FROM link_votes WHERE link_id = ? AND client_id = ?", (link_id, client_id))
        delta = vote - (previous["vote"] if previous else 0)
        db.execute("INSERT INTO link_votes (link_id, client_id, vote, ts) VALUES (?, ?, ?, ?) "
                   "ON CONFLICT(link_id, client_id) DO UPDATE SET vote = excluded.vote, ts = excluded.ts",
                   (link_id, client_id, vote, now))
        score = max(0, min(10, link["score"] + delta))
        db.execute(f"UPDATE episode_links SET score = ?, {'last_ok' if ok else 'last_fail'} = ? WHERE id = ?",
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
