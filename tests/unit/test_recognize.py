"""Plan v3, étape 5 : reconnaissance des pages de site (ancre + franchise), sur de vraies fiches
AniList (tests/fixtures/anilist/franchises.json). Cas Date A Live : Anime-Sama (5 saisons, film,
OAV), FrAnime (fiche « Date A Live » et fiche séparée « Date A Bullet » rangée en saisons)."""
import json
import tempfile
import unittest
from difflib import SequenceMatcher
from pathlib import Path

from apps.server.core import recognize as rc
from apps.server.core import sites
from apps.server.core.anilist import normalize
from apps.server.core.db import open_server_db
from apps.server.scrapers.base import EpisodeLinkRef, SeasonLangPage, SeasonRef, SeriesDetails
from tests.unit.test_franchises import MEDIA

NOW = 1_800_000_000
ANIME_SAMA, FRANIME = 1, 2
ANIKOTO = 4                         # id de la source dans une base neuve (migration 032)
DAL_TV = [15583, 19163, 100722, 116605, 151380]


class FakeAniList:
    """Recherche approximative sur les titres enregistrés (comme AniList : les plus proches d'abord)."""

    def __init__(self):
        self.searches = []

    def search(self, text):
        self.searches.append(text)
        query = normalize(text)
        ranked = []
        for media in MEDIA.values():
            titles = [normalize(t) for t in (media["title"].get("romaji"), media["title"].get("english")) if t]
            ratio = max((SequenceMatcher(None, query, t).ratio() for t in titles), default=0)
            if ratio >= 0.5:
                ranked.append((ratio, media["id"]))
        ranked.sort(key=lambda r: (-r[0], r[1]))
        return [MEDIA[i] for _, i in ranked[:6]]

    def media_batch(self, ids):
        return [MEDIA[i] for i in ids if i in MEDIA]

    MAL = {999: 19163}                     # id MyAnimeList -> fiche AniList (Date A Live II)

    def media_by_mal(self, mal_id):
        self.searches.append(f"mal:{mal_id}")
        return MEDIA.get(self.MAL.get(mal_id))


class RecognizeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = open_server_db(Path(self.tmp.name) / "server.db")
        self.client = FakeAniList()

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def page(self, source, key, title, seasons):
        """seasons = [(label, path, kind, number, part, épisodes)]"""
        page_id = sites.store_page(self.db, source, SeriesDetails(key=key, title=title, path=f"/{key}/", seasons=[]), NOW)
        ids = {}
        for label, path, kind, number, part, count in seasons:
            season_id = sites.store_season(self.db, page_id, SeasonRef(label=label, path=path, lang="vostfr",
                                                                       number=number, part=part, kind=kind), NOW)
            sites.store_lang(self.db, season_id, SeasonLangPage(
                lang="vostfr", path=f"{path}/vostfr", available_langs=["vostfr"], jeton=None,
                episodes=[[EpisodeLinkRef(link_key=f"{path}#{n}", host="vidmoly.to")] for n in range(1, count + 1)]),
                NOW)
            ids[label] = season_id
        return page_id, ids

    def anime_sama_dal(self):
        return self.page(ANIME_SAMA, "date-a-live", "Date A Live", [
            ("Saison 1", "/date-a-live/saison1", "tv", 1, 1, 12),
            ("Saison 2", "/date-a-live/saison2", "tv", 2, 1, 10),
            ("Saison 3", "/date-a-live/saison3", "tv", 3, 1, 12),
            ("Saison 4", "/date-a-live/saison4", "tv", 4, 1, 12),
            ("Saison 5", "/date-a-live/saison5", "tv", 5, 1, 12),
            ("Mayuri Judgment", "/date-a-live/film", "film", 1, 1, 1),
            ("OAV", "/date-a-live/oav", "ova", 1, 1, 2),
        ])

    def test_mal_id_from_the_site_wins(self):
        """Anikoto : une fiche = une œuvre, avec son id MyAnimeList -> l'œuvre AniList exacte, même
        quand le titre anglais du site ne ressemble à rien de connu."""
        _, ids = self.page(ANIKOTO, "zzz-xyzzy-qq1", "Zzz Xyzzy", [("Saison 1", "/watch/zzz", "tv", 1, 1, 10)])
        season = ids["Saison 1"]
        rc.recognize_page(self.db, self.client, self.db.one("SELECT id FROM site_pages WHERE key = 'zzz-xyzzy-qq1'")["id"], NOW)
        self.assertEqual(self.state(season), (None, "pending"))          # par le nom : rien
        checked = self.db.one("SELECT checked_at FROM site_seasons WHERE id = ?", (season,))["checked_at"]
        self.assertIsNotNone(checked)
        # Le site donne l'id MAL au passage suivant : la saison est retentée tout de suite.
        page_id = sites.store_page(self.db, ANIKOTO, SeriesDetails(key="zzz-xyzzy-qq1", title="Zzz Xyzzy", path="/watch/zzz",
                                                                    seasons=[], info={"mal": 999}), NOW + 10)
        self.assertIsNone(self.db.one("SELECT checked_at FROM site_seasons WHERE id = ?", (season,))["checked_at"])
        self.assertEqual(rc.recognize_page(self.db, self.client, page_id, NOW + 20), 1)
        self.assertEqual(self.state(season), (19163, "auto"))
        self.assertIn("mal:999", self.client.searches)

    def test_unknown_mal_id_falls_back_to_the_name(self):
        page_id, ids = self.page(ANIKOTO, "date-a-live-ii-abc12", "Date A Live II", [("Saison 1", "/watch/dal2", "tv", 1, 1, 10)])
        self.db.execute("UPDATE site_pages SET info = ? WHERE id = ?", ('{"mal": 4242}', page_id))
        rc.recognize_page(self.db, self.client, page_id, NOW)
        self.assertIn("mal:4242", self.client.searches)
        self.assertNotEqual(self.state(ids["Saison 1"])[1], "error")

    def state(self, season_id):
        row = self.db.one("SELECT media_id, match_state, episode_offset FROM site_seasons WHERE id = ?", (season_id,))
        return row["media_id"], row["match_state"]

    # --- Anime-Sama : une ancre, le reste dans la franchise ---------------------------------------

    def test_anime_sama_whole_page(self):
        page_id, ids = self.anime_sama_dal()
        done = rc.recognize_page(self.db, self.client, page_id, NOW)
        self.assertEqual(done, 7)
        self.assertEqual([self.state(ids[f"Saison {n}"]) for n in range(1, 6)], [(m, "auto") for m in DAL_TV])
        self.assertEqual(self.state(ids["Mayuri Judgment"]), (20741, "auto"))      # par le nom du panneau
        # Panneau « OAV » avec 2 épisodes = les 2 OAV de la franchise, un épisode chacun.
        mapped = self.db.all("SELECT site_episode, media_id FROM episode_map WHERE site_season_id = ? "
                             "ORDER BY site_episode", (ids["OAV"],))
        self.assertEqual([(r["site_episode"], r["media_id"]) for r in mapped], [(1, 17641), (2, 20767)])
        self.assertEqual(len(self.client.searches), 1)                             # une seule recherche (l'ancre)
        page = self.db.one("SELECT franchise_id FROM site_pages WHERE id = ?", (page_id,))
        self.assertEqual(self.db.one("SELECT title FROM franchises WHERE id = ?", (page["franchise_id"],))["title"],
                         "Date A Live")
        # Les liens de la saison 2 sont rangés sous Date A Live II, épisodes 1 à 10.
        rows = self.db.all("SELECT we.media_id, we.number FROM link_keys lk JOIN work_episodes we "
                           "ON we.id = lk.episode_id JOIN site_langs sl ON sl.id = lk.site_lang_id "
                           "WHERE sl.site_season_id = ? ORDER BY we.number", (ids["Saison 2"],))
        self.assertEqual([(r["media_id"], r["number"]) for r in rows], [(19163, n) for n in range(1, 11)])
        # Rien à refaire ensuite.
        self.assertEqual(rc.recognize_page(self.db, self.client, page_id, NOW + 10), 0)

    def test_variant_mini_episodes(self):
        """« Mini Episodes » (pas sur AniList) = variante de la saison 1 : œuvre à part, ses épisodes
        restent séparés ; page de l'anime : seconde ligne « Version » ; « tout l'anime » ne la prend pas."""
        from apps.server.core import browse, jobs
        page_id, ids = self.anime_sama_dal()
        rc.recognize_page(self.db, self.client, page_id, NOW)
        mini = sites.store_season(self.db, page_id, SeasonRef(label="Mini Episodes", path="/date-a-live/mini",
                                                              lang="vostfr", number=1, kind="ova"), NOW)
        sites.store_lang(self.db, mini, SeasonLangPage(
            lang="vostfr", path="/date-a-live/mini/vostfr", available_langs=["vostfr"], jeton=None,
            episodes=[[EpisodeLinkRef(link_key=f"/mini#{n}", host="vidmoly.to")] for n in range(1, 4)]), NOW)
        rc.set_state(self.db, mini, "unknown", None)
        work = rc.make_variant(self.db, mini, DAL_TV[0], "Mini-épisodes", "ép. 1 à 3", None, now=NOW)
        self.assertLess(work, 0)
        row = self.db.one("SELECT * FROM works WHERE media_id = ?", (work,))
        self.assertEqual((row["variant_of"], row["variant_label"], row["variant_note"]), (DAL_TV[0], "Mini-épisodes", "ép. 1 à 3"))
        numbers = [r["number"] for r in self.db.all(
            "SELECT we.number FROM link_keys lk JOIN work_episodes we ON we.id = lk.episode_id "
            "WHERE lk.key LIKE '/mini#%' ORDER BY we.number")]
        self.assertEqual(numbers, [1, 2, 3])                                       # pas mélangés à la saison 1
        entry = next(e for e in rc.page_view(self.db, page_id)["seasons"] if e["season"]["id"] == mini)
        self.assertEqual(entry["variant"]["label"], "Mini-épisodes")
        franchise = self.db.one("SELECT franchise_id FROM site_pages WHERE id = ?", (page_id,))["franchise_id"]
        detail = browse.franchise_detail(self.db, franchise)
        self.assertNotIn(work, [s["season"]["id"] for s in detail["seasons"]])     # pas une « Saison 6 »
        first = next(s for s in detail["seasons"] if s["season"]["id"] == DAL_TV[0])
        self.assertEqual([v["season"]["id"] for v in first["variants"]], [work])
        self.assertNotIn(work, jobs.work_numbers(self.db, franchise))             # ne décale pas les saisons Plex
        self.assertEqual(self.db.one("SELECT title FROM franchises WHERE id = ?", (franchise,))["title"], "Date A Live")
        payload = jobs._episode_payload(self.db, {
            "id": 1, "franchise_id": franchise, "media_id": work, "kind": "ova", "number": 2, "title": None,
            "lang": "vostfr", "franchise_title": "Date A Live", "franchise_year": 2013, "work_year": None,
            "work_title": None, "variant_of": DAL_TV[0], "variant_label": "Mini-épisodes"}, {})
        self.assertEqual((payload["series_title"], payload["season_number"], payload["season_kind"]),
                         ("Date A Live (Mini-épisodes)", 1, "tv"))                # série à part dans Plex
        rc.clear_variant(self.db, mini, None, now=NOW)
        self.assertEqual(self.state(mini), (None, "pending"))

    def test_site_variants_are_filed_under_their_season(self):
        """Anime-Sama « Kai » / « Sans fillers » : jamais une saison normale ; rangées d'office comme
        variantes de la saison 1, leurs épisodes à part."""
        page_id, ids = self.anime_sama_dal()
        kai = sites.store_season(self.db, page_id, SeasonRef(label="Kai", path="/date-a-live/kai", lang="vostfr",
                                                             number=1, variant="Version Kai"), NOW)
        sites.store_lang(self.db, kai, SeasonLangPage(
            lang="vostfr", path="/date-a-live/kai/vostfr", available_langs=["vostfr"], jeton=None,
            episodes=[[EpisodeLinkRef(link_key=f"/kai#{n}", host="vidmoly.to")] for n in range(1, 3)]), NOW)
        rc.recognize_page(self.db, self.client, page_id, NOW)
        self.assertEqual(self.state(ids["Saison 1"]), (DAL_TV[0], "auto"))           # pas dérangée par Kai
        media, state = self.state(kai)
        self.assertEqual(state, "auto")
        work = self.db.one("SELECT * FROM works WHERE media_id = ?", (media,))
        self.assertEqual((work["variant_of"], work["variant_label"]), (DAL_TV[0], "Version Kai"))
        self.assertLess(media, 0)
        # Un hors-série quelconque (spin-off) n'est pas rangé d'office : il attend l'admin.
        spin = sites.store_season(self.db, page_id, SeasonRef(label="Spin-off", path="/date-a-live/saison2hs",
                                                              lang="vostfr", number=2, variant="Spin-off"), NOW)
        rc.recognize_page(self.db, self.client, page_id, NOW)
        self.assertEqual(self.state(spin), (None, "pending"))
        # L'admin choisit pour « Kai » la fiche de la saison 1 elle-même : ça reste une variante à part.
        rc.clear_variant(self.db, kai, None, now=NOW)
        rc.approve(self.db, self.client, kai, DAL_TV[0], None, now=NOW)
        media, state = self.state(kai)
        self.assertLess(media, 0)
        self.assertEqual(self.db.one("SELECT variant_of FROM works WHERE media_id = ?", (media,))["variant_of"], DAL_TV[0])
        self.assertEqual(self.state(ids["Saison 1"]), (DAL_TV[0], "auto"))

    def test_parts_are_the_same_work(self):
        page_id, ids = self.page(ANIME_SAMA, "date-a-live", "Date A Live", [
            ("Saison 1", "/dal/saison1", "tv", 1, 1, 12),
            ("Saison 2", "/dal/saison2", "tv", 2, 1, 5),
            ("Saison 2 partie 2", "/dal/saison2-2", "tv", 2, 2, 5),
            ("Saison 3", "/dal/saison3", "tv", 3, 1, 12),
        ])
        rc.recognize_page(self.db, self.client, page_id, NOW)
        part2 = self.db.one("SELECT media_id, episode_offset FROM site_seasons WHERE id = ?", (ids["Saison 2 partie 2"],))
        self.assertEqual((part2["media_id"], part2["episode_offset"]), (19163, 5))  # épisodes 6 à 10 de DAL II
        numbers = [r["number"] for r in self.db.all(
            "SELECT we.number FROM link_keys lk JOIN work_episodes we ON we.id = lk.episode_id "
            "JOIN site_langs sl ON sl.id = lk.site_lang_id WHERE sl.site_season_id = ? ORDER BY we.number",
            (ids["Saison 2 partie 2"],))]
        self.assertEqual(numbers, [6, 7, 8, 9, 10])
        self.assertEqual(self.state(ids["Saison 3"]), (100722, "auto"))

    def test_long_show_split_into_site_seasons(self):
        """Un site découpe une longue série AniList en « saisons » : même œuvre, décalages cumulés."""
        long_show = json.loads(json.dumps(MEDIA[15583]))
        long_show["episodes"] = 36
        MEDIA_BACKUP = MEDIA[15583]
        MEDIA[15583] = long_show
        try:
            page_id, ids = self.page(ANIME_SAMA, "date-a-live", "Date A Live", [
                ("Saison 1", "/dal/saison1", "tv", 1, 1, 12),
                ("Saison 2", "/dal/saison2", "tv", 2, 1, 12),
                ("Saison 3", "/dal/saison3", "tv", 3, 1, 12),
                ("Saison 4", "/dal/saison4", "tv", 4, 1, 10),
            ])
            rc.recognize_page(self.db, self.client, page_id, NOW)
        finally:
            MEDIA[15583] = MEDIA_BACKUP
        rows = {label: self.db.one("SELECT media_id, episode_offset FROM site_seasons WHERE id = ?", (sid,))
                for label, sid in ids.items()}
        self.assertEqual([(rows[f"Saison {n}"]["media_id"], rows[f"Saison {n}"]["episode_offset"]) for n in (1, 2, 3)],
                         [(15583, 0), (15583, 12), (15583, 24)])
        self.assertEqual(rows["Saison 4"]["media_id"], 19163)                     # l'œuvre est finie : la suite

    def test_episode_count_mismatch_goes_to_admin(self):
        page_id, ids = self.page(ANIME_SAMA, "date-a-live", "Date A Live", [
            ("Saison 1", "/dal/saison1", "tv", 1, 1, 12),
            ("Saison 2", "/dal/saison2", "tv", 2, 1, 25),          # 25 épisodes : ce n'est pas DAL II (10)
        ])
        rc.recognize_page(self.db, self.client, page_id, NOW)
        season = self.db.one("SELECT * FROM site_seasons WHERE id = ?", (ids["Saison 2"],))
        self.assertEqual(season["match_state"], "pending")
        self.assertEqual(json.loads(season["candidates"])[0][0], 19163)   # proposée en premier à l'admin
        queue = rc.review_queue(self.db)
        self.assertEqual(queue[0]["views"][0]["page"]["id"], page_id)

    # --- FrAnime : la deuxième fiche rejoint la même franchise -------------------------------------

    def test_same_anime_on_two_sites_is_one_request(self):
        """FrAnime et Anime-Sama du même anime : une seule demande, et l'œuvre choisie sur une
        fiche est proposée sur l'autre (« choisi sur … »)."""
        sama, sama_ids = self.page(ANIME_SAMA, "date-a-live", "Date A Live", [
            ("Saison 1", "/dal/saison1", "tv", 1, 1, 12),
            ("Saison 2", "/dal/saison2", "tv", 2, 1, 25),          # pas DAL II : à vérifier
        ])
        rc.recognize_page(self.db, self.client, sama, NOW)
        fra, fra_ids = self.page(FRANIME, "7839", "Date A Live II", [
            ("Saison 1", "/anime/dal2?s=1", "tv", 1, 1, 30),        # pas cohérent non plus
        ])
        rc.recognize_page(self.db, self.client, fra, NOW)
        self.assertEqual(self.state(fra_ids["Saison 1"])[1], "pending")
        self.assertEqual(self.state(sama_ids["Saison 2"])[1], "pending")
        queue = rc.review_queue(self.db)
        self.assertEqual(len(queue), 1)
        self.assertEqual(sorted(v["page"]["id"] for v in queue[0]["views"]), sorted([sama, fra]))
        self.assertEqual(queue[0]["sources"], ["anime-sama", "franime"])
        # Choix fait sur Anime-Sama → proposé sur FrAnime.
        rc.approve(self.db, self.client, sama_ids["Saison 2"], 19163, None)
        group = rc.group_for(self.db, fra)
        fra_view = next(v for v in group["views"] if v["page"]["id"] == fra)
        suggested = {c["media"]["id"]: c["from_site"] for c in fra_view["seasons"][0]["candidates"]}
        self.assertEqual(suggested.get(19163), "anime-sama")
        self.assertEqual(rc.group_for(self.db, fra, main=fra)["views"][0]["page"]["id"], fra)
        # Après un choix, les fiches affichées gardent leur place (pas de retri, aucune ne disparaît).
        shown = [sama, fra]
        kept = rc.group_for(self.db, fra, main=fra, keep=shown)
        self.assertEqual([v["page"]["id"] for v in kept["views"]], shown)
        other, _ = self.page(FRANIME, "1234", "Autre chose", [("Saison 1", "/anime/autre?s=1", "tv", 1, 1, 3)])
        kept = rc.group_for(self.db, fra, main=fra, keep=[sama, other, fra])
        self.assertEqual([v["page"]["id"] for v in kept["views"]], [sama, other, fra])

    def test_two_sites_one_franchise(self):
        sama, _ = self.anime_sama_dal()
        rc.recognize_page(self.db, self.client, sama, NOW)
        fra, ids = self.page(FRANIME, "7839", "Date A Live", [
            ("Saison 1", "/anime/date-a-live?s=1", "tv", 1, 1, 12),
            ("Saison 2", "/anime/date-a-live?s=2", "tv", 2, 1, 10),
        ])
        rc.recognize_page(self.db, self.client, fra, NOW)
        self.assertEqual([self.state(ids["Saison 1"]), self.state(ids["Saison 2"])],
                         [(15583, "auto"), (19163, "auto")])
        franchises = {r["franchise_id"] for r in self.db.all("SELECT franchise_id FROM site_pages")}
        self.assertEqual(len(franchises), 1)
        # Même épisode, deux sites : une seule liste d'épisodes pour l'œuvre.
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM work_episodes WHERE media_id = 15583")["n"], 12)

    def test_alternate_titles_from_the_site(self):
        """FrAnime appelle toute la fiche Date A Live « Date A Live: Date to Date » (nom de l'OAV) ;
        ses autres titres permettent quand même de reconnaître la saison 1."""
        page_id, ids = self.page(FRANIME, "7839", "Date A Live: Date to Date", [
            ("Saison 1", "/anime/dal?s=1", "tv", 1, 1, 12), ("Saison 2", "/anime/dal?s=2", "tv", 2, 1, 10)])
        rc.recognize_page(self.db, self.client, page_id, NOW)
        self.assertEqual(self.state(ids["Saison 1"])[1], "pending")               # sans autres titres : pas sûr
        self.db.execute("UPDATE site_pages SET info = ? WHERE id = ?",
                        (json.dumps({"titles": ["Date A Live: Date to Date", "Date A Live"]}), page_id))
        self.db.execute("UPDATE site_seasons SET checked_at = NULL")
        rc.recognize_page(self.db, self.client, page_id, NOW + 1)
        self.assertEqual([self.state(ids["Saison 1"]), self.state(ids["Saison 2"])],
                         [(15583, "auto"), (19163, "auto")])

    def test_nothing_found_tries_other_site_titles(self):
        page_id, ids = self.page(FRANIME, "8000", "Gekijouban Qqqq : Wwww", [("Film 1", "/anime/m?s=1", "film", 1, 1, 1)])
        self.db.execute("UPDATE site_pages SET info = ? WHERE id = ?",
                        (json.dumps({"titles": ["Gekijouban Qqqq : Wwww", "Date A Live Movie: Mayuri Judgement"]}),
                         page_id))
        rc.recognize_page(self.db, self.client, page_id, NOW)
        season = self.db.one("SELECT media_id, candidates FROM site_seasons WHERE id = ?", (ids["Film 1"],))
        found = (season["media_id"],) if season["media_id"] else [c[0] for c in json.loads(season["candidates"])]
        self.assertIn(20741, found)

    def test_bullet_as_seasons_needs_admin_then_chains(self):
        sama, _ = self.anime_sama_dal()
        rc.recognize_page(self.db, self.client, sama, NOW)
        bullet, ids = self.page(FRANIME, "9001", "Date A Bullet", [
            ("Saison 1", "/anime/date-a-bullet?s=1", "tv", 1, 1, 1),
            ("Saison 2", "/anime/date-a-bullet?s=2", "tv", 2, 1, 1),
        ])
        rc.recognize_page(self.db, self.client, bullet, NOW)
        first = self.db.one("SELECT * FROM site_seasons WHERE id = ?", (ids["Saison 1"],))
        self.assertEqual(first["match_state"], "pending")                         # deux films presque pareils
        self.assertIn(111852, [c[0] for c in json.loads(first["candidates"])])
        # L'admin choisit : la saison 2 suit toute seule (suite du film = 2e film).
        rc.approve(self.db, self.client, ids["Saison 1"], 111852, user_id=None, now=NOW)
        self.assertEqual(self.state(ids["Saison 1"]), (111852, "admin"))
        self.assertEqual(self.state(ids["Saison 2"]), (121034, "auto"))
        page = self.db.one("SELECT franchise_id FROM site_pages WHERE id = ?", (bullet,))
        dal = self.db.one("SELECT franchise_id FROM site_pages WHERE id = ?", (sama,))
        self.assertEqual(page["franchise_id"], dal["franchise_id"])               # même franchise que Date A Live

    # --- Gestes et annulation -----------------------------------------------------------------------

    def test_undo_keeps_it_for_the_admin(self):
        page_id, ids = self.anime_sama_dal()
        rc.recognize_page(self.db, self.client, page_id, NOW)
        last = self.db.one("SELECT id FROM match_history WHERE site_season_id = ? ORDER BY id DESC LIMIT 1",
                           (ids["Saison 3"],))["id"]
        rc.undo(self.db, last, user_id=None, now=NOW + 1)
        self.assertEqual(self.state(ids["Saison 3"]), (None, "pending"))
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM link_keys lk JOIN site_langs sl ON sl.id = "
                                     "lk.site_lang_id WHERE sl.site_season_id = ? AND lk.episode_id IS NOT NULL",
                                     (ids["Saison 3"],))["n"], 0)
        rc.recognize_page(self.db, self.client, page_id, NOW + 2)                  # pas refaite toute seule
        self.assertEqual(self.state(ids["Saison 3"]), (None, "pending"))
        self.assertIn(page_id, [v["page"]["id"] for g in rc.review_queue(self.db) for v in g["views"]])
        later = NOW + rc.RETRY_AFTER + 10
        self.assertEqual(rc.pages_to_check(self.db, now=later), [])               # jamais repris automatiquement

    def test_unknown_ignored_offset(self):
        page_id, ids = self.anime_sama_dal()
        rc.recognize_page(self.db, self.client, page_id, NOW)
        rc.set_state(self.db, ids["Mayuri Judgment"], "ignored", user_id=None, now=NOW)
        self.assertEqual(self.state(ids["Mayuri Judgment"]), (None, "ignored"))
        rc.set_offset(self.db, ids["Saison 2"], -2, user_id=None, now=NOW)
        first = self.db.one("SELECT we.number FROM link_keys lk JOIN work_episodes we ON we.id = lk.episode_id "
                            "WHERE lk.key = '/date-a-live/saison2#3'")
        self.assertEqual(first["number"], 1)                                      # épisode 3 du site = épisode 1
        self.assertIsNone(self.db.one("SELECT episode_id FROM link_keys WHERE key = '/date-a-live/saison2#1'")
                          ["episode_id"])                                         # avant l'épisode 1 : aucun
        self.assertEqual(self.state(ids["Saison 2"]), (19163, "admin"))

    def test_admin_search_with_own_text(self):
        bullet, ids = self.page(FRANIME, "9001", "Date A Bullet", [("Saison 1", "/b/s1", "tv", 1, 1, 1)])
        self.assertEqual(rc.default_query(self.db, ids["Saison 1"]), "date a bullet")
        found = rc.search_for_season(self.db, self.client, ids["Saison 1"], "Date A Bullet Nightmare or Queen", NOW)
        self.assertEqual(found[0][0], 121034)
        candidates = json.loads(self.db.one("SELECT candidates FROM site_seasons WHERE id = ?",
                                            (ids["Saison 1"],))["candidates"])
        self.assertEqual(candidates[0][0], 121034)                                 # proposé en premier
        self.assertEqual(self.state(ids["Saison 1"]), (None, "pending"))           # rien n'est décidé

    def test_admin_search_drops_words_when_nothing_found(self):
        _, ids = self.page(FRANIME, "9002", "Date A Bullet", [("Saison 1", "/b2/s1", "tv", 1, 1, 1)])
        class Literal(FakeAniList):                  # comme AniList : le texte tel quel, sinon rien
            def search(self, text):
                return super().search(text) if text == "Date A Bullet" else []
        found = rc.search_for_season(self.db, Literal(), ids["Saison 1"], "Date A Bullet Zzzzqqq", NOW)
        self.assertEqual(rc.search_for_season.used, "Date A Bullet")
        self.assertIn(111852, [c[0] for c in found])

    def test_season_with_several_works_by_range(self):
        """Le site met Date A Live I, II et III dans une seule saison de 34 épisodes : une plage par œuvre."""
        page_id, ids = self.page(ANIME_SAMA, "date-a-live", "Date A Live", [("Saison 1", "/dal/s1", "tv", 1, 1, 34)])
        season = ids["Saison 1"]
        rc.approve(self.db, self.client, season, 15583, user_id=None, now=NOW)
        entry = rc.season_view(self.db, season)
        self.assertEqual((entry["next_from"], entry["next_to"]), (13, 34))        # DAL I a 12 épisodes
        rc.add_part(self.db, self.client, season, 19163, 13, 22, user_id=None, now=NOW)     # DAL II : 10 ép.
        entry = rc.season_view(self.db, season)
        self.assertEqual((entry["next_from"], entry["next_to"]), (23, 34))        # la suite à couvrir
        rc.add_part(self.db, self.client, season, 100722, 23, 34, user_id=None, now=NOW)    # DAL III : 12 ép.
        mapping = {r["site_episode"]: (r["media_id"], r["number"]) for r in self.db.all(
            "SELECT lk.site_episode, we.media_id, we.number FROM link_keys lk JOIN work_episodes we ON we.id = lk.episode_id")}
        self.assertEqual([mapping[n] for n in (12, 13, 22, 23, 34)],
                         [(15583, 12), (19163, 1), (19163, 10), (100722, 1), (100722, 12)])
        parts = rc.season_view(self.db, season)["parts"]
        self.assertEqual([(p["media_id"], p["first"], p["last"], p["main"]) for p in parts],
                         [(15583, 1, 12, True), (19163, 13, 22, False), (100722, 23, 34, False)])
        # Une plage au milieu peut être reprise ; une plage rendue à l'œuvre principale disparaît.
        rc.add_part(self.db, self.client, season, 15583, 13, 22, user_id=None, start=13, now=NOW)
        parts = rc.season_view(self.db, season)["parts"]
        self.assertEqual([(p["media_id"], p["first"], p["last"]) for p in parts], [(15583, 1, 22), (100722, 23, 34)])
        rc.clear_parts(self.db, season, user_id=None, now=NOW)
        self.assertEqual(rc.season_view(self.db, season)["parts"], [])
        with self.assertRaises(ValueError):
            rc.add_part(self.db, self.client, season, 19163, 20, 10, user_id=None, now=NOW)   # plage à l'envers

    def test_range_can_reach_announced_episodes(self):
        """Nakanime : 24 épisodes annoncés, 3 seulement avec un lecteur pour l'instant -> 13–24 accepté."""
        _, ids = self.page(FRANIME, "7778", "Date A Live", [("OAV 3", "/anime/dal?s=3&k=ova", "ova", 3, 1, 3)])
        season = ids["OAV 3"]
        with self.assertRaises(ValueError):
            rc.add_part(self.db, self.client, season, 20767, 13, 24, user_id=None, now=NOW)
        self.db.execute("UPDATE site_seasons SET announced = 24 WHERE id = ?", (season,))
        rc.add_part(self.db, self.client, season, 17641, 1, 12, user_id=None, now=NOW)
        rc.add_part(self.db, self.client, season, 20767, 13, 24, user_id=None, now=NOW)
        parts = rc.season_view(self.db, season)["parts"]
        self.assertEqual([(p["media_id"], p["first"], p["last"]) for p in parts], [(17641, 1, 12), (20767, 13, 24)])

    def test_pending_season_split_into_two_works(self):
        """Une « OAV 3 » de 5 épisodes = OAV A (3 ép.) puis OAV B (2 ép.), saison encore à vérifier."""
        _, ids = self.page(FRANIME, "7777", "Date A Live", [("OAV 3", "/anime/dal?s=3&k=ova", "ova", 3, 1, 3)])
        season = ids["OAV 3"]
        self.assertEqual(self.state(season), (None, "pending"))
        entry = rc.season_view(self.db, season)
        self.assertEqual((entry["next_from"], entry["next_to"]), (1, 3))
        rc.add_part(self.db, self.client, season, 17641, 1, 1, user_id=None, now=NOW)     # 1re plage : œuvre principale
        self.assertEqual(self.state(season), (17641, "admin"))
        rc.add_part(self.db, self.client, season, 20767, 2, 3, user_id=None, now=NOW)
        parts = rc.season_view(self.db, season)["parts"]
        self.assertEqual([(p["media_id"], p["first"], p["last"]) for p in parts], [(17641, 1, 1), (20767, 2, 3)])
        mapping = {r["site_episode"]: (r["media_id"], r["number"]) for r in self.db.all(
            "SELECT lk.site_episode, we.media_id, we.number FROM link_keys lk JOIN work_episodes we ON we.id = lk.episode_id "
            "JOIN site_langs sl ON sl.id = lk.site_lang_id WHERE sl.site_season_id = ?", (season,))}
        self.assertEqual(mapping, {1: (17641, 1), 2: (20767, 1), 3: (20767, 2)})

    def test_season_without_episodes_is_recognized_ahead(self):
        """Saison listée mais encore vide sur le site : montrée et reconnue d'avance ; les épisodes
        qui arrivent ensuite sont rangés tout de suite."""
        page_id, ids = self.anime_sama_dal()
        empty = sites.store_season(self.db, page_id, SeasonRef(label="Saison 6", path="/dal/saison6", lang="vostfr",
                                                               number=6, announced=12), NOW)
        rc.recognize_page(self.db, self.client, page_id, NOW)
        entry = next(e for e in rc.page_view(self.db, page_id)["seasons"] if e["season"]["id"] == empty)
        self.assertEqual((entry["season"]["available"], entry["season"]["episode_count"]), (0, 12))
        rc.approve(self.db, self.client, empty, 15583, None)                       # choisi d'avance
        sites.store_lang(self.db, empty, SeasonLangPage(
            lang="vostfr", path="/dal/saison6/vostfr", available_langs=["vostfr"], jeton=None,
            episodes=[[EpisodeLinkRef(link_key="/dal/saison6#1", host="vidmoly.to")]]), NOW)
        row = self.db.one("SELECT we.media_id, we.number FROM link_keys lk JOIN work_episodes we ON we.id = lk.episode_id "
                          "WHERE lk.key = '/dal/saison6#1'")
        self.assertEqual((row["media_id"], row["number"]), (15583, 1))

    def test_anchor_not_found_waits(self):
        page_id, ids = self.page(ANIME_SAMA, "zzz-inconnu", "Zzz", [("Saison 1", "/zzz/saison1", "tv", 1, 1, 12),
                                                                    ("Saison 2", "/zzz/saison2", "tv", 2, 1, 12)])
        self.assertEqual(rc.recognize_page(self.db, self.client, page_id, NOW), 0)
        self.assertEqual(rc.pages_to_check(self.db, now=NOW), [])                  # pas repris en boucle
        later = NOW + rc.RETRY_AFTER + 1
        self.assertEqual([p["id"] for p in rc.pages_to_check(self.db, now=later)], [page_id])


if __name__ == "__main__":
    unittest.main()
