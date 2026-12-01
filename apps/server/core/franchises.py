"""Plan v3 : franchises construites à partir des relations AniList.

- Une **œuvre** (`works`) = une fiche AniList. Une **franchise** = toutes les œuvres reliées par les
  relations qui fusionnent (MERGE_RELATIONS), **fusionnées automatiquement**.
- Si une œuvre relie deux franchises existantes, elles deviennent une seule franchise (la plus
  ancienne garde son ID : les pages de site et les suivis des clients restent valides).
- Une œuvre placée à la main (`works.detached = 1`) n'est plus jamais déplacée, et le parcours des
  relations ne passe pas par elle.
- Pas de séparation automatique : si AniList retire une relation, la franchise reste groupée
  (une séparation se fait à la main, en détachant l'œuvre).
- Titre et affiche : ceux de la première saison TV sortie, sinon de la première œuvre, sauf
  si l'admin les a choisis (`title_locked`).
"""
from __future__ import annotations

import json
import time

from apps.server.core.anilist import DETAILS_VERSION, AniListClient, best_title, save_media
from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("franchises")

# Relations AniList qui veulent dire « même histoire » (plan v3 § 2, décidé le 2026-11-30).
# Jamais : CHARACTER (crossovers), ADAPTATION / SOURCE (manga, roman), OTHER.
MERGE_RELATIONS = frozenset({
    "PREQUEL", "SEQUEL", "PARENT", "SIDE_STORY", "SPIN_OFF", "ALTERNATIVE",
    "SUMMARY", "COMPILATION", "CONTAINS",
})

FORMAT_KINDS = {"TV": "tv", "TV_SHORT": "tv", "ONA": "tv", "MOVIE": "film", "OVA": "ova",
                "SPECIAL": "special", "MUSIC": "special"}

# Garde-fou : une franchise plus grosse que ça est coupée (et signalée dans les logs).
MAX_FRANCHISE_SIZE = 500
REFRESH_AFTER = 7 * 24 * 3600     # relire les relations d'une œuvre au plus une fois par semaine


def kind_for_format(fmt: str | None) -> str:
    return FORMAT_KINDS.get(fmt or "", "tv")


def merge_neighbours(media_row) -> list[int]:
    """Voisins d'une fiche par les relations qui fusionnent (fiche de `anilist_media`)."""
    try:
        relations = json.loads(media_row["relations"] or "[]")
    except (TypeError, ValueError):
        return []
    return [r["id"] for r in relations if r.get("type") in MERGE_RELATIONS and r.get("id")]


# --- Cache AniList ------------------------------------------------------------------------------

def _needs_fetch(row, now: int) -> bool:
    return (row is None or row["relations"] is None or (row["details_version"] or 0) < DETAILS_VERSION
            or now - (row["updated_at"] or 0) > REFRESH_AFTER)


def fetch_missing(db: Database, client: AniListClient, ids, now: int | None = None, force: bool = False) -> None:
    """Charge depuis AniList les fiches absentes, trop vieilles ou sans relations (par paquets de 50)."""
    now = now or int(time.time())
    missing = []
    for media_id in dict.fromkeys(ids):
        if media_id is None or media_id < 0:
            continue
        row = db.one("SELECT relations, details_version, updated_at FROM anilist_media WHERE id = ?", (media_id,))
        if force or _needs_fetch(row, now):
            missing.append(media_id)
    for start in range(0, len(missing), 50):
        for media in client.media_batch(missing[start:start + 50]):
            save_media(db, media, now)


# --- Parcours des relations ---------------------------------------------------------------------

