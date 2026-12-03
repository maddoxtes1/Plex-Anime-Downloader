"""Plan v3, étape 5 : « cette saison du site, c'est quelle œuvre AniList ? » (plan v3 § 4).

Pour une page de site :
1. **Ancre** : si la page n'a pas encore de franchise, on cherche UNE saison sur AniList (la plus
   sûre : la première saison TV), notée comme avant (titre, numéro, format, épisodes, rang).
   Sûr -> reconnue (`auto`) ; pas sûr -> `pending` avec ses candidats, pour l'admin.
2. **Franchise** : l'œuvre de l'ancre donne toute sa franchise (franchises.build).
3. **Le reste de la page** se cherche **dans la franchise**, plus sur tout AniList :
   - saisons TV : suite (SEQUEL) de la saison précédente du site, ou préquelle de la suivante ;
     une « partie 2 » d'une même saison = même œuvre, avec un décalage d'épisodes ;
   - films / OAV / spéciaux : par le nom du panneau (« Mayuri Judgment ») sinon par ordre de sortie,
     un panneau qui contient plusieurs films est découpé épisode par épisode (`episode_map`) ;
   - le nombre d'épisodes doit coller, sinon c'est l'admin qui tranche (avec les candidats de la
     franchise en premier).
4. Une décision `auto` ou `admin` n'est **jamais** refaite automatiquement. Tout va dans
   `match_history` et s'annule.
"""
from __future__ import annotations

import json
import re
import threading
import time
from difflib import SequenceMatcher

from apps.server.core import franchises as fr
from apps.server.core import sites
from apps.server.core.anilist import (
    AniListClient, AniListError, RateLimited, _thresholds, base_name, best_title, cached_search, media_titles,
    normalize, query_for, score_candidate, strip_sequel,
)
from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("recognize")

RETRY_AFTER = 3 * 24 * 3600        # une ancre introuvable est recherchée à nouveau après 3 jours
MIN_MARGIN = 5
SEARCHES_PER_PAGE = 3              # ancres essayées au plus, par passage
CHAIN_SCORE = 90                   # suite / préquelle trouvée et épisodes cohérents
LABEL_SCORE = 88                   # nom du panneau = titre d'un film / OAV de la franchise
ORDER_SCORE = 80                   # même nombre de films (ou OAV) sur le site et dans la franchise
GENERIC_LABEL = re.compile(r"^(saison|season|film|films|movie|movies|oav|oavs|ova|ovas|special|speciaux|"
                           r"specials|kai|partie|part)\b[\s\d\-]*$")
GROUPS = {"tv": ("tv",), "film": ("film",), "ova": ("ova", "special"), "special": ("ova", "special")}


# --- Lecture ----------------------------------------------------------------------------------------

def _page(db: Database, page_id: int):
    return db.one("SELECT sp.*, s.name AS source_name FROM site_pages sp JOIN sources s ON s.id = sp.source_id "
                  "WHERE sp.id = ?", (page_id,))


def _seasons(db: Database, page_id: int):
    return db.all(
        # episode_count : épisodes du site, ou ceux annoncés (FrAnime) s'il y en a plus ; une saison
        # encore vide sur le site est montrée et reconnue quand même (rangée d'avance).
        "SELECT ss.*, MAX(IFNULL((SELECT MAX(sl.episode_count) FROM site_langs sl WHERE sl.site_season_id = ss.id), 0), "
        "ss.announced) AS episode_count, "
        "IFNULL((SELECT MAX(sl.episode_count) FROM site_langs sl WHERE sl.site_season_id = ss.id), 0) AS available, "
        "EXISTS (SELECT 1 FROM match_history h WHERE h.site_season_id = ss.id "
        "AND h.actor = 'undo') AS undone FROM site_seasons ss WHERE ss.site_page_id = ? "
        "ORDER BY ss.number, ss.part, ss.id", (page_id,))


def _auto_allowed(season, now: int) -> bool:
    """L'automatique ne décide que pour une saison en attente, pas vérifiée récemment, et jamais
    pour une saison dont une décision a été annulée (c'est l'admin qui tranche)."""
    return (season["match_state"] == "pending" and not season["undone"]
            and (season["checked_at"] is None or season["checked_at"] < now - RETRY_AFTER))


_memo = threading.local()


def _media(db: Database, media_id: int):
    cache = getattr(_memo, "media", None)
    if cache is None:
        return db.one("SELECT * FROM anilist_media WHERE id = ?", (media_id,))
    if media_id not in cache:
        cache[media_id] = db.one("SELECT * FROM anilist_media WHERE id = ?", (media_id,))
    return cache[media_id]


class _media_memo:
    """Pendant la construction des vues admin : chaque fiche AniList lue une seule fois."""

    def __enter__(self):
        self.outer = getattr(_memo, "media", None)
        if self.outer is None:
            _memo.media = {}

    def __exit__(self, *exc):
        if self.outer is None:
            _memo.media = None


def _relations(db: Database, media_id: int) -> list[dict]:
    row = db.one("SELECT relations FROM anilist_media WHERE id = ?", (media_id,))
    try:
        return json.loads(row["relations"] or "[]") if row else []
    except ValueError:
        return []


