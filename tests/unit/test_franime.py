"""Phase 11 : source FrAnime (D23 / D51). Données de l'API recopiées en petit (pas de requête réelle)."""
import json
import tempfile
import time
import unittest
from pathlib import Path

from apps.server.core.db import open_server_db

try:
    import bs4  # noqa: F401
    import requests  # noqa: F401
    from apps.server.core import catalog
    from apps.server.core import egress as eg
    from apps.server.core import links
    from apps.server.scheduler.catalog_crawler import CatalogCrawler, CatalogCrawlerManager
    from apps.server.scheduler.link_crawler import LinkCrawler
    from apps.server.scrapers import franime as fr
    from apps.server.scrapers.base import BlockedError
    READY = True
except ImportError:
    READY = False


def episode(vo=None, vf=None):
    lang = {}
    if vo is not None:
        lang["vo"] = {"lecteurs": vo}
    if vf is not None:
        lang["vf"] = {"lecteurs": vf}
    return {"title": "Épisode", "lang": lang}


ANIMES = [
    {"id": 13209, "title": "Black Clover", "titleO": "Black Clover", "titles": {"en_jp": "Black Clover"},
     "saisons": [
         {"title": "Saison 1", "episodes": [episode(["filemoon", "sibnet", "vidmoly"], ["sibnet"]),
                                            episode(["sibnet"], None)]},
         {"title": "Film 1", "episodes": [episode(["sibnet"])]},
         {"title": "Saison 2", "episodes": [episode(["sibnet", "INDISPONIBLE"])]},
     ]},
    {"id": 99, "title": "Devil's Crest", "titleO": "Devil's Crest", "titles": {}, "format": "OVA",
     "saisons": [{"title": "Saison 1", "episodes": [episode(["sibnet"])]}]},    # fiche OVA à part (D53)
]
PLANNING = {"success": True, "data": [
    {"id_anime": 13209, "title_anime": "Black Clover", "saison": "2", "jour": "samedi", "heures": 16, "minutes": 25,
     "lang": "vf", "affiche": "https://media.kitsu.app/anime/poster_images/13209/small.jpg", "prochain_ep": 7, "url_access_anime_page": "https://franime.fr/anime/black-clover?s=2&ep=&lang=vf&anime_id=13209"},
    {"id_anime": 44629, "title_anime": "Ao ashi", "saison": "2", "jour": "dimanche", "heures": 10, "minutes": 18,
     "lang": "vo", "url_access_anime_page": "https://franime.fr/anime/ao-ashi?s=2&lang=vf&anime_id=44629"},
]}


class FakeFetcher:
    def __init__(self, flaresolverr=False):
        self.calls, self.flaresolverr = [], flaresolverr

    def get(self, url, referer=None):
        self.calls.append(url)
        body = json.dumps(ANIMES if url.endswith("/api/animes") else PLANNING)
        if self.flaresolverr:   # Flaresolverr : JSON affiché par Chrome, échappé dans un <pre>
            body = "<html><body><pre>" + body.replace("&", "&amp;").replace("'", "&#39;") + "</pre></body></html>"
        return body


class FakeResponse:
    def __init__(self, status=200, text=""):
        self.status_code, self.text, self.headers = status, text, {}


class FakeSession:
    def __init__(self, responses):
        self.responses, self.headers, self.proxies, self.calls = list(responses), {}, {}, []

    def get(self, url, timeout=None, **kw):
        self.calls.append(url)
        return self.responses.pop(0)


class FakeSolver:
    base_url = "http://flaresolverr:8191"

    def __init__(self, status=200, body=""):
        self.status, self.body, self.calls, self.sessions = status, body, [], []

    def create_session(self, name):
        self.sessions.append(name)

    def get(self, url, session=None, session_ttl_minutes=None):
        self.calls.append(url)
        self.used_session = session
        return eg.FlaresolverrResponse(status=self.status, url=url, body=self.body, cookies=[], user_agent="")