def component(db: Database, client: AniListClient | None, seed: int, now: int | None = None) -> list[int]:
    """Toutes les œuvres reliées à `seed` par les relations qui fusionnent.

    On ne traverse pas une œuvre détachée (placée à la main). Si `client` est fourni, les fiches
    manquantes sont chargées depuis AniList au fur et à mesure ; sinon seul le cache est utilisé.
    """
    seen = {seed}
    order = [seed]
    frontier = [seed]
    while frontier and len(seen) < MAX_FRANCHISE_SIZE:
        if client is not None:
            fetch_missing(db, client, frontier, now)
        nxt = []
        for media_id in frontier:
            if media_id != seed and _is_detached(db, media_id):
                continue
            row = db.one("SELECT relations FROM anilist_media WHERE id = ?", (media_id,))
            if row is None:
                continue
            for other in merge_neighbours(row):
                if other in seen or _is_detached(db, other):
                    continue
                seen.add(other)
                order.append(other)
                nxt.append(other)
        frontier = nxt
    if len(seen) >= MAX_FRANCHISE_SIZE:
        log.warning("Franchise de %s coupée à %s œuvres", seed, MAX_FRANCHISE_SIZE)
    # Une fiche qu'AniList ne connaît pas (supprimée) n'entre pas dans la franchise.
    return [m for m in order if db.one("SELECT 1 FROM anilist_media WHERE id = ?", (m,)) or m == seed]


def _is_detached(db: Database, media_id: int) -> bool:
    row = db.one("SELECT detached FROM works WHERE media_id = ?", (media_id,))
    return bool(row and row["detached"])


# --- Placement ------------------------------------------------------------------------------------

def _upsert_work(db: Database, media_id: int, franchise_id: int, now: int) -> None:
    media = db.one("SELECT format, start_date, episodes FROM anilist_media WHERE id = ?", (media_id,))
    kind = kind_for_format(media["format"] if media else None)
    db.execute(
        "INSERT INTO works (media_id, franchise_id, kind, start_date, episodes_expected, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(media_id) DO UPDATE SET "
        "franchise_id = CASE WHEN works.detached THEN works.franchise_id ELSE excluded.franchise_id END, "
        "kind = CASE WHEN works.manual_title IS NULL THEN excluded.kind ELSE works.kind END, "
        "start_date = COALESCE(excluded.start_date, works.start_date), "
        "episodes_expected = COALESCE(excluded.episodes_expected, works.episodes_expected), "
        "updated_at = excluded.updated_at",
        (media_id, franchise_id, kind, media["start_date"] if media else None,
         media["episodes"] if media else None, now, now))


def merge_franchises(db: Database, keep: int, others, user_id: int | None = None, now: int | None = None) -> None:
    """Fusionne `others` dans `keep` : œuvres, pages de site, suivis des clients, puis supprime les autres."""
    now = now or int(time.time())
    for other in others:
        if other == keep:
            continue
        moved = [r["media_id"] for r in db.all("SELECT media_id FROM works WHERE franchise_id = ?", (other,))]
        db.execute("UPDATE works SET franchise_id = ?, updated_at = ? WHERE franchise_id = ?", (keep, now, other))
        db.execute("UPDATE site_pages SET franchise_id = ? WHERE franchise_id = ?", (keep, other))
        # Suivis : un client qui suivait les deux franchises garde un seul suivi par langue,
        # avec les cases films / OAV cochées si l'un des deux les avait.
        for follow in db.all("SELECT * FROM client_follows WHERE franchise_id = ?", (other,)):
            existing = db.one("SELECT id FROM client_follows WHERE client_id = ? AND franchise_id = ? AND lang = ?",
                              (follow["client_id"], keep, follow["lang"]))
            if existing:
                db.execute("UPDATE client_follows SET include_films = MAX(include_films, ?), "
                           "include_ova = MAX(include_ova, ?), since = MIN(since, ?) WHERE id = ?",
                           (follow["include_films"], follow["include_ova"], follow["since"], existing["id"]))
                db.execute("DELETE FROM client_follows WHERE id = ?", (follow["id"],))
            else:
                db.execute("UPDATE client_follows SET franchise_id = ? WHERE id = ?", (keep, follow["id"]))
        old = db.one("SELECT title, hidden, title_locked, cover_media_id FROM franchises WHERE id = ?", (other,))
        db.execute("INSERT INTO franchise_edits (action, franchise_id, old_value, new_value, user_id, ts) "
                   "VALUES ('merge', ?, ?, ?, ?, ?)",
                   (keep, json.dumps({"franchise_id": other, **(dict(old) if old else {}), "works": moved}),
                    json.dumps({"franchise_id": keep}), user_id, now))
        db.execute("DELETE FROM franchises WHERE id = ?", (other,))
        log.info("Franchise %s fusionnée dans %s (%s œuvre(s))", other, keep, len(moved))