def episodes_ok(site_count: int, anilist_count: int | None) -> bool:
    """Le site peut avoir moins d'épisodes (en cours de sortie), jamais beaucoup plus."""
    if not site_count or not anilist_count:
        return True
    return site_count <= anilist_count + max(1, anilist_count // 10)


def search_name(page) -> str:
    """Anime-Sama : le slug ; FrAnime (clé numérique) : le titre de l'API."""
    return base_name(page["title"] if page["key"].isdigit() else page["key"])


def pages_to_check(db: Database, limit: int = 20, now: int | None = None):
    now = int(time.time()) if now is None else now
    return db.all(
        "SELECT DISTINCT ss.site_page_id AS id FROM site_seasons ss WHERE ss.match_state = 'pending' "
        "AND (ss.checked_at IS NULL OR ss.checked_at < ?) "
        "AND NOT EXISTS (SELECT 1 FROM match_history h WHERE h.site_season_id = ss.id AND h.actor = 'undo') "
        "ORDER BY ss.checked_at IS NOT NULL, ss.site_page_id LIMIT ?",
        (now - RETRY_AFTER, limit))


# --- Décisions (avec historique) --------------------------------------------------------------------

def _set(db: Database, season_id: int, media_id, state: str, score, actor: str, user_id=None,
         candidates=None, offset: int | None = None, now: int | None = None) -> None:
    now = int(time.time()) if now is None else now
    old = db.one("SELECT media_id, match_state, episode_offset FROM site_seasons WHERE id = ?", (season_id,))
    db.execute("UPDATE site_seasons SET media_id = ?, match_state = ?, match_score = ?, checked_at = ?, "
               "candidates = COALESCE(?, candidates), episode_offset = COALESCE(?, episode_offset) WHERE id = ?",
               (media_id, state, score, now, json.dumps(candidates) if candidates is not None else None, offset,
                season_id))
    db.execute("INSERT INTO match_history (site_season_id, actor, user_id, old_media_id, new_media_id, old_state, "
               "new_state, score, ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (season_id, actor, user_id, old["media_id"], media_id, old["match_state"], state, score, now))


def _pending(db: Database, season_id: int, candidates: list, now: int) -> None:
    """Pas assez sûr : candidats gardés pour l'admin (pas d'historique, rien n'a été décidé)."""
    db.execute("UPDATE site_seasons SET candidates = ?, checked_at = ?, match_score = ? WHERE id = ? "
               "AND match_state = 'pending'",
               (json.dumps(candidates[:8]), now, candidates[0][1] if candidates else None, season_id))


def _recognized(db: Database, season_id: int, media_id: int, score, actor: str, user_id=None,
                offset: int | None = None, candidates=None, now: int | None = None) -> None:
    _set(db, season_id, media_id, "auto" if actor == "auto" else "admin", score, actor, user_id,
         candidates=candidates, offset=offset, now=now)
    page = db.one("SELECT site_page_id FROM site_seasons WHERE id = ?", (season_id,))
    franchise = db.one("SELECT franchise_id FROM works WHERE media_id = ?", (media_id,))
    if page and franchise:
        db.execute("UPDATE site_pages SET franchise_id = ? WHERE id = ? AND franchise_id IS NULL",
                   (franchise["franchise_id"], page["site_page_id"]))


# --- 1. Ancre ---------------------------------------------------------------------------------------

def _anchor_candidates(db: Database, client: AniListClient, page, season) -> list:
    name = search_name(page)
    kind = season["kind"]
    alone = page["key"].isdigit()                   # FrAnime : une fiche par œuvre, son titre suffit
    if kind == "tv":
        queries = [query_for(name, season["number"])] + ([name] if season["number"] > 1 else [])
    else:
        word = {"ova": "OVA", "film": "movie", "special": "special"}[kind]
        queries = [name] if alone else [f"{name} {word}", name]
    label = normalize(season["label"])
    if label and not GENERIC_LABEL.match(label):
        queries.insert(0, f"{name} {label}" if normalize(name) not in label else label)
    ids: list[int] = []
    for text in queries:
        for media_id in cached_search(db, client, text):
            if media_id not in ids:
                ids.append(media_id)
    try:
        site_titles = json.loads(page["info"] or "{}").get("titles") or []
    except (ValueError, KeyError, IndexError):
        site_titles = []
    # Autres titres donnés par le site (FrAnime : titre anglais, romaji…). Ils servent à noter les
    # candidats : FrAnime appelle par exemple toute la fiche Date A Live « Date A Live: Date to
    # Date » (le nom de son OAV).
    names = [name]
    for title in site_titles[:6]:
        alt = base_name(title) if title else ""
        if alt and alt not in names and alt.isascii():
            names.append(alt)

    def score_all(media_ids):
        out = []
        for rank, media_id in enumerate(media_ids):
            media = _media(db, media_id)
            if media is None:
                continue
            score = max(score_candidate(n, season["number"], season["episode_count"], media, rank, kind)
                        for n in names)
            if kind == "tv" and season["episode_count"] == 1:
                # FrAnime range souvent les films en « saison » : un seul épisode, on essaie aussi « film ».
                score = max([score] + [score_candidate(n, season["number"], 1, media, rank, "film") for n in names])
            out.append([media_id, score])
        return out

    scored = score_all(ids)
    _auto, review = _thresholds(db)
    if not scored or max(c[1] for c in scored) < review:
        # Rien de crédible (« Gekijouban Date A Live : Mayuri Judgment ») : on cherche aussi avec les
        # autres titres du site, en latin, jusqu'au premier qui donne un candidat crédible.
        tried = {normalize(q) for q in queries}
        for title in site_titles[:4]:
            if not title or not title.isascii() or normalize(title) in tried:
                continue
            tried.add(normalize(title))
            for media_id in cached_search(db, client, title):
                if media_id not in ids:
                    ids.append(media_id)
            scored = score_all(ids)
            if scored and max(c[1] for c in scored) >= review:
                break
    scored.sort(key=lambda c: c[1], reverse=True)
    return scored


MAL_SCORE = 100                    # id MyAnimeList donné par le site : l'œuvre exacte


def _mal_id(page) -> int | None:
    try:
        value = json.loads(page["info"] or "{}").get("mal")
        return int(value) if value else None
    except (ValueError, TypeError, AttributeError):
        return None


def _try_mal(db: Database, client: AniListClient, page, season, now: int) -> int | None:
    """Anikoto : chaque fiche donne l'id MyAnimeList de son œuvre ; AniList sait la retrouver.
    Seulement pour une page à une saison (une fiche = une œuvre)."""
    mal = _mal_id(page)
    if mal is None or len(_seasons(db, page["id"])) != 1:
        return None
    from apps.server.core.anilist import cached_mal
    media_id = cached_mal(db, client, mal)
    if media_id is None:
        return None
    franchise_id = fr.build(db, client, media_id, now)
    with db.transaction():
        _recognized(db, season["id"], media_id, MAL_SCORE, "auto", candidates=[[media_id, MAL_SCORE]], now=now)
    sites.rebind_season(db, season["id"], now)
    log.info("%s : %s -> AniList %s (id MAL %s)", page["title"], season["label"], media_id, mal)
    return franchise_id


def _try_anchor(db: Database, client: AniListClient, page, season, now: int) -> int | None:
    franchise_id = _try_mal(db, client, page, season, now)
    if franchise_id is not None:
        return franchise_id
    candidates = _anchor_candidates(db, client, page, season)
    auto, _review = _thresholds(db)
    if candidates:
        best_id, best = candidates[0]
        margin = len(candidates) < 2 or best - candidates[1][1] >= MIN_MARGIN
        media = _media(db, best_id)
        if best >= auto and margin and episodes_ok(season["episode_count"], media["episodes"] if media else None):
            franchise_id = fr.build(db, client, best_id, now)
            with db.transaction():
                _recognized(db, season["id"], best_id, best, "auto", candidates=candidates[:8], now=now)
            sites.rebind_season(db, season["id"], now)
            log.info("%s : %s -> AniList %s (%s)", page["title"], season["label"], best_id, best)
            return franchise_id
    with db.transaction():
        _pending(db, season["id"], candidates, now)
    return None


# --- 3. Le reste de la page, dans la franchise -------------------------------------------------------

def _neighbour(db: Database, media_id: int, relation: str, franchise_id: int, prefer_kind: str, used: set,
               max_depth: int = 4):
    """Prochaine œuvre de la franchise en suivant `relation` (SEQUEL / PREQUEL), du type voulu.

    Sur AniList, la suite d'une saison est parfois un OAV ou un film (Date A Live -> « Date to
    Date » -> Date A Live II) : on continue la chaîne à travers eux jusqu'à une œuvre du bon type.
    Si la chaîne n'en a pas, on prend la suite directe."""
    seen = {media_id}
    frontier = [media_id]
    first_any = None
    for _depth in range(max_depth):
        nxt = []
        for current in frontier:
            for rel in _relations(db, current):
                other = rel.get("id")
                if rel.get("type") != relation or other in seen:
                    continue
                seen.add(other)
                work = db.one("SELECT media_id, kind, start_date FROM works WHERE media_id = ? AND franchise_id = ?",
                              (other, franchise_id))
                if work is None:
                    continue
                if first_any is None and other not in used:
                    first_any = work
                nxt.append(work)
        found = sorted((w for w in nxt if w["kind"] == prefer_kind and w["media_id"] not in used),
                       key=lambda w: (w["start_date"] or "9999", w["media_id"]))
        if found:
            return found[0]
        frontier = [w["media_id"] for w in nxt]
        if not frontier:
            break
    return first_any


def _franchise_candidates(db: Database, franchise_id: int, kinds, label: str, first=None) -> list:
    """Œuvres de la franchise à proposer à l'admin : le type du site d'abord, puis le reste."""
    rows = fr.works_of(db, franchise_id)
    label = normalize(label)
    scored = []
    for w in rows:
        score = 50 if w["kind"] in kinds else 30
        if label and not GENERIC_LABEL.match(label):
            media = _media(db, w["media_id"])
            if media:
                score += round(25 * max((SequenceMatcher(None, label, strip_sequel(t)).ratio()
                                         for t in media_titles(media)), default=0))
        if first is not None and w["media_id"] == first:
            score += 20
        scored.append([w["media_id"], score])
    scored.sort(key=lambda c: c[1], reverse=True)
    return scored


def partial_ratio(label: str, title: str) -> float:
    """Ressemblance du nom du panneau avec le meilleur morceau du titre (même nombre de mots) :
    « mayuri judgment » ~ « date a live movie mayuri judgement »."""
    words, size = title.split(), max(1, len(label.split()))
    windows = [" ".join(words[i:i + size]) for i in range(max(1, len(words) - size + 1))] or [title]
    return max(SequenceMatcher(None, label, w).ratio() for w in windows)


def _label_match(db: Database, label: str, works) -> tuple[int | None, float, float]:
    """Œuvre dont le titre ressemble le plus au nom du panneau (« Mayuri Judgment »)."""
    label = normalize(label)
    if not label or GENERIC_LABEL.match(label):
        return None, 0.0, 0.0
    ranked = []
    for w in works:
        media = _media(db, w["media_id"])
        if media is None:
            continue
        ratio = max((partial_ratio(label, normalize(t)) for t in media_titles(media)), default=0)
        ranked.append((ratio, w["media_id"]))
    ranked.sort(reverse=True)
    if not ranked:
        return None, 0.0, 0.0
    return ranked[0][1], ranked[0][0], ranked[1][0] if len(ranked) > 1 else 0.0


def _fill_tv(db: Database, franchise_id: int, seasons, used: set, now: int) -> int:
    """Saisons TV du site, par suite / préquelle à partir des saisons déjà reconnues."""
    tv = [s for s in seasons if s["kind"] == "tv"]
    state = {s["id"]: (s["media_id"] if s["match_state"] in ("auto", "admin") else None) for s in tv}
    offsets = {s["id"]: s["episode_offset"] for s in tv}
    done = 0
    progress = True
    while progress:
        progress = False
        for i, season in enumerate(tv):
            if state[season["id"]] is not None or not _auto_allowed(season, now):
                continue
            choice, offset = None, 0
            prev = tv[i - 1] if i > 0 else None
            nxt = tv[i + 1] if i + 1 < len(tv) else None
            if prev is not None and state[prev["id"]] is not None:
                prev_media = state[prev["id"]]
                media = _media(db, prev_media)
                total = media["episodes"] if media else None
                after_prev = offsets[prev["id"]] + prev["episode_count"]
                same_part = season["number"] == prev["number"] and season["part"] > prev["part"]
                # « Saison 3 partie 2 », ou une longue série qu'un site découpe en « saisons »
                # (Yu-Gi-Oh! Duel Monsters : 224 épisodes sur AniList, 5 « saisons » sur le site) :
                # même œuvre, épisodes à la suite, tant que l'œuvre en a encore assez.
                still_room = bool(total) and total - after_prev >= max(3, season["episode_count"] - 1)
                if (same_part and (not total or after_prev + season["episode_count"] <= total + 1)) or still_room:
                    offset = after_prev
                    choice = db.one("SELECT media_id, kind FROM works WHERE media_id = ?", (prev_media,))
                if choice is None:
                    offset = 0
                    prev_kind = db.one("SELECT kind FROM works WHERE media_id = ?", (prev_media,))
                    choice = _neighbour(db, prev_media, "SEQUEL", franchise_id,
                                        prev_kind["kind"] if prev_kind else "tv", used)
            elif nxt is not None and state[nxt["id"]] is not None and nxt["part"] == 1:
                next_kind = db.one("SELECT kind FROM works WHERE media_id = ?", (state[nxt["id"]],))
                choice = _neighbour(db, state[nxt["id"]], "PREQUEL", franchise_id,
                                    next_kind["kind"] if next_kind else "tv", used)
            if choice is None:
                continue
            media = _media(db, choice["media_id"])
            total = media["episodes"] if media else None
            fits = episodes_ok(season["episode_count"] + offset, total) if offset else \
                episodes_ok(season["episode_count"], total)
            candidates = _franchise_candidates(db, franchise_id, ("tv",), season["label"], first=choice["media_id"])
            with db.transaction():
                if fits:
                    _recognized(db, season["id"], choice["media_id"], CHAIN_SCORE, "auto", offset=offset,
                                candidates=candidates, now=now)
                else:
                    _pending(db, season["id"], candidates, now)
            if fits:
                sites.rebind_season(db, season["id"], now)
                state[season["id"]] = choice["media_id"]
                offsets[season["id"]] = offset
                if offset == 0:
                    used.add(choice["media_id"])
                done += 1
                progress = True
    return done


def _fill_others(db: Database, franchise_id: int, seasons, used: set, now: int) -> int:
    """Films, OAV et spéciaux du site : par le nom du panneau, sinon par ordre de sortie."""
    done = 0
    for group in ("film", "ova"):
        kinds = GROUPS[group]
        site = [s for s in seasons if s["kind"] in kinds]
        pending = [s for s in site if _auto_allowed(s, now)]
        if not pending:
            continue
        works = [w for w in fr.works_of(db, franchise_id) if w["kind"] in kinds and w["media_id"] not in used]
        free = list(works)
        decisions: dict[int, tuple] = {}
        # a) Le nom du panneau désigne l'œuvre.
        for season in pending:
            best, ratio, second = _label_match(db, season["label"], free)
            if best is not None and ratio >= 0.6 and ratio - second >= 0.1:
                decisions[season["id"]] = ("one", best, LABEL_SCORE)
                free = [w for w in free if w["media_id"] != best]
        rest = [s for s in pending if s["id"] not in decisions]
        # b) Un seul panneau « Films » avec autant d'épisodes que de films : un épisode = un film.
        if len(site) == 1 and len(rest) == 1 and rest[0]["episode_count"] > 1 \
                and rest[0]["episode_count"] == len(free):
            decisions[rest[0]["id"]] = ("split", [w["media_id"] for w in free], ORDER_SCORE)
            rest = []
        # c) Autant de panneaux que d'œuvres libres : par ordre (numéro du site / date de sortie).
        elif rest and len(rest) == len(free):
            for season, work in zip(sorted(rest, key=lambda s: (s["number"], s["part"])), free):
                decisions[season["id"]] = ("one", work["media_id"], ORDER_SCORE)
            rest = []
        for season in pending:
            candidates = _franchise_candidates(db, franchise_id, kinds, season["label"])
            decision = decisions.get(season["id"])
            if decision is None:
                with db.transaction():
                    _pending(db, season["id"], candidates, now)
                continue
            with db.transaction():
                if decision[0] == "split":
                    films = decision[1]
                    db.execute("DELETE FROM episode_map WHERE site_season_id = ?", (season["id"],))
                    for number, media_id in enumerate(films, start=1):
                        db.execute("INSERT INTO episode_map (site_season_id, site_episode, media_id, episode) "
                                   "VALUES (?, ?, ?, 1)", (season["id"], number, media_id))
                    _recognized(db, season["id"], films[0], decision[2], "auto", candidates=candidates, now=now)
                    used.update(films)
                else:
                    _recognized(db, season["id"], decision[1], decision[2], "auto", candidates=candidates, now=now)
                    used.add(decision[1])
            sites.rebind_season(db, season["id"], now)
            done += 1
    return done


# --- Point d'entrée ----------------------------------------------------------------------------------

def recognize_page(db: Database, client: AniListClient | None, page_id: int, now: int | None = None) -> int:
    """Reconnaît ce qui peut l'être sur une page. Retourne le nombre de saisons reconnues."""
    now = int(time.time()) if now is None else now
    page = _page(db, page_id)
    if page is None:
        return 0
    if not any(_auto_allowed(s, now) for s in _seasons(db, page_id)):
        return 0
    # Les variantes annoncées par le site (Kai, sans fillers) ne sont jamais des saisons normales :
    # elles sont rangées à la fin sous leur saison d'origine.
    main = lambda: [s for s in _seasons(db, page_id) if not s["variant_hint"]]  # noqa: E731
    seasons = main()
    franchise_id = page["franchise_id"]
    known = [s for s in seasons if s["match_state"] in ("auto", "admin") and s["media_id"]]
    if franchise_id is None and known:
        row = db.one("SELECT franchise_id FROM works WHERE media_id = ?", (known[0]["media_id"],))
        franchise_id = row["franchise_id"] if row else None
    done = 0
    if franchise_id is None:
        if client is None:
            return 0
        anchors = sorted((s for s in seasons if _auto_allowed(s, now)),
                         key=lambda s: (s["kind"] != "tv", s["number"], s["part"]))[:SEARCHES_PER_PAGE]
        for season in anchors:
            franchise_id = _try_anchor(db, client, page, season, now)
            if franchise_id is not None:
                done += 1
                break
        if franchise_id is None:
            # Pas d'ancre : toute la page attend (l'admin, ou un nouvel essai dans RETRY_AFTER).
            with db.transaction():
                db.execute("UPDATE site_seasons SET checked_at = ? WHERE site_page_id = ? AND match_state = 'pending' "
                           "AND checked_at IS NULL", (now, page_id))
            return 0
        seasons = main()
    elif client is not None:
        fr.build(db, client, known[0]["media_id"] if known else _first_work(db, franchise_id), now)
    used = {s["media_id"] for s in seasons if s["match_state"] in ("auto", "admin") and s["media_id"]
            and s["episode_offset"] == 0}
    used.update(r["media_id"] for r in db.all("SELECT em.media_id FROM episode_map em JOIN site_seasons ss "
                                              "ON ss.id = em.site_season_id WHERE ss.site_page_id = ?", (page_id,)))
    done += _fill_tv(db, franchise_id, seasons, used, now)
    done += _fill_others(db, franchise_id, main(), used, now)
    done += _auto_variants(db, page_id, now)
    # Ce qui reste : candidats de la franchise, pour l'admin.
    with db.transaction():
        for season in _seasons(db, page_id):
            if season["match_state"] == "pending" and (season["checked_at"] or 0) < now:
                _pending(db, season["id"], _franchise_candidates(db, franchise_id, GROUPS.get(season["kind"], ("tv",)),
                                                                 season["label"]), now)
    return done


# Indices du site rangés d'office comme variantes (les autres hors-séries attendent l'admin).
AUTO_VARIANT_HINTS = ("Version Kai", "Sans fillers")


def _auto_variants(db: Database, page_id: int, now: int) -> int:
    """Variantes annoncées par le site (« Version Kai », « Sans fillers ») : rangées sous la saison TV
    de même numéro de la page, si elle est reconnue (sinon elles attendent l'admin)."""
    done = 0
    seasons = _seasons(db, page_id)
    for season in seasons:
        if season["variant_hint"] not in AUTO_VARIANT_HINTS or not _auto_allowed(season, now):
            continue
        parent = next((s for s in seasons if not s["variant_hint"] and s["kind"] == "tv"
                       and s["number"] == season["number"] and s["part"] == season["part"]
                       and s["match_state"] in ("auto", "admin") and s["media_id"]), None)
        if parent is None:
            parent = next((s for s in seasons if not s["variant_hint"] and s["kind"] == "tv"
                           and s["match_state"] in ("auto", "admin") and s["media_id"]), None)
        if parent is None:
            continue
        try:
            make_variant(db, season["id"], parent["media_id"], season["variant_hint"], None, None, now=now,
                         actor="auto")
            done += 1
        except ValueError:
            continue
    return done


def _first_work(db: Database, franchise_id: int) -> int:
    return db.one("SELECT media_id FROM works WHERE franchise_id = ? ORDER BY media_id LIMIT 1",
                  (franchise_id,))["media_id"]


# --- Gestes de l'admin -------------------------------------------------------------------------------

def approve(db: Database, client: AniListClient | None, season_id: int, media_id: int, user_id: int | None,
            offset: int | None = None, now: int | None = None) -> None:
    """« Cette saison du site, c'est cette fiche AniList » : jamais écrasé ensuite. La franchise de
    l'œuvre est construite, et les autres saisons de la page sont recherchées dedans."""
    now = int(time.time()) if now is None else now
    season = db.one("SELECT site_page_id, variant_hint FROM site_seasons WHERE id = ?", (season_id,))
    if season is None:
        raise ValueError("saison inconnue")
    # « Kai » / « Sans fillers » choisi comme la saison d'origine de la page : c'est une variante de
    # celle-ci (épisodes à part), jamais la même œuvre — sinon les épisodes se mélangeraient.
    if season["variant_hint"] in AUTO_VARIANT_HINTS and db.one(
            "SELECT 1 FROM site_seasons WHERE site_page_id = ? AND id != ? AND media_id = ? AND variant_hint IS NULL "
            "AND match_state IN ('auto', 'admin')", (season["site_page_id"], season_id, media_id)):
        make_variant(db, season_id, media_id, season["variant_hint"], None, user_id, now=now)
        return
    fr.build(db, client, media_id, now)
    if db.one("SELECT 1 FROM works WHERE media_id = ?", (media_id,)) is None:
        raise ValueError("fiche AniList inconnue")
    with db.transaction():
        _recognized(db, season_id, media_id, None, "admin", user_id, offset=offset, now=now)
        # Les autres saisons en attente de la page repartent tout de suite (dans la franchise).
        db.execute("UPDATE site_seasons SET checked_at = NULL WHERE site_page_id = ? AND match_state = 'pending'",
                   (season["site_page_id"],))
    sites.rebind_season(db, season_id, now)
    recognize_page(db, client, season["site_page_id"], now)


def default_query(db: Database, season_id: int) -> str:
    """Recherche AniList proposée pour une saison (celle que l'ancre ferait)."""
    row = db.one("SELECT ss.number, ss.kind, ss.label, sp.key, sp.title FROM site_seasons ss "
                 "JOIN site_pages sp ON sp.id = ss.site_page_id WHERE ss.id = ?", (season_id,))
    if row is None:
        return ""
    name = search_name(row)
    label = normalize(row["label"])
    if label and not GENERIC_LABEL.match(label):
        return f"{name} {label}" if name not in label else label
    return query_for(name, row["number"]) if row["kind"] == "tv" else name


def search_for_season(db: Database, client: AniListClient, season_id: int, text: str,
                      now: int | None = None) -> list:
    """Recherche AniList faite par l'admin (texte modifiable) : les résultats deviennent les candidats
    de la saison (en premier), notés comme d'habitude. Ne décide rien.

    AniList cherche le texte tel quel (« Oujisama » ne trouve pas « Ouji-sama ») : sans aucun résultat,
    on réessaie avec un mot de moins à la fin, jusqu'à deux mots. Retourne les candidats notés ;
    `search_for_season.used` donne le texte qui a vraiment servi."""
    now = int(time.time()) if now is None else now
    text = (text or "").strip()[:200]
    if not text:
        raise ValueError("recherche vide")
    season = db.one(
        "SELECT ss.*, MAX(IFNULL((SELECT MAX(sl.episode_count) FROM site_langs sl WHERE sl.site_season_id = ss.id), 0), "
        "ss.announced) AS episode_count FROM site_seasons ss WHERE ss.id = ?", (season_id,))
    if season is None:
        raise ValueError("saison inconnue")
    words, ids, used = text.split(), [], text
    for size in range(len(words), 1 if len(words) > 1 else 0, -1):
        used = " ".join(words[:size])
        db.execute("DELETE FROM anilist_searches WHERE query = ?", (used,))  # toujours une recherche fraîche
        ids = cached_search(db, client, used)
        if ids:
            break
    search_for_season.used = used
    name = normalize(text)
    scored = []
    for rank, media_id in enumerate(ids):
        media = _media(db, media_id)
        if media:
            scored.append([media_id, score_candidate(name, season["number"], season["episode_count"], media, rank,
                                                     season["kind"])])
    scored.sort(key=lambda c: c[1], reverse=True)
    previous = [c for c in json.loads(season["candidates"] or "[]") if c[0] not in {m for m, _ in scored}]
    db.execute("UPDATE site_seasons SET candidates = ?, checked_at = COALESCE(checked_at, ?) WHERE id = ?",
               (json.dumps((scored + previous)[:12]), now, season_id))
    return scored


def add_part(db: Database, client: AniListClient | None, season_id: int, media_id: int, first: int,
             last: int | None = None, user_id: int | None = None, start: int = 1, now: int | None = None) -> None:
    """Les épisodes `first` à `last` du site sont l'œuvre `media_id`, à partir de son épisode `start`
    (le site a mis plusieurs œuvres dans une saison). Fin de la saison : le plus grand entre les
    épisodes avec lecteur et ceux annoncés par le site (Nakanime, FrAnime). Répétable, plage par plage, jusqu'à ce que tous
    les épisodes soient couverts ; ce qui n'est assigné à rien reste à l'œuvre principale de la saison."""
    now = int(time.time()) if now is None else now
    season = db.one(
        "SELECT ss.*, MAX(IFNULL((SELECT MAX(sl.episode_count) FROM site_langs sl WHERE sl.site_season_id = ss.id), 0), "
        "ss.announced) AS episode_count FROM site_seasons ss WHERE ss.id = ?", (season_id,))
    if season is None:
        raise ValueError("saison inconnue")
    last = season["episode_count"] if last is None else last
    if not (1 <= first <= last <= max(season["episode_count"], first)) or start < 1:
        raise ValueError("plage d'épisodes invalide")
    fr.build(db, client, media_id, now)
    if db.one("SELECT 1 FROM works WHERE media_id = ?", (media_id,)) is None:
        raise ValueError("fiche AniList inconnue")
    if season["match_state"] not in ("auto", "admin") or not season["media_id"]:
        # Saison pas encore reconnue : la première plage choisie donne son œuvre principale.
        with db.transaction():
            _recognized(db, season_id, media_id, None, "admin", user_id, offset=0, now=now)
            db.execute("DELETE FROM episode_map WHERE site_season_id = ?", (season_id,))
        season = db.one(
            "SELECT ss.*, MAX(IFNULL((SELECT MAX(sl.episode_count) FROM site_langs sl WHERE sl.site_season_id = ss.id), 0), "
            "ss.announced) AS episode_count FROM site_seasons ss WHERE ss.id = ?", (season_id,))
    with db.transaction():
        db.execute("DELETE FROM episode_map WHERE site_season_id = ? AND site_episode BETWEEN ? AND ?",
                   (season_id, first, last))
        if media_id != season["media_id"] or start != first + season["episode_offset"]:
            for site_episode in range(first, last + 1):
                db.execute("INSERT INTO episode_map (site_season_id, site_episode, media_id, episode) VALUES (?, ?, ?, ?)",
                           (season_id, site_episode, media_id, start + site_episode - first))
        _set(db, season_id, season["media_id"], "admin", None, "admin", user_id, now=now)
        db.execute("UPDATE match_history SET new_media_id = ? WHERE id = (SELECT MAX(id) FROM match_history "
                   "WHERE site_season_id = ?)", (media_id, season_id))     # historique : l'œuvre ajoutée
    sites.rebind_season(db, season_id, now)


def clear_parts(db: Database, season_id: int, user_id: int | None, now: int | None = None) -> None:
    """Retire les plages ajoutées : toute la saison revient à son œuvre principale."""
    now = int(time.time()) if now is None else now
    with db.transaction():
        season = db.one("SELECT media_id, match_state FROM site_seasons WHERE id = ?", (season_id,))
        if season is None:
            raise ValueError("saison inconnue")
        db.execute("DELETE FROM episode_map WHERE site_season_id = ?", (season_id,))
        if season["media_id"]:
            _set(db, season_id, season["media_id"], "admin", None, "admin", user_id, now=now)
    sites.rebind_season(db, season_id, now)


def season_parts(db: Database, season, work) -> list[dict]:
    """Plages d'épisodes du site et leur œuvre, dans l'ordre : [{media, title, first, last, main}].
    Un épisode sans plage assignée appartient à l'œuvre principale. Vide s'il n'y a qu'une œuvre."""
    mapped = {r["site_episode"]: r["media_id"] for r in db.all(
        "SELECT site_episode, media_id FROM episode_map WHERE site_season_id = ?", (season["id"],))}
    if not mapped or work is None:
        return []
    total = max([season["episode_count"], *mapped])
    parts, cache = [], {}
    for episode in range(1, total + 1):
        owner = mapped.get(episode, work["id"])
        if parts and parts[-1]["media_id"] == owner and parts[-1]["last"] == episode - 1:
            parts[-1]["last"] = episode
            continue
        if owner not in cache:
            cache[owner] = work if owner == work["id"] else _media(db, owner)
        media = cache[owner]
        parts.append({"media_id": owner, "media": media, "first": episode, "last": episode,
                      "title": best_title(media) if media else f"AniList {owner}", "main": owner == work["id"]})
    return parts if len(parts) > 1 or not parts[0]["main"] else []


def next_free_range(entry_season, work, parts) -> tuple[int | None, int | None]:
    """Proposition pour la prochaine plage : après les épisodes que l'œuvre principale peut couvrir
    (saison pas encore reconnue : depuis l'épisode 1)."""
    total = entry_season["episode_count"]
    if not total:
        return None, None
    if work is None:
        return 1, total
    if parts:
        main_runs = [p for p in parts if p["main"]]
        if main_runs and work and work["episodes"]:
            covered = work["episodes"] - entry_season["episode_offset"]
            for run in main_runs:
                if run["last"] > covered:
                    return max(run["first"], covered + 1), run["last"]
        return None, None
    if work and work["episodes"]:
        first = work["episodes"] - entry_season["episode_offset"] + 1
        if 2 <= first <= total:
            return first, total
    return None, None


def set_state(db: Database, season_id: int, state: str, user_id: int | None, now: int | None = None) -> None:
    """`unknown` (pas sur AniList), `ignored`, ou `pending` (à refaire)."""
    if state not in ("unknown", "ignored", "pending"):
        raise ValueError("état inconnu")
    with db.transaction():
        _set(db, season_id, None, state, None, "admin", user_id, now=now)
        if state == "pending":
            db.execute("UPDATE site_seasons SET checked_at = NULL WHERE id = ?", (season_id,))
    sites.rebind_season(db, season_id, now)


def set_offset(db: Database, season_id: int, offset: int, user_id: int | None, now: int | None = None) -> None:
    """Décalage d'épisodes : épisode de l'œuvre = épisode du site + décalage (« partie 2 » : +12 ;
    un site qui a un épisode 0 ou un prologue en trop : -1)."""
    with db.transaction():
        season = db.one("SELECT media_id, match_state FROM site_seasons WHERE id = ?", (season_id,))
        if season is None or season["media_id"] is None:
            raise ValueError("saison pas reconnue")
        _set(db, season_id, season["media_id"], "admin", None, "admin", user_id, offset=int(offset), now=now)
    sites.rebind_season(db, season_id, now)


def undo(db: Database, history_id: int, user_id: int | None, now: int | None = None) -> None:
    """Remet la saison comme avant cette décision."""
    with db.transaction():
        row = db.one("SELECT * FROM match_history WHERE id = ?", (history_id,))
        if row is None or row["actor"] == "undo":
            raise ValueError("rien à annuler")
        state = row["old_state"] or "pending"
        media_id = row["old_media_id"] if state in ("auto", "admin") else None
        _set(db, row["site_season_id"], media_id, state, None, "undo", user_id, now=now)
        # Revenue « à vérifier » : elle reste pour l'admin (pas refaite automatiquement).
    sites.rebind_season(db, row["site_season_id"], now)


# --- Admin : listes -----------------------------------------------------------------------------------

def _site_base(db: Database, source_id: int) -> str:
    return db.one("SELECT base_url FROM sources WHERE id = ?", (source_id,))["base_url"].rstrip("/")


def season_entry(db: Database, s, base: str, franchise_id: int | None, all_works: bool = False,
                 siblings: list | None = None) -> dict:
    """Une saison de site pour l'admin : liens par langue, œuvre choisie, candidats, historique.
    `all_works` : propose aussi toutes les œuvres de la franchise (pour changer un choix).
    `siblings` : œuvres déjà choisies sur les autres fiches du même anime (autre site), proposées
    en plus pour les saisons du même genre (« choisi sur Anime-Sama »)."""
    stored = json.loads(s["candidates"] or "[]")
    ids = [media_id for media_id, _score in stored]
    scores = dict((m, sc) for m, sc in stored)
    if s["media_id"] and s["media_id"] not in ids:
        ids.insert(0, s["media_id"])
    if all_works and franchise_id:
        ids += [w["media_id"] for w in fr.works_of(db, franchise_id) if w["media_id"] not in ids]
    ids = ids[: (40 if all_works else 6)]
    from_site: dict[int, str] = {}
    for sib in siblings or []:
        if sib["kind"] in GROUPS.get(s["kind"], (s["kind"],)) and sib["media_id"] not in from_site:
            from_site[sib["media_id"]] = sib["source_name"]
            if sib["media_id"] not in ids:
                ids.append(sib["media_id"])
    candidates = []
    for media_id in ids:
        media = _media(db, media_id)
        if media:
            candidates.append({"media": media, "score": scores.get(media_id), "title": best_title(media),
                               "fits": episodes_ok(s["episode_count"], media["episodes"]),
                               "from_site": from_site.get(media_id),
                               "current": media_id == s["media_id"] and s["match_state"] in ("auto", "admin")})
    langs = [{"lang": l["lang"], "episodes": l["episode_count"],
              "url": base + l["path"] + ("" if "?" in l["path"] else "/")}
             for l in db.all("SELECT lang, path, episode_count FROM site_langs WHERE site_season_id = ? "
                             "ORDER BY lang", (s["id"],))]
    history = db.all("SELECT h.*, COALESCE(m.title_english, m.title_romaji) AS new_title FROM match_history h "
                     "LEFT JOIN anilist_media m ON m.id = h.new_media_id WHERE h.site_season_id = ? "
                     "ORDER BY h.id DESC LIMIT 5", (s["id"],))
    work = _media(db, s["media_id"]) if s["media_id"] else None
    parts = season_parts(db, s, work) if s["match_state"] in ("auto", "admin") else []
    work_for_range = work if s["match_state"] in ("auto", "admin") else None
    next_from, next_to = next_free_range(s, work_for_range, parts)
    wrow = db.one("SELECT * FROM works WHERE media_id = ?", (s["media_id"],)) if s["media_id"] else None
    variant = None
    if wrow and wrow["variant_of"]:
        parent = db.one("SELECT w.media_id, w.manual_title, m.title_english, m.title_romaji, m.title_native "
                        "FROM works w LEFT JOIN anilist_media m ON m.id = w.media_id WHERE w.media_id = ?",
                        (wrow["variant_of"],))
        variant = {"label": wrow["variant_label"], "note": wrow["variant_note"], "parent_id": wrow["variant_of"],
                   "parent_title": (parent["manual_title"] or best_title(parent)) if parent else "?"}
    # Saisons d'origine possibles pour une variante : les œuvres de la franchise (pas les variantes).
    parents = [{"id": w["media_id"], "title": w["manual_title"] or best_title(w) or f"AniList {w['media_id']}",
                "kind": w["kind"]} for w in (fr.works_of(db, franchise_id) if franchise_id else [])
               if not w["variant_of"] and not (wrow and w["media_id"] == wrow["media_id"] and variant)]
    return {"season": s, "candidates": candidates, "langs": langs, "history": history, "work": work,
            "variant": variant, "parents": parents,
            "manual_title": wrow["manual_title"] if wrow and wrow["media_id"] < 0 else None,
            "parts": parts, "next_from": next_from, "next_to": next_to,
            "work_title": best_title(work) if work else None,
            "work_fits": episodes_ok(s["episode_count"] + s["episode_offset"], work["episodes"]) if work else True,
            "query": default_query(db, s["id"])}


def page_view(db: Database, page_id: int, all_works: bool = False, siblings: list | None = None) -> dict | None:
    """Tout ce qu'il faut à l'admin pour une fiche de site : infos du site, chaque saison (voir
    season_entry) et le compte des saisons reconnues."""
    page = _page(db, page_id)
    if page is None:
        return None
    base = _site_base(db, page["source_id"])
    franchise = db.one("SELECT * FROM franchises WHERE id = ?", (page["franchise_id"],)) if page["franchise_id"] else None
    try:
        info = json.loads(page["info"] or "{}")
    except (ValueError, KeyError, IndexError):
        info = {}
    rows = _seasons(db, page_id)
    used = {s["media_id"] for s in rows if s["media_id"] and s["match_state"] in ("auto", "admin")}
    others = [r for r in siblings or [] if r["site_page_id"] != page_id and r["media_id"] not in used]
    seasons = [season_entry(db, s, base, page["franchise_id"], all_works, others) for s in rows]
    recognized = sum(1 for e in seasons if e["season"]["match_state"] in ("auto", "admin"))
    return {"page": page, "url": base + page["path"], "info": info, "franchise": franchise, "seasons": seasons,
            "recognized": recognized}


def make_variant(db: Database, season_id: int, parent_id: int, label: str | None, note: str | None = None,
                 user_id: int | None = None, now: int | None = None, actor: str = "admin") -> int:
    """Cette saison du site est une variante de l'œuvre `parent_id` (mini-épisodes, version Kai…).
    - saison reconnue comme une autre œuvre AniList (une version Kai a sa fiche) : cette œuvre est
      marquée variante et rangée dans la franchise de la saison d'origine ;
    - sinon (pas sur AniList, ou reconnue comme la saison d'origine elle-même) : une œuvre manuelle
      (ID < 0) est créée pour elle, ses épisodes restent à part.
    Retourne l'œuvre de la variante."""
    now = int(time.time()) if now is None else now
    label = (label or "").strip()[:60] or "Variante"
    note = (note or "").strip()[:120] or None
    season = db.one("SELECT * FROM site_seasons WHERE id = ?", (season_id,))
    parent = db.one("SELECT * FROM works WHERE media_id = ?", (parent_id,))
    if season is None or parent is None or parent["variant_of"]:
        raise ValueError("saison ou œuvre d'origine inconnue")
    current = season["media_id"] if season["match_state"] in ("auto", "admin") else None
    work = db.one("SELECT * FROM works WHERE media_id = ?", (current,)) if current else None
    if work is not None and current != parent_id:
        if work["franchise_id"] != parent["franchise_id"]:
            fr.attach(db, current, parent["franchise_id"], user_id, now)
        db.execute("UPDATE works SET variant_of = ?, variant_label = ?, variant_note = ?, updated_at = ? "
                   "WHERE media_id = ?", (parent_id, label, note, now, current))
        fr.refresh_display(db, parent["franchise_id"], now)
        return current
    title = db.one("SELECT w.manual_title, m.title_english, m.title_romaji, m.title_native FROM works w "
                   "LEFT JOIN anilist_media m ON m.id = w.media_id WHERE w.media_id = ?", (parent_id,))
    parent_title = title["manual_title"] or best_title(title) or f"AniList {parent_id}"
    with db.transaction():
        new_id = min(db.one("SELECT MIN(media_id) AS m FROM works")["m"] or 0, 0) - 1
        db.execute("INSERT INTO works (media_id, franchise_id, kind, start_date, detached, manual_title, variant_of, "
                   "variant_label, variant_note, created_at, updated_at) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)",
                   (new_id, parent["franchise_id"], parent["kind"], parent["start_date"], f"{parent_title} ({label})",
                    parent_id, label, note, now, now))
        _recognized(db, season_id, new_id, None, actor, user_id, offset=0, now=now)
        db.execute("DELETE FROM episode_map WHERE site_season_id = ?", (season_id,))
    sites.rebind_season(db, season_id, now)
    return new_id


def clear_variant(db: Database, season_id: int, user_id: int | None = None, now: int | None = None) -> None:
    """Ce n'est plus une variante : une œuvre AniList redevient une œuvre normale ; une œuvre manuelle
    est quittée (la saison revient « à vérifier »)."""
    now = int(time.time()) if now is None else now
    season = db.one("SELECT media_id FROM site_seasons WHERE id = ?", (season_id,))
    work = db.one("SELECT * FROM works WHERE media_id = ?", (season["media_id"],)) if season and season["media_id"] else None
    if work is None or not work["variant_of"]:
        raise ValueError("pas une variante")
    if work["media_id"] > 0:
        db.execute("UPDATE works SET variant_of = NULL, variant_label = NULL, variant_note = NULL, updated_at = ? "
                   "WHERE media_id = ?", (now, work["media_id"]))
        return
    with db.transaction():
        _set(db, season_id, None, "pending", None, "admin", user_id, now=now)
    sites.rebind_season(db, season_id, now)


def season_view(db: Database, season_id: int) -> dict | None:
    """Une seule saison (éditeur chargé à la demande) : toutes les œuvres de la franchise proposées."""
    row = db.one("SELECT site_page_id FROM site_seasons WHERE id = ?", (season_id,))
    if row is None:
        return None
    page = _page(db, row["site_page_id"])
    season = next((s for s in _seasons(db, page["id"]) if s["id"] == season_id), None)
    return season_entry(db, season, _site_base(db, page["source_id"]), page["franchise_id"], all_works=True)


GROUP_MAX_PAGES = 12               # fiches montrées au plus dans une demande (grosses franchises)
GROUP_MIN_SCORE = 55               # candidat assez sûr pour rapprocher une fiche sans franchise


def page_groups(db: Database) -> dict[int, str]:
    """Le même anime vu par plusieurs fiches (FrAnime et Anime-Sama, ou plusieurs fiches FrAnime) :
    une clé de groupe par fiche. Fiche rattachée : sa franchise. Fiche sans franchise : la franchise
    de son œuvre reconnue ou de son meilleur candidat, sinon ce candidat, sinon son titre simplifié."""
    work_franchise = {r["media_id"]: r["franchise_id"] for r in db.all("SELECT media_id, franchise_id FROM works")}
    keys: dict[int, str] = {}
    orphans = {}
    for r in db.all("SELECT id, franchise_id, key, title FROM site_pages"):
        if r["franchise_id"]:
            keys[r["id"]] = f"f{r['franchise_id']}"
        else:
            orphans[r["id"]] = r
    if not orphans:
        return keys
    best: dict[int, int] = {}
    for r in db.all("SELECT ss.site_page_id AS pid, ss.media_id, ss.match_state, ss.candidates FROM site_seasons ss "
                    "JOIN site_pages sp ON sp.id = ss.site_page_id WHERE sp.franchise_id IS NULL "
                    "ORDER BY ss.number, ss.part, ss.id"):
        if r["pid"] in best:
            continue
        if r["match_state"] in ("auto", "admin") and r["media_id"]:
            best[r["pid"]] = r["media_id"]
            continue
        try:
            stored = json.loads(r["candidates"] or "[]")
        except ValueError:
            stored = []
        if stored and (stored[0][1] or 0) >= GROUP_MIN_SCORE:
            best[r["pid"]] = stored[0][0]
    for pid, page in orphans.items():
        media_id = best.get(pid)
        if media_id and work_franchise.get(media_id):
            keys[pid] = f"f{work_franchise[media_id]}"
        elif media_id:
            keys[pid] = f"m{media_id}"
        else:
            keys[pid] = "t" + normalize(search_name(page))
    return keys


def _group_members(keys: dict[int, str], page_id: int) -> list[int]:
    key = keys.get(page_id)
    return sorted(pid for pid, k in keys.items() if k == key) if key else [page_id]


def group_view(db: Database, page_ids: list[int], main: int | None = None, all_works: bool = False,
               keep_order: bool = False) -> dict | None:
    """Une « demande » de l'admin : toutes les fiches du même anime, côte à côte. Les fiches qui
    attendent un choix passent en premier ; `main` (page de la fiche) en tête et avec toute la
    franchise proposée. Les œuvres choisies sur une fiche sont suggérées aux autres."""
    if not page_ids:
        return None
    marks = ",".join("?" * len(page_ids))
    pending = {r["site_page_id"] for r in db.all(
        f"SELECT DISTINCT site_page_id FROM site_seasons WHERE site_page_id IN ({marks}) AND +match_state = 'pending'",
        tuple(page_ids))}
    if keep_order:          # après un choix : les fiches restent où l'admin les voyait
        ordered = list(dict.fromkeys(page_ids))[:GROUP_MAX_PAGES]
    else:
        ordered = sorted(page_ids, key=lambda pid: (pid != main, pid not in pending, pid))[:GROUP_MAX_PAGES]
    marks = ",".join("?" * len(ordered))
    siblings = db.all(
        "SELECT ss.site_page_id, ss.kind, ss.media_id, s.name AS source_name FROM site_seasons ss "
        "JOIN site_pages sp ON sp.id = ss.site_page_id JOIN sources s ON s.id = sp.source_id "
        f"WHERE ss.site_page_id IN ({marks}) AND +ss.match_state IN ('auto', 'admin') AND ss.media_id IS NOT NULL "
        "ORDER BY ss.number, ss.id", tuple(ordered))
    with _media_memo():
        views = [v for pid in ordered
                 if (v := page_view(db, pid, all_works=all_works or pid == main, siblings=siblings)) is not None]
    if not views:
        return None
    franchise = next((v["franchise"] for v in views if v["franchise"]), None)
    pending_ids = [e["season"]["id"] for v in views for e in v["seasons"] if e["season"]["match_state"] == "pending"]
    return {"views": views, "title": franchise["title"] if franchise else views[0]["page"]["title"],
            "pending_ids": pending_ids,
            "sources": sorted({v["page"]["source_name"] for v in views}), "more": max(0, len(page_ids) - len(ordered))}


def group_for(db: Database, page_id: int, main: int | None = None, all_works: bool = False,
              keep: list[int] | None = None) -> dict | None:
    """La demande qui contient cette fiche. `keep` = les fiches déjà affichées, dans leur ordre :
    elles restent toutes (même si un choix change leur groupe), les nouvelles s'ajoutent à la fin."""
    members = _group_members(page_groups(db), page_id)
    if keep:
        return group_view(db, keep + [pid for pid in members if pid not in keep], main=main,
                          all_works=all_works, keep_order=True)
    return group_view(db, members, main=main, all_works=all_works)


_review_cache: dict = {"mark": None, "db": None, "value": None}


def review_list(db: Database) -> list[dict]:
    """En cache tant que rien ne bouge (aucune décision, aucune saison ajoutée ou relue) : la liste
    et « Anime suivant » ne refont pas le regroupement (~0,3 s sur une grosse base) à chaque page."""
    mark = tuple(db.one(
        "SELECT (SELECT IFNULL(MAX(id), 0) FROM match_history) AS a, (SELECT IFNULL(MAX(id), 0) FROM site_seasons) AS b, "
        "(SELECT COUNT(*) FROM site_seasons WHERE match_state = 'pending' AND checked_at IS NOT NULL) AS c, "
        "(SELECT COUNT(*) FROM site_pages WHERE franchise_id IS NOT NULL) AS d"))
    if _review_cache["db"] is db and _review_cache["mark"] == mark:
        return _review_cache["value"]
    value = _review_list(db)
    _review_cache.update(mark=mark, db=db, value=value)
    return value


def _review_list(db: Database) -> list[dict]:
    """La liste légère des animes à reconnaître (une ligne par demande) : titre, sites, fiches et
    saisons à vérifier. `page_id` = la fiche à ouvrir (la première qui attend un choix)."""
    pending = db.all(
        "SELECT ss.site_page_id AS pid, COUNT(*) AS n FROM site_seasons ss "
        "WHERE ss.match_state = 'pending' AND ss.checked_at IS NOT NULL GROUP BY ss.site_page_id")
    if not pending:
        return []
    keys = page_groups(db)
    pages = {r["id"]: r for r in db.all("SELECT sp.id, sp.title, sp.franchise_id, s.name AS source_name "
                                        "FROM site_pages sp JOIN sources s ON s.id = sp.source_id")}
    titles = {r["id"]: r["title"] for r in db.all("SELECT id, title FROM franchises")}
    members: dict[str, list[int]] = {}
    for pid, key in keys.items():
        members.setdefault(key, []).append(pid)
    items: dict[str, dict] = {}
    for row in pending:
        page = pages.get(row["pid"])
        if page is None:
            continue
        key = keys.get(row["pid"], f"p{row['pid']}")
        item = items.get(key)
        if item is None:
            group = [pages[p] for p in members.get(key, [row["pid"]]) if p in pages]
            franchise = next((p["franchise_id"] for p in group if p["franchise_id"]), None)
            item = items[key] = {"key": key, "page_id": row["pid"], "pending": 0, "pages": len(group),
                                 "title": titles.get(franchise) or page["title"],
                                 "sources": sorted({p["source_name"] for p in group}),
                                 "linked": franchise is not None}
        item["pending"] += row["n"]
        item["page_id"] = min(item["page_id"], row["pid"])
    # Comme avant : les animes déjà rattachés à une franchise d'abord, puis par fiche.
    return sorted(items.values(), key=lambda i: (not i["linked"], i["page_id"]))


def next_in_list(db: Database, page_id: int) -> dict | None:
    """L'anime suivant de la liste après celui de cette fiche (pour « Anime suivant »)."""
    keys = page_groups(db)
    key = keys.get(page_id, f"p{page_id}")
    items = review_list(db)
    for index, item in enumerate(items):
        if item["key"] == key:
            return items[index + 1] if index + 1 < len(items) else None
    return items[0] if items else None


def review_queue(db: Database, limit: int = 15):
    """Les demandes qui ont des saisons à vérifier : chaque anime une seule fois, avec toutes ses
    fiches (FrAnime et Anime-Sama ensemble)."""
    pages = db.all(
        "SELECT DISTINCT sp.id FROM site_seasons ss JOIN site_pages sp ON sp.id = ss.site_page_id "
        "WHERE ss.match_state = 'pending' AND ss.checked_at IS NOT NULL ORDER BY sp.franchise_id IS NULL, sp.id "
        "LIMIT ?", (limit * 8,))
    if not pages:
        return []
    keys = page_groups(db)
    members: dict[str, list[int]] = {}
    for pid, key in keys.items():
        members.setdefault(key, []).append(pid)
    with _media_memo():
        return _queue_groups(db, pages, keys, members, limit)


def _queue_groups(db: Database, pages, keys: dict, members: dict, limit: int) -> list:
    groups, seen = [], set()
    for p in pages:
        key = keys.get(p["id"], f"p{p['id']}")
        if key in seen:
            continue
        seen.add(key)
        if (group := group_view(db, sorted(members.get(key, [p["id"]])))) is not None:
            groups.append(group)
        if len(groups) >= limit:
            break
    return groups


def search_pages(db: Database, query: str, limit: int = 50):
    """Fiches de site par titre, clé, ou titre AniList d'une de leurs œuvres (pour revenir sur un choix)."""
    like = f"%{query.strip()}%"
    return db.all(
        "SELECT sp.id, sp.title, sp.key, s.name AS source_name, f.title AS franchise_title, "
        "SUM(ss.match_state IN ('auto', 'admin')) AS recognized, COUNT(ss.id) AS seasons, "
        "SUM(ss.match_state = 'pending') AS pending FROM site_pages sp JOIN sources s ON s.id = sp.source_id "
        "LEFT JOIN franchises f ON f.id = sp.franchise_id LEFT JOIN site_seasons ss ON ss.site_page_id = sp.id "
        "WHERE sp.title LIKE ? OR sp.key LIKE ? OR f.title LIKE ? OR EXISTS (SELECT 1 FROM site_seasons x "
        "JOIN anilist_media m ON m.id = x.media_id WHERE x.site_page_id = sp.id AND (m.title_english LIKE ? "
        "OR m.title_romaji LIKE ?)) GROUP BY sp.id ORDER BY sp.title LIMIT ?",
        (like, like, like, like, like, limit))


def _work_title(db: Database, media_id: int) -> str | None:
    media = _media(db, media_id)
    return best_title(media) if media else None


def recent_decisions(db: Database, limit: int = 30):
    return db.all(
        "SELECT h.*, ss.label, ss.site_page_id, sp.title AS page_title, s.name AS source_name, "
        "COALESCE(m.title_english, m.title_romaji) AS new_title FROM match_history h "
        "JOIN site_seasons ss ON ss.id = h.site_season_id JOIN site_pages sp ON sp.id = ss.site_page_id "
        "JOIN sources s ON s.id = sp.source_id LEFT JOIN anilist_media m ON m.id = h.new_media_id "
        "ORDER BY h.id DESC LIMIT ?", (limit,))


def stats(db: Database) -> dict:
    rows = db.all("SELECT match_state, COUNT(*) AS n FROM site_seasons GROUP BY match_state")
    counts = {r["match_state"]: r["n"] for r in rows}
    counts["franchises"] = db.one("SELECT COUNT(*) AS n FROM franchises")["n"]
    counts["to_review"] = db.one("SELECT COUNT(*) AS n FROM site_seasons ss WHERE match_state = 'pending' "
                                 "AND checked_at IS NOT NULL")["n"]
    return counts


# --- Arrière-plan ---------------------------------------------------------------------------------------

class Recognizer:
    """Thread unique : reconnaît les pages en attente, et relit les franchises de temps en temps."""

    FRANCHISE_REFRESH_EVERY = 3600

    def __init__(self, db: Database, client: AniListClient | None = None, idle: float = 30):
        self.db = db
        self.client = client or AniListClient()
        self.idle = idle
        self.stop = threading.Event()
        self._last_refresh = 0.0

    def run_once(self) -> int:
        done = 0
        try:
            if time.time() - self._last_refresh > self.FRANCHISE_REFRESH_EVERY:
                self._last_refresh = time.time()
                done += fr.refresh_some(self.db, self.client)
            for page in pages_to_check(self.db):
                if self.stop.is_set():
                    break
                recognize_page(self.db, self.client, page["id"])
                done += 1
        except RateLimited as exc:
            log.warning("AniList : %s", exc)
            self.stop.wait(exc.retry_after)
        except AniListError as exc:
            log.warning("AniList : %s", exc)
            self.stop.wait(60)
        return done

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                done = self.run_once()
            except Exception:
                log.exception("Erreur inattendue dans la reconnaissance")
                done = 0
            if done == 0:
                self.stop.wait(self.idle)

    def start(self) -> None:
        threading.Thread(target=self.run, name="recognizer", daemon=True).start()
