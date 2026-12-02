"""Infos publiques du catalogue pour les pages d'un client (téléchargements, historique, suivis).

Le client ne donne que des ID (épisodes, franchises, œuvres) ; le serveur répond avec ce que tout
le monde peut voir au catalogue : titre, image, « Saison 2 », prochaine sortie au planning.
"""
from __future__ import annotations

import time

from apps.server.core.jobs import KIND_LABELS, work_numbers
from apps.shared.db import Database

MAX_IDS = 500


def _ids(values) -> list[int]:
    out = []
    for v in values or []:
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n not in out:
            out.append(n)
    return out[:MAX_IDS]


def _label(kind: str, number: int, variant_label: str | None) -> str:
    return variant_label or f"{KIND_LABELS.get(kind, 'Saison')} {number}"


def works(db: Database, media_ids) -> dict[int, dict]:
    """Œuvre -> {franchise_id, kind, label (« Saison 2 », « OAV 1 », « Version Kai »), title}."""
    out, numbers = {}, {}
    for media_id in _ids(media_ids):
        w = db.one("SELECT w.media_id, w.kind, w.franchise_id, w.variant_of, w.variant_label, w.manual_title, "
                   "m.title_english, m.title_romaji, m.cover_url FROM works w "
                   "LEFT JOIN anilist_media m ON m.id = w.media_id WHERE w.media_id = ?", (media_id,))
        if w is None:
            continue
        if w["franchise_id"] not in numbers:
            numbers[w["franchise_id"]] = work_numbers(db, w["franchise_id"])
        kind, number = numbers[w["franchise_id"]].get(media_id, (w["kind"], 1))
        out[media_id] = {"franchise_id": w["franchise_id"], "kind": w["kind"],
                         "label": _label(kind, number, w["variant_label"] if w["variant_of"] else None),
                         "title": w["manual_title"] or w["title_english"] or w["title_romaji"],
                         "cover": w["cover_url"]}
    return out


def episodes(db: Database, episode_ids) -> dict[int, dict]:
    """Épisode -> {franchise_id, media_id, number, label de son œuvre}."""
    out, media = {}, set()
    rows = []
    for episode_id in _ids(episode_ids):
        row = db.one("SELECT id, media_id, number FROM work_episodes WHERE id = ?", (episode_id,))
        if row is not None:
            rows.append(row)
            media.add(row["media_id"])
    described = works(db, media)
    for row in rows:
        w = described.get(row["media_id"])
        if w is not None:
            out[row["id"]] = {"franchise_id": w["franchise_id"], "media_id": row["media_id"], "number": row["number"],
                              "kind": w["kind"], "label": w["label"], "cover": w["cover"], "title": w["title"]}
    return out


def franchises(db: Database, franchise_ids, now: int | None = None) -> dict[int, dict]:
    """Franchise -> {title, cover, next: prochaine sortie au planning (jour, heure, langue) ou None}."""
    now = int(time.time()) if now is None else now
    out = {}
    for franchise_id in _ids(franchise_ids):
        f = db.one("SELECT f.id, f.title, m.cover_url FROM franchises f LEFT JOIN anilist_media m "
                   "ON m.id = f.cover_media_id WHERE f.id = ?", (franchise_id,))
        if f is None:
            continue
        plan = db.all("SELECT p.weekday, p.release_ts, p.lang, p.episode, p.season_label FROM planning p "
                      "JOIN site_pages sp ON sp.id = p.site_page_id WHERE sp.franchise_id = ? "
                      "ORDER BY p.release_ts IS NULL, p.release_ts", (franchise_id,))
        upcoming = [p for p in plan if p["release_ts"] and p["release_ts"] >= now - 3600] or plan
        nxt = upcoming[0] if upcoming else None
        out[franchise_id] = {"title": f["title"], "cover": f["cover_url"],
                             "next": {"weekday": nxt["weekday"], "ts": nxt["release_ts"], "lang": nxt["lang"],
                                      "episode": nxt["episode"]} if nxt else None}
    return out


def describe_jobs(db: Database, jobs: list[dict]) -> list[dict]:
    """Téléchargements en direct + titre, image, « Saison 1 · Épisode 5 »."""
    eps = episodes(db, [j.get("episode_id") for j in jobs])
    fr = franchises(db, {e["franchise_id"] for e in eps.values()})
    out = []
    for job in jobs:
        e = eps.get(job.get("episode_id"))
        f = fr.get(e["franchise_id"]) if e else None
        out.append({**job, "episode": e, "franchise": f,
                    "cover": (e and e["cover"]) or (f and f["cover"])})
    return out