@unittest.skipUnless(READY, "dépendances absentes (lancer dans Docker)")
class ParseTest(unittest.TestCase):
    def setUp(self):
        fr.clear_cache()

    def test_slug_like_the_site(self):
        self.assertEqual(fr.slugify("Devil's Crest"), "devils-crest")
        self.assertEqual(fr.slugify("Ranma1/2 (2024)"), "ranma12-2024")
        self.assertEqual(fr.slugify("Shinja Zero no Megami-sama"), "shinja-zero-no-megamisama")

    def test_series_keeps_tv_seasons_and_all_players(self):
        details = fr.parse_series(ANIMES[0])
        self.assertEqual(details.key, "13209")
        self.assertEqual([(s.kind, s.number, s.index, s.lang) for s in details.seasons],
                         [("tv", 1, 0, "vostfr"), ("tv", 2, 2, "vostfr"), ("film", 1, 1, "vostfr")])
        film = fr.parse_season_lang(ANIMES[0], details.seasons[2], "vostfr")
        self.assertEqual(film.path, "/anime/black-clover?s=1&lang=vo&anime_id=13209&k=film")   # ≠ « Saison 1 »
        self.assertEqual(details.seasons[2].label, "Film 1")
        self.assertEqual(len({s.path for s in details.seasons}), 3)   # Film 1 et Saison 1 : deux saisons de site
        page = fr.parse_season_lang(ANIMES[0], details.seasons[0], "vostfr")
        self.assertEqual(page.available_langs, ["vostfr", "vf"])
        self.assertEqual(page.path, "/anime/black-clover?s=1&lang=vo&anime_id=13209")
        # Plan v3 : filemoon gardé (mp4mdl ne le lit pas, il ne sera pas envoyé) ; l'index du lecteur
        # reste celui de l'API.
        self.assertEqual([(r.link_key, r.host) for r in page.episodes[0]],
                         [("/api/anime/13209/0/0/vo/0", "filemoon"), ("/api/anime/13209/0/0/vo/1", "video.sibnet.ru"),
                          ("/api/anime/13209/0/0/vo/2", page.episodes[0][2].host)])
        vf = fr.parse_season_lang(ANIMES[0], details.seasons[0], "vf")
        self.assertEqual(vf.episode_count, 1)                  # l'épisode 2 n'existe pas en VF
        self.assertEqual(details.info["seasons"][0], {"title": "Saison 1", "episodes": 2})   # pour l'admin
        self.assertIn("Black Clover", details.info["titles"])
        [ova] = fr.parse_series(ANIMES[1]).seasons
        self.assertEqual((ova.kind, ova.number, ova.label), ("ova", 1, "OAV 1"))

    def test_planning_paths_match_catalog(self):
        items = fr.parse_planning(PLANNING, {a["id"]: a for a in ANIMES})
        black = items[0]
        self.assertEqual((black.weekday, black.key, black.lang), (5, "13209", "vf"))
        self.assertEqual(black.season_path, "/anime/black-clover?s=2&lang=vf&anime_id=13209")
        self.assertEqual(time.localtime(black.release_ts)[3:5], (16, 25))
        self.assertEqual(items[1].season_path, "/anime/ao-ashi?s=2&lang=vo&anime_id=44629")   # inconnu : slug du site
        self.assertEqual((black.image_url, black.season_label, black.episode),
                         ("https://media.kitsu.app/anime/poster_images/13209/small.jpg", "S2", 7))

    def test_flaresolverr_body(self):
        source = fr.FranimeSource("https://franime.fr", FakeFetcher(flaresolverr=True))
        self.assertEqual(source.series(source.item("99")).title, "Devil's Crest")

    def test_empty_vf_is_not_a_language(self):
        """FrAnime annonce `"vf": {"lecteurs": []}` sur des séries sans VF : pas de VF."""
        anime = {"id": 4696, "title": "Durarara!!", "titleO": "Durarara!!", "titles": {},
                 "saisons": [{"title": "Saison 1", "episodes": [episode(["sibnet"], []), episode(["vidmoly"], [])]}]}
        [season] = fr.parse_series(anime).seasons
        self.assertEqual(season.lang, "vostfr")
        vo = fr.parse_season_lang(anime, season, "vostfr")
        self.assertEqual(vo.available_langs, ["vostfr"])
        self.assertEqual(len(vo.episodes), 2)
        self.assertEqual(fr.parse_season_lang(anime, season, "vf").episode_count, 0)   # VF vide : ignorée
        self.assertEqual(season.announced, 2)
        # Saison annoncée sans aucun lecteur : gardée vide (rangée d'avance), avec ses épisodes annoncés.
        empty = {**anime, "saisons": [{"title": "Saison 1", "episodes": [episode([], []), episode([], [])]}]}
        [season] = fr.parse_series(empty).seasons
        self.assertEqual((season.lang, season.announced), ("vostfr", 2))
        self.assertEqual(fr.parse_season_lang(empty, season, "vostfr").episode_count, 0)

    def test_without_lang(self):
        self.assertEqual(catalog.without_lang("/anime/x?s=1&lang=vo&anime_id=3"),
                         catalog.without_lang("/anime/x?s=1&lang=vf&anime_id=3"))
        self.assertNotEqual(catalog.without_lang("/anime/x?s=1&lang=vo&anime_id=3"),
                            catalog.without_lang("/anime/x?s=12&lang=vo&anime_id=3"))
        self.assertEqual(catalog.without_lang("/catalogue/x/saison1/vostfr"), "/catalogue/x/saison1")