def place(db: Database, media_ids, now: int | None = None) -> int:
    """Range des œuvres reliées dans une seule franchise (créée ou fusionnée). Retourne son ID."""
    now = now or int(time.time())
    media_ids = list(dict.fromkeys(media_ids))
    placeholders = ",".join("?" * len(media_ids))
    franchises = [r["franchise_id"] for r in db.all(
        f"SELECT DISTINCT franchise_id FROM works WHERE media_id IN ({placeholders}) AND detached = 0 "
        "ORDER BY franchise_id", media_ids)]
    if franchises:
        franchise_id = franchises[0]                       # la plus ancienne garde son ID
        merge_franchises(db, franchise_id, franchises[1:], now=now)
    else:
        franchise_id = db.execute("INSERT INTO franchises (title, created_at, updated_at) VALUES ('?', ?, ?)",
                                  (now, now)).lastrowid
    for media_id in media_ids:
        _upsert_work(db, media_id, franchise_id, now)
    refresh_display(db, franchise_id, now)
    return franchise_id


def refresh_display(db: Database, franchise_id: int, now: int | None = None) -> None:
    """Titre et affiche : première saison TV sortie, sinon première œuvre (sauf choix de l'admin)."""
    now = now or int(time.time())
    franchise = db.one("SELECT title_locked FROM franchises WHERE id = ?", (franchise_id,))
    if franchise is None or franchise["title_locked"]:
        return
    first = db.one(
        "SELECT w.media_id, w.manual_title, m.title_english, m.title_romaji, m.title_native FROM works w "
        "LEFT JOIN anilist_media m ON m.id = w.media_id WHERE w.franchise_id = ? "
        "ORDER BY w.variant_of IS NOT NULL, w.kind != 'tv', w.start_date IS NULL, w.start_date, w.media_id LIMIT 1",
        (franchise_id,))
    if first is None:
        return
    title = first["manual_title"] or best_title(first) or f"AniList {first['media_id']}"
    db.execute("UPDATE franchises SET title = ?, cover_media_id = ?, updated_at = ? WHERE id = ?",
               (title, first["media_id"], now, franchise_id))


def build(db: Database, client: AniListClient | None, media_id: int, now: int | None = None) -> int:
    """Point d'entrée : l'œuvre `media_id` et toute sa franchise, chargées depuis AniList si besoin.
    Retourne l'ID de la franchise. Une œuvre détachée reste dans sa franchise actuelle."""
    now = now or int(time.time())
    with db.transaction():
        work = db.one("SELECT franchise_id, detached FROM works WHERE media_id = ?", (media_id,))
        if work and work["detached"]:
            if client is not None:
                fetch_missing(db, client, [media_id], now)
            _upsert_work(db, media_id, work["franchise_id"], now)
            refresh_display(db, work["franchise_id"], now)
            return work["franchise_id"]
    ids = component(db, client, media_id, now)            # appels AniList hors transaction
    with db.transaction():
        return place(db, ids, now)


def refresh_some(db: Database, client: AniListClient, limit: int = 50, now: int | None = None) -> int:
    """Recalcul périodique : relit les relations des œuvres les plus anciennes (nouvelles suites,
    nouvelles relations) et range ce qui a changé. Retourne le nombre d'œuvres relues."""
    now = now or int(time.time())
    rows = db.all(
        "SELECT w.media_id FROM works w LEFT JOIN anilist_media m ON m.id = w.media_id "
        "WHERE w.media_id > 0 AND w.detached = 0 AND (m.id IS NULL OR m.updated_at < ? OR m.details_version < ?) "
        "ORDER BY IFNULL(m.updated_at, 0) LIMIT ?", (now - REFRESH_AFTER, DETAILS_VERSION, limit))
    ids = [r["media_id"] for r in rows]
    if not ids:
        return 0
    fetch_missing(db, client, ids, now, force=True)
    done = set()
    for media_id in ids:
        if media_id in done:
            continue
        ids_in_franchise = component(db, client, media_id, now)
        done.update(ids_in_franchise)
        with db.transaction():
            place(db, ids_in_franchise, now)
    return len(ids)