# --- Approbation des bibliothèques : recherche et épisodes -------------------------------------------

def franchise_works(db: Database, franchise_id: int) -> dict | None:
    """Une franchise du catalogue avec ses œuvres (« Saison 1 »…, nombre d'épisodes) et, pour chacune,
    ses versions (variantes : Kai, sans fillers, mini-épisodes…)."""
    f = db.one("SELECT f.id, f.title, m.cover_url FROM franchises f LEFT JOIN anilist_media m "
               "ON m.id = f.cover_media_id WHERE f.id = ? AND f.hidden = 0", (franchise_id,))
    if f is None:
        return None
    count = lambda media_id: db.one("SELECT COUNT(*) AS n FROM work_episodes WHERE media_id = ?", (media_id,))["n"]
    numbers = work_numbers(db, franchise_id)
    rows = db.all("SELECT w.media_id, w.kind, w.variant_of, w.variant_label, w.manual_title, m.title_english, "
                  "m.title_romaji FROM works w LEFT JOIN anilist_media m ON m.id = w.media_id WHERE w.franchise_id = ?",
                  (franchise_id,))
    variants: dict[int, list] = {}
    for w in rows:
        if w["variant_of"]:
            variants.setdefault(w["variant_of"], []).append(
                {"media_id": w["media_id"], "label": w["variant_label"] or "Variante", "count": count(w["media_id"])})
    works_out = []
    for media_id, (kind, number) in numbers.items():
        w = next(r for r in rows if r["media_id"] == media_id)
        works_out.append({"media_id": media_id, "kind": kind, "number": number, "label": _label(kind, number, None),
                          "title": w["manual_title"] or w["title_english"] or w["title_romaji"],
                          "count": count(media_id), "variants": variants.get(media_id, [])})
    return {"franchise_id": f["id"], "title": f["title"], "cover": f["cover_url"], "works": works_out}


def search_catalog(db: Database, text: str, limit: int = 8) -> list[dict]:
    """Franchises du catalogue dont le titre (ou celui d'une de leurs œuvres) contient le texte."""
    text = (text or "").strip()[:100]
    if len(text) < 2:
        return []
    # « Bleach Kai » : rien avec tout le texte -> on réessaie avec un mot de moins à la fin.
    words, ids = text.split(), []
    for size in range(len(words), 0, -1):
        part = " ".join(words[:size])
        if len(part) < 2:
            break
        like = f"%{part}%"
        ids = [r["id"] for r in db.all(
            "SELECT DISTINCT f.id FROM franchises f LEFT JOIN works w ON w.franchise_id = f.id "
            "LEFT JOIN anilist_media m ON m.id = w.media_id WHERE f.hidden = 0 AND (f.title LIKE ? OR m.title_english LIKE ? "
            "OR m.title_romaji LIKE ?) ORDER BY f.title LIKE ? DESC, length(f.title) LIMIT ?",
            (like, like, like, f"{part}%", limit))]
        if ids:
            break
    return [w for w in (franchise_works(db, i) for i in ids) if w]


def search_anilist(db: Database, client, text: str) -> list[dict]:
    """Recherche AniList (avec le cache du serveur) ; chaque résultat dit s'il est déjà au catalogue."""
    from apps.server.core.anilist import cached_search
    text = (text or "").strip()[:100]
    if len(text) < 2:
        return []
    out = []
    for media_id in cached_search(db, client, text)[:10]:
        m = db.one("SELECT * FROM anilist_media WHERE id = ?", (media_id,))
        if m is None:
            continue
        work = db.one("SELECT franchise_id FROM works WHERE media_id = ?", (media_id,))
        out.append({"id": media_id, "title": m["title_english"] or m["title_romaji"], "cover": m["cover_url"],
                    "format": m["format"], "year": m["year"], "episodes": m["episodes"],
                    "franchise_id": work["franchise_id"] if work else None})
    return out


def episodes_of_works(db: Database, media_ids) -> dict[str, dict]:
    """Pour le client (répartition d'un dossier) : œuvre -> franchise et épisodes [[numéro, id], ...]."""
    out = {}
    for media_id in _ids(media_ids):
        w = db.one("SELECT franchise_id FROM works WHERE media_id = ?", (media_id,))
        if w is None:
            continue
        out[str(media_id)] = {"franchise_id": w["franchise_id"], "episodes": [
            [e["number"], e["id"]] for e in db.all("SELECT id, number FROM work_episodes WHERE media_id = ? "
                                                   "ORDER BY number", (media_id,))]}
    return out