@unittest.skipUnless(READY, "dépendances absentes (lancer dans Docker)")
class CrawlTest(unittest.TestCase):
    def setUp(self):
        fr.clear_cache()
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = open_server_db(Path(self.tmp.name) / "server.db")
        CatalogCrawlerManager(self.db).ensure_rows()
        self.source_id = self.db.one("SELECT id FROM sources WHERE name = 'franime'")["id"]
        self.crawler_id = self.db.one("SELECT id FROM crawlers WHERE kind = 'catalog' AND source_id = ?",
                                      (self.source_id,))["id"]
        self.links_delay = self.db.one("SELECT delay_ms FROM crawlers WHERE kind = 'links' AND source_id = ?",
                                       (self.source_id,))["delay_ms"]
        self.db.execute("UPDATE crawlers SET delay_ms = 0")
        eg.record_ok(self.db, eg.add_egress(self.db, "vpn", "http://flaresolverr:8191"), "1.1.1.1")
        self.now = [time.time()]
        self.fetcher = FakeFetcher()
        self.crawler = CatalogCrawler(self.db, self.crawler_id, sleep=lambda s: None,
                                      fetcher_factory=lambda row: self.fetcher, now=lambda: self.now[0])

    def tearDown(self):
        self.tmp.cleanup()

    def test_links_crawler_is_slow_by_default(self):
        self.assertEqual(self.links_delay, 12000)

    def test_full_lap(self):
        self.assertEqual(self.crawler.step(), "planning")
        # Black Clover (au planning du samedi) et Ao ashi (inconnu) passent en priorité.
        results = [self.crawler.step() for _ in range(6)]
        self.assertIn("next_page", results)
        self.assertEqual(results[-1], "lap_wait")              # tour fini : pause de 30 min
        # Le gros JSON n'est téléchargé qu'une fois pour tout le tour.
        self.assertEqual(sum(c.endswith("/api/animes") for c in self.fetcher.calls), 1)

        pages = self.db.all("SELECT * FROM site_pages WHERE source_id = ? ORDER BY id", (self.source_id,))
        self.assertEqual([r["key"] for r in pages], ["13209", "99"])              # 99 : fiche OVA, gardée (D53)
        self.assertEqual(pages[0]["title"], "Black Clover")
        self.assertIn("Black Clover", json.loads(pages[0]["info"])["titles"])     # infos du site pour l'admin
        langs = self.db.all("SELECT sl.path, sl.lang, ss.number, ss.kind, ss.label FROM site_langs sl "
                            "JOIN site_seasons ss ON ss.id = sl.site_season_id WHERE sl.path LIKE '/anime/black-clover%' "
                            "ORDER BY sl.path")
        self.assertEqual([(p["kind"], p["number"], p["lang"]) for p in langs],
                         [("tv", 1, "vf"), ("tv", 1, "vostfr"), ("film", 1, "vostfr"), ("tv", 2, "vostfr")])
        self.assertEqual(len({(p["kind"], p["number"]) for p in langs}), 3)   # VF et VOSTFR : même saison 1
        self.assertEqual({p["label"] for p in langs}, {"Saison 1", "Saison 2", "Film 1"})
        self.assertEqual(self.db.one("SELECT ss.label FROM site_seasons ss JOIN site_pages sp ON sp.id = ss.site_page_id "
                                     "WHERE sp.key = '99'")["label"], "OAV 1")
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM resolve_queue")["n"], 7)   # lecteurs lisibles à résoudre
        # Le planning est relié à la page du site.
        self.assertEqual(self.db.one("SELECT site_page_id FROM planning WHERE source_key = '13209'")["site_page_id"],
                         pages[0]["id"])
        self.now[0] += 31 * 60
        self.assertNotEqual(self.crawler.step(), "lap_wait")

    def test_blocked(self):
        def blocked(url, referer=None):
            raise BlockedError("403")
        self.fetcher.get = blocked
        self.assertEqual(self.crawler.step(), "blocked")