# --- Gestes à la main (plan v3 § 6), avec historique et annulation -------------------------------

def _edit(db: Database, action: str, franchise_id, media_id, old, new, user_id, now) -> int:
    return db.execute(
        "INSERT INTO franchise_edits (action, franchise_id, media_id, old_value, new_value, user_id, ts) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (action, franchise_id, media_id, json.dumps(old), json.dumps(new), user_id, now)).lastrowid


def detach(db: Database, media_id: int, user_id: int | None, now: int | None = None) -> int:
    """Sort une œuvre de sa franchise : elle forme sa propre franchise et n'en bouge plus."""
    now = now or int(time.time())
    with db.transaction():
        work = db.one("SELECT franchise_id, detached FROM works WHERE media_id = ?", (media_id,))
        if work is None:
            raise ValueError("œuvre inconnue")
        new_id = db.execute("INSERT INTO franchises (title, created_at, updated_at) VALUES ('?', ?, ?)",
                            (now, now)).lastrowid
        db.execute("UPDATE works SET franchise_id = ?, detached = 1, updated_at = ? WHERE media_id = ?",
                   (new_id, now, media_id))
        _edit(db, "detach", work["franchise_id"], media_id,
              {"franchise_id": work["franchise_id"], "detached": work["detached"]}, {"franchise_id": new_id},
              user_id, now)
        refresh_display(db, new_id, now)
        _drop_if_empty(db, work["franchise_id"], now)
    return new_id


def attach(db: Database, media_id: int, franchise_id: int, user_id: int | None, now: int | None = None) -> None:
    """Met une œuvre dans une autre franchise, à la main (elle n'en bouge plus)."""
    now = now or int(time.time())
    with db.transaction():
        work = db.one("SELECT franchise_id, detached FROM works WHERE media_id = ?", (media_id,))
        if work is None or db.one("SELECT 1 FROM franchises WHERE id = ?", (franchise_id,)) is None:
            raise ValueError("œuvre ou franchise inconnue")
        db.execute("UPDATE works SET franchise_id = ?, detached = 1, updated_at = ? WHERE media_id = ?",
                   (franchise_id, now, media_id))
        _edit(db, "attach", franchise_id, media_id,
              {"franchise_id": work["franchise_id"], "detached": work["detached"]}, {"franchise_id": franchise_id},
              user_id, now)
        refresh_display(db, franchise_id, now)
        _drop_if_empty(db, work["franchise_id"], now)


def rename(db: Database, franchise_id: int, title: str, user_id: int | None, now: int | None = None) -> None:
    now = now or int(time.time())
    title = (title or "").strip()[:200]
    if not title:
        raise ValueError("titre vide")
    with db.transaction():
        old = db.one("SELECT title, title_locked FROM franchises WHERE id = ?", (franchise_id,))
        if old is None:
            raise ValueError("franchise inconnue")
        db.execute("UPDATE franchises SET title = ?, title_locked = 1, updated_at = ? WHERE id = ?",
                   (title, now, franchise_id))
        _edit(db, "rename", franchise_id, None, dict(old), {"title": title}, user_id, now)


def set_cover(db: Database, franchise_id: int, media_id: int, user_id: int | None, now: int | None = None) -> None:
    now = now or int(time.time())
    with db.transaction():
        old = db.one("SELECT cover_media_id, title_locked FROM franchises WHERE id = ?", (franchise_id,))
        if old is None or db.one("SELECT 1 FROM works WHERE media_id = ? AND franchise_id = ?",
                                 (media_id, franchise_id)) is None:
            raise ValueError("l'œuvre n'est pas dans cette franchise")
        db.execute("UPDATE franchises SET cover_media_id = ?, title_locked = 1, updated_at = ? WHERE id = ?",
                   (media_id, now, franchise_id))
        _edit(db, "cover", franchise_id, media_id, dict(old), {"cover_media_id": media_id}, user_id, now)


def set_hidden(db: Database, franchise_id: int, hidden: bool, user_id: int | None, now: int | None = None) -> None:
    now = now or int(time.time())
    with db.transaction():
        db.execute("UPDATE franchises SET hidden = ?, updated_at = ? WHERE id = ?", (int(hidden), now, franchise_id))
        _edit(db, "hide" if hidden else "unhide", franchise_id, None, {"hidden": int(not hidden)},
              {"hidden": int(hidden)}, user_id, now)


def undo(db: Database, edit_id: int, user_id: int | None, now: int | None = None) -> None:
    """Annule un geste à la main (détacher, rattacher, renommer, affiche, cacher)."""
    now = now or int(time.time())
    with db.transaction():
        edit = db.one("SELECT * FROM franchise_edits WHERE id = ? AND undone_at IS NULL", (edit_id,))
        if edit is None or edit["action"] in ("merge", "create_work"):
            raise ValueError("rien à annuler")
        old = json.loads(edit["old_value"] or "{}")
        if edit["action"] in ("detach", "attach"):
            current = db.one("SELECT franchise_id FROM works WHERE media_id = ?", (edit["media_id"],))
            target = old["franchise_id"]
            if db.one("SELECT 1 FROM franchises WHERE id = ?", (target,)) is None:
                # L'ancienne franchise a disparu (fusionnée ou vidée) : on en recrée une.
                target = db.execute("INSERT INTO franchises (title, created_at, updated_at) VALUES ('?', ?, ?)",
                                    (now, now)).lastrowid
            db.execute("UPDATE works SET franchise_id = ?, detached = ?, updated_at = ? WHERE media_id = ?",
                       (target, old.get("detached", 0), now, edit["media_id"]))
            refresh_display(db, target, now)
            if current:
                _drop_if_empty(db, current["franchise_id"], now)
                refresh_display(db, current["franchise_id"], now)
        elif edit["action"] in ("rename", "cover"):
            sets = {k: v for k, v in old.items() if k in ("title", "title_locked", "cover_media_id")}
            db.execute(f"UPDATE franchises SET {', '.join(f'{k} = ?' for k in sets)}, updated_at = ? WHERE id = ?",
                       (*sets.values(), now, edit["franchise_id"]))
            refresh_display(db, edit["franchise_id"], now)
        elif edit["action"] in ("hide", "unhide"):
            db.execute("UPDATE franchises SET hidden = ?, updated_at = ? WHERE id = ?",
                       (old["hidden"], now, edit["franchise_id"]))
        db.execute("UPDATE franchise_edits SET undone_at = ? WHERE id = ?", (now, edit_id))


def _drop_if_empty(db: Database, franchise_id: int, now: int) -> None:
    if db.one("SELECT 1 FROM works WHERE franchise_id = ?", (franchise_id,)) is None:
        db.execute("UPDATE site_pages SET franchise_id = NULL WHERE franchise_id = ?", (franchise_id,))
        if db.one("SELECT 1 FROM client_follows WHERE franchise_id = ?", (franchise_id,)) is None:
            db.execute("DELETE FROM franchises WHERE id = ?", (franchise_id,))
    else:
        refresh_display(db, franchise_id, now)


# --- Lecture ---------------------------------------------------------------------------------------

def works_of(db: Database, franchise_id: int):
    """Œuvres d'une franchise, rangées : saisons TV, films, OAV, spéciaux, chacune par date de sortie."""
    return db.all(
        "SELECT w.*, m.title_english, m.title_romaji, m.title_native, m.format, m.cover_url, m.status "
        "FROM works w LEFT JOIN anilist_media m ON m.id = w.media_id WHERE w.franchise_id = ? "
        "ORDER BY CASE w.kind WHEN 'tv' THEN 0 WHEN 'film' THEN 1 WHEN 'ova' THEN 2 ELSE 3 END, "
        "w.start_date IS NULL, w.start_date, w.media_id", (franchise_id,))