@unittest.skipUnless(READY, "dépendances absentes (lancer dans Docker)")
class ResolverTest(unittest.TestCase):
    WATCH = "https://franime.fr/watch2/?a=abc&b=def"
    PAGE = '<html><body><iframe class="x" src="https://video.sibnet.ru/shell.php?videoid=5239410"></iframe></body></html>'

    def resolver(self, responses, solver):
        return links.FranimeResolver("https://franime.fr", session=FakeSession(responses), solver=solver)

    def link(self):
        return {"link_key": "/api/anime/13209/0/0/vo/1"}

    def test_two_steps(self):
        solver = FakeSolver(body=self.PAGE)
        resolver = self.resolver([FakeResponse(text=self.WATCH)], solver)
        self.assertEqual(resolver.resolve(self.link()), "https://video.sibnet.ru/shell.php?videoid=5239410")
        self.assertEqual(resolver.session.calls, ["https://api.franime.fr/api/anime/13209/0/0/vo/1"])
        self.assertEqual(solver.calls, [self.WATCH])
        self.assertEqual(solver.used_session, "pad-franime")          # session gardée : défi passé une fois

    def test_ban_answer(self):
        resolver = self.resolver([FakeResponse(text="https://video.sibnet.ru/shell.php?videoid=1")], FakeSolver())
        with self.assertRaises(links.Blocked):
            resolver.resolve(self.link())

    def test_errors(self):
        with self.assertRaises(links.Blocked):
            self.resolver([FakeResponse(status=403)], FakeSolver()).resolve(self.link())
        with self.assertRaises(links.LinkError):
            self.resolver([FakeResponse(text="https://franime.fr")], FakeSolver()).resolve(self.link())
        with self.assertRaises(links.LinkError):
            self.resolver([FakeResponse(text=self.WATCH)], FakeSolver(body="<html></html>")).resolve(self.link())
        with self.assertRaises(links.Blocked):
            self.resolver([FakeResponse(text=self.WATCH)], FakeSolver(status=403)).resolve(self.link())
        with self.assertRaises(links.NetworkError):
            self.resolver([FakeResponse(text=self.WATCH)], None).resolve(self.link())

    def test_link_crawler_gives_it_an_egress(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        db = open_server_db(Path(tmp.name) / "server.db")
        CatalogCrawlerManager(db).ensure_rows()
        eg.record_ok(db, eg.add_egress(db, "vpn", "http://flaresolverr-2:8191"), "1.1.1.1")
        crawler_id = db.one("SELECT c.id FROM crawlers c JOIN sources s ON s.id = c.source_id "
                            "WHERE c.kind = 'links' AND s.name = 'franime'")["id"]
        crawler = LinkCrawler(db, crawler_id)
        resolver = crawler.resolver_factory(crawler._row())
        self.assertIsInstance(resolver, links.FranimeResolver)
        self.assertEqual(resolver.solver.base_url, "http://flaresolverr-2:8191")
        self.assertEqual(resolver.api_url, "https://api.franime.fr")

        # Sortie choisie dans l'admin : c'est elle (on l'attend si elle est hors ligne).
        other = eg.add_egress(db, "vpn2", "http://flaresolverr-3:8191")
        eg.record_ok(db, other, "2.2.2.2")
        db.execute("UPDATE crawlers SET egress_id = ? WHERE id = ?", (other, crawler_id))
        self.assertEqual(crawler.resolver_factory(crawler._row()).solver.base_url, "http://flaresolverr-3:8191")
        eg.record_failure(db, other)
        self.assertEqual(crawler.step(), "egress_unavailable")

    def test_blocked_watch2_counts_a_failure(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        db = open_server_db(Path(tmp.name) / "server.db")
        CatalogCrawlerManager(db).ensure_rows()
        egress = eg.add_egress(db, "vpn", "http://flaresolverr:8191")
        eg.record_ok(db, egress, "1.1.1.1")
        fr.clear_cache()
        crawler_db = CatalogCrawler(db, db.one("SELECT c.id FROM crawlers c JOIN sources s ON s.id = c.source_id "
                                               "WHERE c.kind = 'catalog' AND s.name = 'franime'")["id"],
                                    sleep=lambda s: None, fetcher_factory=lambda row: FakeFetcher())
        crawler_db._crawl_item(crawler_db._source(crawler_db._row()), crawler_db._row(), fr.FranimeSource(
            "https://franime.fr", FakeFetcher()).item("13209"))
        crawler_id = db.one("SELECT c.id FROM crawlers c JOIN sources s ON s.id = c.source_id "
                            "WHERE c.kind = 'links' AND s.name = 'franime'")["id"]
        crawler = LinkCrawler(db, crawler_id, sleep=lambda s: None,
                              resolver_factory=lambda row: self.resolver([FakeResponse(text=self.WATCH)],
                                                                         FakeSolver(status=403)))
        self.assertEqual(crawler.step(), "egress_blocked")
        row = db.one("SELECT status, fail_count FROM egresses WHERE id = ?", (egress,))
        self.assertEqual((row["status"], row["fail_count"]), ("ok", 1))   # jamais de pause : on réessaie


if __name__ == "__main__":
    unittest.main()
