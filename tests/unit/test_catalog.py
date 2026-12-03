"""Phase 4 : parseurs Anime-Sama, enregistrement du catalogue, crawler, pages du site."""
import tempfile
import time
import unittest
from pathlib import Path

from apps.server.core import egress as eg
from apps.server.core.db import open_server_db
from apps.shared.env import load_env

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "anime_sama"

try:
    import bs4  # noqa: F401
    from apps.server.core import browse as browse_cache, catalog
    from apps.server.scheduler.catalog_crawler import CatalogCrawler, CatalogCrawlerManager
    from apps.server.scrapers import anime_sama as asm
    from apps.server.scrapers.base import BlockedError, CatalogItem, NotFoundError
    READY = True
except ImportError:
    READY = False


from tests.unit.v3_seed import recognize_all, resolve_all  # noqa: E402


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


ROUTES = {
    "/catalogue/?type[]=Anime&page=1": "catalogue.html",
    "/catalogue/alpha-show/": "anime.html",
    "/catalogue/alpha-show/saison1/vostfr/": "season.html",
    "/catalogue/alpha-show/saison1/vf/": "season_empty.html",
    "/catalogue/alpha-show/saison2/vostfr/": "season.html",
    "/catalogue/alpha-show/saison2/vf/": "season_empty.html",
    "/catalogue/alpha-show/saison2-2/vostfr/": "season.html",
    "/catalogue/alpha-show/saison2-2/vf/": "season_empty.html",
    # saison1 existe, mais /catalogue/alpha-show/saison9/... n'existe pas (404)
    "/catalogue/gamma-tv/": "anime_unrendered.html",
    "/catalogue/gamma-tv/saison1/vf/": "season.html",
    "/catalogue/gamma-tv/saison1/vostfr/": "season_empty.html",
    "/planning/": "planning.html",
}


class FakeFetcher:

    def __init__(self, routes=None, blocked=False):
        self.routes = dict(ROUTES if routes is None else routes)
        self.blocked = blocked
        self.calls = []

    def get(self, url, referer=None):
        path = url.split("anime-sama.to", 1)[-1]
        self.calls.append(path)
        if self.blocked:
            raise BlockedError("403")
        if path not in self.routes:
            raise NotFoundError(path)
        value = self.routes[path]
        return value if value.lstrip().startswith("<") else fixture(value)  # HTML brut ou nom de fichier


@unittest.skipUnless(READY, "beautifulsoup4 absent (lancer dans Docker)")
class ParserTest(unittest.TestCase):

    def test_catalog(self):
        page = asm.parse_catalog_page(fixture("catalogue.html"), 1)
        self.assertEqual([i.key for i in page.items], ["alpha-show", "gamma-tv"])  # les scans sont ignorés
        self.assertEqual(page.last_page, 12)
        self.assertEqual(page.items[1].title, "Gamma TV")  # nom provisoire seulement (D32)

    def test_series(self):
        item = CatalogItem("alpha-show", "Alpha Show", "/catalogue/alpha-show/")
        details = asm.parse_series_page(fixture("anime.html"), item)
        self.assertEqual(details.title, "Alpha Show")
        self.assertFalse(hasattr(details, "genres"))  # les infos viennent d'AniList (D32)
        self.assertEqual([(s.kind, s.number, s.part, s.lang) for s in details.seasons],
                         [("tv", 1, 1, "vostfr"), ("tv", 2, 1, "vostfr"), ("tv", 2, 2, "vostfr"), ("tv", 9, 1, "vostfr"),
                          ("film", 1, 1, "vostfr")])        # le film est gardé dans sa catégorie (D53)
        self.assertEqual(details.seasons[2].path, "/catalogue/alpha-show/saison2-2")

    def test_series_without_rendering(self):
        item = CatalogItem("gamma-tv", "Gamma TV", "/catalogue/gamma-tv/")
        details = asm.parse_series_page(fixture("anime_unrendered.html"), item)
        self.assertEqual([(s.number, s.lang) for s in details.seasons], [(1, "vf")])

    def test_season(self):
        page = asm.parse_season_page(fixture("season.html"), "/catalogue/x/saison1/vostfr", "vostfr")
        self.assertEqual(page.available_langs, ["vostfr", "vf"])
        self.assertEqual(page.jeton, "jeton-de-test")
        # Plan v3 : tous les lecteurs sont gardés (301-303 = lecteur que mp4mdl ne lit pas).
        self.assertEqual([[r.link_key for r in ep] for ep in page.episodes],
                         [["101", "201", "301"], ["102", "302"], ["103", "203", "303"]])
        from apps.shared.hosts import is_supported_host
        self.assertEqual([[r.link_key for r in ep if is_supported_host(r.host)] for ep in page.episodes],
                         [["101", "201"], ["102"], ["103", "203"]])
        empty = asm.parse_season_page(fixture("season_empty.html"), "/x", "vostfr")
        self.assertEqual(empty.episode_count, 0)

    def test_planning(self):
        items = asm.parse_planning(fixture("planning.html"))
        self.assertEqual([(i.weekday, i.key, i.lang) for i in items],
                         [(0, "alpha-show", "vostfr"), (3, "delta-new", "vf"), (7, "gamma-tv", "vostfr")])

    def test_planning_release_time(self):
        items = asm.parse_planning(fixture("planning.html"))
        self.assertEqual(items[0].release_ts, 1795438200)
        self.assertIsNone(items[1].release_ts)
        # Image du site (vignette) + saison / épisode annoncés.
        self.assertEqual(items[0].image_url, "https://cdn.jsdelivr.net/gh/Anime-Sama/IMG@img/contenu/thumb/alpha-show.webp")
        self.assertEqual((items[0].season_label, items[0].episode), ("S2", 9))
        self.assertEqual((items[1].image_url, items[1].season_label), (None, "S1"))       # page brute : chemin

    def test_season_target(self):
        self.assertEqual(asm.parse_season_target("saison3-2/vostfr", "x"), ("/catalogue/x/saison3-2", "vostfr", 3, 2, "tv"))
        self.assertEqual(asm.parse_season_target("film/vostfr", "x"), ("/catalogue/x/film", "vostfr", 1, 1, "film"))
        self.assertEqual(asm.parse_season_target("oav/vf", "x"), ("/catalogue/x/oav", "vf", 1, 1, "ova"))
        self.assertIsNone(asm.parse_season_target("saison/vf", "x"))
        self.assertIsNone(asm.parse_season_target("scan/vf", "x"))
        # Autres versions (Bleach) : « Kai » et « Sans fillers » (saison1hs).
        self.assertEqual(asm.parse_variant_target("kai/vostfr", "bleach"), ("/catalogue/bleach/kai", "vostfr", 1, 1, "kai"))
        self.assertEqual(asm.parse_variant_target("/catalogue/bleach/saison1hs/vostfr", "bleach"),
                         ("/catalogue/bleach/saison1hs", "vostfr", 1, 1, "hs"))
        self.assertIsNone(asm.parse_variant_target("scan/vf", "bleach"))
        html = ('<a class="oe-panneau" href="/catalogue/bleach/saison1/vostfr"><span class="oe-panneau-nom">Avec fillers</span></a>'
                '<a class="oe-panneau" href="/catalogue/bleach/saison1hs/vostfr"><span class="oe-panneau-nom">Sans fillers</span></a>'
                '<a class="oe-panneau" href="/catalogue/bleach/kai/vostfr"><span class="oe-panneau-nom">Kai</span></a>')
        seasons = asm.parse_series_page(html, asm.CatalogItem(key="bleach", title="Bleach", path="/catalogue/bleach/")).seasons
        self.assertEqual([(s.label, s.variant) for s in seasons],
                         [("Avec fillers", ""), ("Sans fillers", "Sans fillers"), ("Kai", "Version Kai")])
        # « saisonNhs » = hors-série : « sans fillers » seulement si le site le dit ; sinon son nom.
        html = ('<a class="oe-panneau" href="/catalogue/bc/saison1hs/vostfr"><span class="oe-panneau-nom">Saison 1 - Sans Fillers</span></a>'
                '<a class="oe-panneau" href="/catalogue/bc/saison2hs/vostfr"><span class="oe-panneau-nom">The Slime Diaries</span></a>')
        seasons = asm.parse_series_page(html, asm.CatalogItem(key="bc", title="BC", path="/catalogue/bc/")).seasons
        self.assertEqual([s.variant for s in seasons], ["Sans fillers", "The Slime Diaries"])


@unittest.skipUnless(READY, "beautifulsoup4 absent (lancer dans Docker)")
class CrawlerTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = open_server_db(Path(self.tmp.name) / "server.db")
        CatalogCrawlerManager(self.db).ensure_rows()
        self.crawler_id = self.db.one("SELECT c.id FROM crawlers c JOIN sources s ON s.id = c.source_id WHERE c.kind = 'catalog' AND s.name = 'anime-sama'")["id"]
        self.fetcher = FakeFetcher()
        self.sleeps = []
        # Heure fixe (mercredi 3 h) : à l'heure réelle, une sortie du planning de test peut tomber
        # dans la fenêtre de revérification et passer avant le catalogue.
        fixed = time.mktime((2026, 11, 25, 3, 0, 0, 0, 0, -1))
        self.crawler = CatalogCrawler(self.db, self.crawler_id, sleep=self.sleeps.append,
                                      fetcher_factory=lambda row: self.fetcher, now=lambda: fixed)
        self.db.execute("UPDATE crawlers SET delay_ms = 0")

    def tearDown(self):
        self.tmp.cleanup()

    def add_ok_egress(self):
        egress_id = eg.add_egress(self.db, "direct", "http://flaresolverr:8191")
        eg.record_ok(self.db, egress_id, "1.2.3.4")
        return egress_id

    def test_paused_without_egress(self):
        self.assertEqual(self.crawler.step(), "no_egress")
        self.assertEqual(self.fetcher.calls, [])

    def test_planning_then_catalogue(self):
        self.add_ok_egress()
        self.assertEqual(self.crawler.step(), "planning")
        # Les animes inconnus du planning passent en priorité.
        self.assertIn("delta-new", self.crawler._queue)
        self.crawler._queue.clear()
        self.assertEqual(self.crawler.step(), "item")
        self.assertEqual(self.crawler.step(), "item")
        cursor = catalog.crawler_cursor(self.db.one("SELECT cursor_json FROM crawlers WHERE id = ?", (self.crawler_id,)))
        self.assertEqual((cursor["page"], cursor["index"], cursor["last_page"]), (1, 2, 12))
        self.assertEqual(self.crawler.step(), "next_page")

        from apps.server.core import browse
        self.assertEqual(browse.search(self.db, "alpha")[1], 0)   # pas encore reconnu : invisible
        franchises = recognize_all(self.db)
        rows, total = browse.search(self.db, "alpha")
        self.assertEqual(total, 1)
        detail = browse.franchise_detail(self.db, franchises["alpha-show"])
        numbers = [(s["season"]["label"], s["episode_count"]) for s in detail["seasons"]]
        self.assertEqual(numbers, [("Saison 1", 3), ("Saison 2", 6)])  # saison 2 + partie 2 : épisodes 1-6
        queued = self.db.one("SELECT COUNT(*) AS n FROM resolve_queue q JOIN link_keys lk ON lk.id = q.link_key_id "
                             "JOIN site_langs sl ON sl.id = lk.site_lang_id JOIN site_seasons ss ON ss.id = sl.site_season_id "
                             "WHERE ss.number = 2")["n"]
        self.assertEqual(queued, 10)  # 5 liens lisibles par partie à résoudre (voe.sx gardé, pas résolu)
        jeton = self.db.one("SELECT jeton FROM site_langs LIMIT 1")["jeton"]
        self.assertEqual(jeton, "jeton-de-test")

    def test_recrawl_keeps_missing_links_and_scores(self):
        self.add_ok_egress()
        self.crawler._queue = ["alpha-show"]
        self.crawler.step()
        recognize_all(self.db)
        resolve_all(self.db)
        url_101 = "https://video.sibnet.ru/shell.php?videoid=101"
        self.db.execute("UPDATE player_urls SET score = 8 WHERE url = ?", (url_101,))
        # Le lien 102 disparaît de la page.
        self.fetcher.routes["/catalogue/alpha-show/saison1/vostfr/"] = fixture("season.html").replace('"lien:102"', '""')
        self.crawler._queue = ["alpha-show"]
        self.crawler.step()
        keys = {r["key"]: r for r in self.db.all(
            "SELECT lk.* FROM link_keys lk JOIN site_langs sl ON sl.id = lk.site_lang_id "
            "WHERE sl.path = '/catalogue/alpha-show/saison1/vostfr'")}
        self.assertEqual(keys["102"]["on_site"], 0)                      # disparu : gardé
        status = self.db.one("SELECT status FROM player_urls WHERE id = ?", (keys["102"]["url_id"],))["status"]
        self.assertEqual(status, "ok")                                    # son URL reste envoyée
        self.assertEqual(self.db.one("SELECT score FROM player_urls WHERE url = ?", (url_101,))["score"], 8)

    def test_blocked_egress_is_retried(self):
        egress_id = self.add_ok_egress()
        self.db.execute("UPDATE crawlers SET egress_id = ?", (egress_id,))
        self.fetcher.blocked = True
        self.assertEqual(self.crawler.step(), "blocked")
        row = self.db.one("SELECT status, fail_count FROM egresses")
        self.assertEqual((row["status"], row["fail_count"]), ("ok", 1))     # comptée, pas en pause
        self.assertEqual(self.crawler.step(), "blocked")                     # réessayée tout de suite

    def test_season_removed_from_site_is_kept(self):
        """Plan v3 : rien n'est supprimé ; une saison retirée du site garde sa reconnaissance."""
        self.add_ok_egress()
        self.crawler._queue = ["alpha-show"]
        self.crawler.step()
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM site_seasons")["n"], 3)
        recognize_all(self.db)
        # Anime-Sama masque la saison 2 (et sa partie 2) en commentaire.
        self.fetcher.routes["/catalogue/alpha-show/"] = fixture("anime.html").replace(
            '<a href="/catalogue/alpha-show/saison2/vostfr"', '<!-- <a href="/catalogue/alpha-show/saison2/vostfr"').replace(
            'Saison 2 Partie 2</span></a>', 'Saison 2 Partie 2</span></a> -->')
        self.crawler._queue = ["alpha-show"]
        self.crawler.step()
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM site_seasons WHERE match_state = 'auto'")["n"], 3)

    def test_planning_keeps_unknown_animes_and_links_them_later(self):
        from apps.server.core import browse
        self.add_ok_egress()
        self.assertEqual(self.crawler.step(), "planning")
        self.assertEqual(browse.planning_week(self.db)[0], [])           # rien de reconnu : rien d'affiché
        keys = [r["source_key"] for r in self.db.all("SELECT source_key FROM planning ORDER BY weekday")]
        self.assertIn("alpha-show", keys)                                  # mais tout est gardé en base
        self.assertIn("gamma-tv", keys)
        self.crawler._queue = ["alpha-show"]
        self.crawler.step()
        self.assertEqual(browse.planning_week(self.db)[0], [])           # crawlé mais pas reconnu
        franchises = recognize_all(self.db)
        from apps.server.scrapers.base import PlanningItem
        catalog.store_planning(                                            # planning relu : lié à la page
            self.db, 1, [PlanningItem(0, "alpha-show", "Alpha Show", "/catalogue/alpha-show/saison2/vostfr", "vostfr")])
        week = browse.planning_week(self.db)
        self.assertEqual(week[0][0]["franchise_id"], franchises["alpha-show"])   # lien vers la fiche

    def test_film_only_anime_is_kept(self):
        """Plan v3 : une fiche qui n'a qu'un film est gardée (les films sont au catalogue)."""
        self.add_ok_egress()
        self.fetcher.routes["/catalogue/film-only/"] = (
            '<a href="/catalogue/film-only/film/vostfr" class="oe-panneau"><span class="oe-panneau-nom">Film</span></a>')
        self.fetcher.routes["/catalogue/film-only/film/vostfr/"] = fixture("season.html")
        self.crawler._queue = ["film-only"]
        self.crawler.step()
        row = self.db.one("SELECT ss.kind FROM site_seasons ss JOIN site_pages sp ON sp.id = ss.site_page_id "
                          "WHERE sp.key = 'film-only'")
        self.assertEqual(row["kind"], "film")

    def test_gone_anime(self):
        """Une fiche retirée du site garde ses lignes et sa reconnaissance (elle peut revenir)."""
        self.add_ok_egress()
        self.crawler._queue = ["alpha-show"]
        self.crawler.step()
        franchises = recognize_all(self.db)
        del self.fetcher.routes["/catalogue/alpha-show/"]
        self.crawler._queue = ["alpha-show"]
        self.crawler.step()
        self.assertEqual(self.db.one("SELECT franchise_id FROM site_pages WHERE key = 'alpha-show'")["franchise_id"],
                         franchises["alpha-show"])


try:
    import nacl  # noqa: F401
    from apps.server.app import create_app
    from tests.unit.test_auth import HEADERS, HOST, make_identity
    WEB_READY = READY
except ImportError:
    WEB_READY = False


@unittest.skipUnless(WEB_READY, "dépendances absentes (lancer dans Docker)")
class CataloguePagesTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        env = load_env({"MODE": "server", "DATA_DIR": self.tmp.name, "ADMIN_SETUP_CODE": "TEST-CODE-0000"})
        self.app = create_app(env, start_local_client=False)
        self.http = self.app.test_client()
        _, body = make_identity("admin1")
        body["setup_code"] = "TEST-CODE-0000"
        self.http.post("/api/v1/auth/setup", json=body, headers=HEADERS, base_url=f"http://{HOST}")
        self.http.post("/welcome", headers=HEADERS, base_url=f"http://{HOST}")
        db = self.app.config["DB"]
        crawler_id = db.one("SELECT c.id FROM crawlers c JOIN sources s ON s.id = c.source_id WHERE c.kind = 'catalog' AND s.name = 'anime-sama'")["id"]
        egress_id = eg.add_egress(db, "direct", "http://flaresolverr:8191")
        eg.record_ok(db, egress_id, None)
        db.execute("UPDATE crawlers SET delay_ms = 0")
        crawler = CatalogCrawler(db, crawler_id, sleep=lambda s: None, fetcher_factory=lambda row: FakeFetcher())
        crawler._queue = ["alpha-show", "gamma-tv"]
        crawler.step()
        crawler.step()
        self.franchises = recognize_all(db)                  # comme la reconnaissance AniList
        self.alpha = self.franchises["alpha-show"]

    def tearDown(self):
        self.tmp.cleanup()

    def work(self, number):
        """Œuvre de la saison `number` d'Alpha Show."""
        return self.app.config["DB"].one("SELECT ss.media_id FROM site_seasons ss JOIN site_pages sp "
                                         "ON sp.id = ss.site_page_id WHERE sp.key = 'alpha-show' AND ss.number = ? "
                                         "AND ss.part = 1", (number,))["media_id"]

    def test_catalogue_and_search(self):
        html = self.http.get("/catalogue").get_data(as_text=True)
        self.assertIn("Alpha Show", html)
        self.assertIn("Gamma Tv", html)  # nom provisoire tiré du slug
        self.assertIn('name="view" value="planning"', html)                 # catalogue et planning : même page
        self.assertIn('img/icons.svg', html)
        fragment = self.http.get("/catalogue?q=gam", headers={"HX-Request": "true", "HX-Target": "browse-results"})
        text = fragment.get_data(as_text=True)
        self.assertTrue(text.lstrip().startswith('<div id="browse-results"'))
        self.assertIn("Gamma Tv", text)
        self.assertNotIn("Alpha Show", text)

    def test_tags(self):
        db = self.app.config["DB"]
        # La base est modifiée à la main (sans updated_at) : on oublie l'index du catalogue à chaque fois.
        get = lambda q: (browse_cache.forget_index(), self.http.get(
            f"/catalogue?{q}", headers={"HX-Request": "true", "HX-Target": "browse-results"}).get_data(as_text=True))[1]
        self.assertIn("Alpha Show", get("type=tv&lang=vostfr"))
        self.assertNotIn("Alpha Show", get("type=film"))                     # pas de film
        db.execute("UPDATE works SET kind = 'film' WHERE media_id = ?", (self.work(2),))
        self.assertIn("Alpha Show", get("type=film"))
        self.assertNotIn("Gamma Tv", get("type=film"))
        # Genres AniList (ET entre eux) et 18+ (affiche floutée).
        media = self.work(1)
        db.execute("""UPDATE anilist_media SET genres = '["Action", "Comedy"]', is_adult = 1 WHERE id = ?""", (media,))
        text = get("genre=Action&genre=Comedy")
        self.assertIn("Alpha Show", text)
        self.assertIn("poster adult", text)
        self.assertNotIn("Alpha Show", get("genre=Action&genre=Drama"))
        # Ecchi : contenu limite, flouté aussi.
        db.execute("""UPDATE anilist_media SET genres = '["Ecchi"]', is_adult = 0 WHERE id = ?""", (media,))
        self.assertIn("poster adult", get("q=alpha"))
        db.execute("""UPDATE anilist_media SET genres = '["Action", "Comedy"]', is_adult = 1 WHERE id = ?""", (media,))
        self.assertIn("Alpha Show", get("type=bogus&sort=zzz&status=x&decade=1800"))   # valeurs inconnues ignorées
        self.assertNotIn("Alpha Show", get("lang=va"))                       # langue absente
        # Statut AniList, années (œuvre de l'affiche), source.
        db.execute("UPDATE anilist_media SET status = 'RELEASING' WHERE id = ?", (media,))
        self.assertIn("Alpha Show", get("status=releasing"))
        self.assertNotIn("Alpha Show", get("status=finished&status=upcoming"))
        cover = db.one("SELECT cover_media_id FROM franchises WHERE id = ?", (self.alpha,))["cover_media_id"]
        db.execute("UPDATE anilist_media SET year = 2015 WHERE id = ?", (cover,))
        self.assertIn("Alpha Show", get("decade=2010&decade=1990"))
        self.assertNotIn("Alpha Show", get("decade=2020"))
        self.assertIn("Alpha Show", get("source=anime-sama"))
        self.assertNotIn("Alpha Show", get("source=franime"))
        # Colonne des tags : langues présentes dans le catalogue, pas d'OAV.
        from apps.server.core import browse
        browse._tags_cache["value"] = None
        html = self.http.get("/catalogue").get_data(as_text=True)
        self.assertIn('name="lang" value="vostfr"', html)
        self.assertNotIn('value="ova"', html)
        # VF1 / VF2 : un autre doublage, rangé sous le tag VF (pas de tag à part).
        db.execute("UPDATE site_langs SET lang = 'vf2' WHERE lang = 'vostfr' AND site_season_id IN "
                   "(SELECT ss.id FROM site_seasons ss JOIN site_pages sp ON sp.id = ss.site_page_id "
                   "WHERE sp.franchise_id = ?)", (self.alpha,))
        self.assertIn("Alpha Show", get("lang=vf"))
        browse._tags_cache["value"] = None
        html = self.http.get("/catalogue").get_data(as_text=True)
        self.assertNotIn('value="vf1"', html)
        self.assertNotIn('value="vf2"', html)
        self.assertIn('title="Version française', html)
        self.assertIn('name="decade"', html)

    def test_unrecognized_is_hidden(self):
        """Plan v3 : une franchise sans saison de site reconnue n'est pas affichée (elle attend dans
        Admin -> Reconnaissance) ; une œuvre pas reconnue n'apparaît pas sur la fiche."""
        db = self.app.config["DB"]
        gamma = self.franchises["gamma-tv"]
        db.execute("UPDATE site_seasons SET match_state = 'pending', media_id = NULL WHERE site_page_id IN "
                   "(SELECT id FROM site_pages WHERE franchise_id = ?)", (gamma,))
        self.assertNotIn("Gamma", self.http.get("/catalogue").get_data(as_text=True))
        self.assertEqual(self.http.get(f"/anime/{gamma}").status_code, 404)
        db.execute("UPDATE site_seasons SET match_state = 'ignored', media_id = NULL WHERE media_id = ?", (self.work(2),))
        html = self.http.get(f"/anime/{self.alpha}").get_data(as_text=True)
        self.assertNotIn("Saison 2", html)
        db.execute("UPDATE franchises SET hidden = 1 WHERE id = ?", (self.alpha,))
        self.assertNotIn("Alpha Show", self.http.get("/catalogue").get_data(as_text=True))

    def test_anime_page(self):
        html = self.http.get(f"/anime/{self.alpha}").get_data(as_text=True)
        self.assertIn("Saison 2", html)                      # dans le choix de saison
        self.assertIn("3 épisode(s)", html)                  # saison 1 par défaut
        self.assertIn("anime-sama.to/catalogue/alpha-show/", html)
        fragment = self.http.get(f"/anime/{self.alpha}/episodes?season={self.work(2)}&lang=vostfr").get_data(as_text=True)
        self.assertIn('id="episodes"', fragment)
        self.assertIn("6 épisode(s)", fragment)              # parties 1 et 2 du site : une seule œuvre
        self.assertIn("<strong>6.</strong>", fragment)
        self.assertEqual(self.http.get("/anime/9999").status_code, 404)
        self.assertIn("img/sources/anime-sama.png", html)              # logos des sites
        self.assertNotIn("data-adult-gate", html)                                # pas 18+ : pas de question
        db = self.app.config["DB"]
        db.execute("UPDATE anilist_media SET is_adult = 1 WHERE id = ?", (self.work(1),))
        adult = self.http.get(f"/anime/{self.alpha}").get_data(as_text=True)
        self.assertIn("data-adult-gate", adult)                                  # 18+ : « As-tu 18 ans ? »
        self.assertIn('class="adult-page"', adult)                               # fond flouté derrière
        db.execute("UPDATE anilist_media SET is_adult = 0 WHERE id = ?", (self.work(1),))
        self.app.config["DB"].execute("UPDATE anilist_media SET site_url = 'https://anilist.co/anime/1'")
        self.assertIn("img/sources/anilist.svg", self.http.get(f"/anime/{self.alpha}").get_data(as_text=True))

    def test_films_are_cards(self):
        db = self.app.config["DB"]
        db.execute("UPDATE works SET kind = 'film' WHERE media_id = ?", (self.work(2),))
        html = self.http.get(f"/anime/{self.alpha}").get_data(as_text=True)
        self.assertIn("film-card", html)                                # carte du film
        episodes = html[html.index('id="episodes"'):html.index('class="films"')]
        self.assertNotIn(f'value="{self.work(2)}"', episodes)           # pas dans le choix des saisons
        self.assertIn(f'data-film="{self.work(2)}"', html)
        self.assertIn(f'data-open-film="{self.work(2)}"', html)       # « Ajouter » ce film
        # Même titre anglais pour deux œuvres : titre romaji pour les distinguer.
        db.execute("UPDATE anilist_media SET title_english = 'Same', title_romaji = 'Romaji ' || id")
        html = self.http.get(f"/anime/{self.alpha}").get_data(as_text=True)
        self.assertIn(f"Romaji {self.work(2)}", html)
        # Une franchise qui n'a que des films : pas de rangée d'épisodes.
        db.execute("UPDATE works SET kind = 'film' WHERE franchise_id = ?", (self.alpha,))
        html = self.http.get(f"/anime/{self.alpha}").get_data(as_text=True)
        self.assertNotIn('id="episodes"', html)
        self.assertIn("film-card", html)

    def test_planning_page(self):
        db = self.app.config["DB"]
        from apps.server.scrapers.base import PlanningItem
        catalog.store_planning(db, 1, [PlanningItem(0, "alpha-show", "Alpha Show", "/catalogue/alpha-show/saison2/vostfr", "vostfr", 1795438200),
                                       PlanningItem(2, "inconnu", "Inconnu", "/catalogue/inconnu/saison1/vf", "vf")])
        self.assertEqual(self.http.get("/planning").status_code, 302)        # ancienne adresse
        html = self.http.get("/catalogue?view=planning").get_data(as_text=True)
        self.assertIn("Lundi", html)
        self.assertNotIn("Alpha Show", self.http.get("/catalogue?view=planning&lang=vf").get_data(as_text=True))
        self.assertIn('data-local-time', html)
        self.assertNotIn("Inconnu", html)                                # pas indexé : pas affiché
        catalog.store_planning(db, 1, [PlanningItem(0, "alpha-show", "Alpha Show", "/catalogue/alpha-show/saison2/vostfr", "vostfr"),
                                       PlanningItem(0, "alpha-show", "Alpha Show", "/catalogue/alpha-show/saison2/vf", "vf")])
        from apps.server.core import browse
        [card] = browse.planning_week(db)[0]
        self.assertEqual(card["langs"], ["vostfr", "vf"])    # une seule carte, deux langues
        self.assertEqual([s["lang"] for s in card["slots"]], ["vostfr", "vf"])   # une heure par langue
        catalog.store_planning(db, 1, [PlanningItem(0, "alpha-show", "Alpha Show", "/catalogue/alpha-show/saison2/vostfr",
                                                    "vostfr", 1795438200, "https://img.example/a.webp", "S2", 9)])
        html = self.http.get("/catalogue?view=planning").get_data(as_text=True)
        self.assertIn("https://img.example/a.webp", html)                   # image du site d'abord
        self.assertIn("S2 · Ép. 9", html)
        self.assertIn("<b>VOSTFR</b>", html)

    def test_admin_recognize_page(self):
        """Plan v3 : page « Reconnaissance », choix d'une œuvre et annulation."""
        from apps.server.core import sites
        from apps.server.scrapers.base import SeasonRef, SeriesDetails
        db = self.app.config["DB"]
        page_id = sites.store_page(db, 1, SeriesDetails(key="zeta", title="Zeta", path="/catalogue/zeta/", seasons=[]))
        season_id = sites.store_season(db, page_id, SeasonRef(label="Saison 1", path="/catalogue/zeta/saison1",
                                                              lang="vostfr", number=1))
        db.execute("INSERT INTO site_langs (site_season_id, lang, path, episode_count) "
                   "VALUES (?, 'vostfr', '/catalogue/zeta/saison1/vostfr', 12)", (season_id,))
        db.execute("INSERT INTO anilist_media (id, title_romaji, format, episodes, updated_at, relations, "
                   "details_version) VALUES (4242, 'Zeta Show', 'TV', 12, 9999999999, '[]', 99)")
        db.execute("UPDATE site_seasons SET checked_at = 1, candidates = '[[4242, 70]]' WHERE id = ?", (season_id,))
        html = self.http.get("/admin/recognize").get_data(as_text=True)
        self.assertIn("Déjà rattachés", html)                                     # filtres de la liste
        self.assertIn(f'href="/admin/recognize/page/{page_id}"', html)          # un lien par anime
        self.assertNotIn("Zeta", self.http.get("/admin/recognize?show=linked").get_data(as_text=True))
        self.assertIn("Zeta", self.http.get("/admin/recognize?show=new&src=anime-sama").get_data(as_text=True))
        self.assertIn("1 à vérifier", html)
        html = self.http.get(f"/admin/recognize/page/{page_id}").get_data(as_text=True)
        self.assertIn("Zeta Show", html)                                         # ses candidats, sur sa page
        self.assertIn("Sauvegarder et terminer ✓", html)                         # brouillon : sauvegarde à la main
        self.assertIn("data-draft", html)
        self.assertNotIn('hx-target="closest .rc-group"', html)                  # plus d'envoi à chaque clic
        self.assertEqual(html.count('hx-post="/admin/recognize/'), 1)             # seule la recherche reste immédiate
        response = self.http.post(f"/admin/recognize/{season_id}", data={"action": "choose", "media_id": "4242"},
                                  headers={**HEADERS, "X-Draft": "1"}, base_url=f"http://{HOST}")
        self.assertEqual(response.status_code, 204)                               # sauvegarde du brouillon
        bad = self.http.post(f"/admin/recognize/{season_id}", data={"action": "manual", "manual_id": "rien"},
                             headers={**HEADERS, "X-Draft": "1"}, base_url=f"http://{HOST}")
        self.assertEqual(bad.status_code, 422)
        row = db.one("SELECT media_id, match_state FROM site_seasons WHERE id = ?", (season_id,))
        self.assertEqual((row["media_id"], row["match_state"]), (4242, "admin"))
        self.assertEqual(db.one("SELECT f.title FROM franchises f JOIN works w ON w.franchise_id = f.id "
                                "WHERE w.media_id = 4242")["title"], "Zeta Show")
        history = db.one("SELECT id FROM match_history ORDER BY id DESC LIMIT 1")["id"]
        self.http.post(f"/admin/recognize/undo/{history}", headers=HEADERS, base_url=f"http://{HOST}")
        self.assertEqual(db.one("SELECT match_state FROM site_seasons WHERE id = ?", (season_id,))["match_state"],
                         "pending")
        # Revenir sur n'importe quel choix : recherche, page de la fiche, changer, décalage.
        db.execute("INSERT INTO anilist_media (id, title_romaji, format, episodes, updated_at, relations, "
                   "details_version) VALUES (4343, 'Zeta Show 2', 'TV', 12, 9999999999, '[]', 99)")
        self.http.post(f"/admin/recognize/{season_id}", data={"action": "manual", "manual_id": "https://anilist.co/anime/4242/x"},
                       headers=HEADERS, base_url=f"http://{HOST}")
        self.assertIn("Zeta", self.http.get("/admin/recognize?q=zeta").get_data(as_text=True))
        page = self.http.get(f"/admin/recognize/page/{page_id}").get_data(as_text=True)
        self.assertIn("/catalogue/zeta/", page)                                  # lien vers la fiche du site
        self.assertIn(f"/admin/recognize/season/{season_id}/editor", page)        # saison reconnue : éditeur à la demande
        editor = self.http.get(f"/admin/recognize/season/{season_id}/editor?next=/admin/recognize/page/{page_id}")
        html = editor.get_data(as_text=True)
        self.assertIn('name="query" value="zeta"', html)                          # recherche AniList modifiable
        self.assertIn("Zeta Show", html)                                            # œuvres proposées pour changer
        self.assertIn(f'value="/admin/recognize/page/{page_id}"', html)            # retour à la fiche
        # Recherche AniList sur place : la réponse est l'éditeur seul, avec les résultats en premier.
        class FakeAniList:
            def search(self, text):
                return [{"id": 4444, "title": {"romaji": "Zeta Movie"}, "format": "MOVIE", "episodes": 1,
                         "relations": {"edges": []}}]
        self.app.config["ANILIST_CLIENT"] = FakeAniList()
        response = self.http.post(f"/admin/recognize/{season_id}", data={"action": "search", "query": "zeta movie",
                                  "next": f"/admin/recognize/page/{page_id}"},
                                  headers={**HEADERS, "HX-Request": "true"}, base_url=f"http://{HOST}")
        fragment = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(fragment.lstrip().startswith('<div class="rc-editor"'))
        self.assertIn("1 résultat(s) pour « zeta movie »", fragment)
        titles = [l for l in fragment.splitlines() if "rc-cand-title" in l]
        self.assertIn("Zeta Movie", titles[0])                                     # nouveaux résultats en premier
        self.assertTrue(any("Zeta Show" in t for t in titles))                     # l'œuvre actuelle reste proposée
        self.assertIn("Zeta Show", page)
        response = self.http.post(f"/admin/recognize/{season_id}",
                                  data={"action": "choose", "media_id": "4343", "next": f"/admin/recognize/page/{page_id}"},
                                  headers=HEADERS, base_url=f"http://{HOST}")
        self.assertTrue(response.headers["Location"].endswith(f"/admin/recognize/page/{page_id}"))
        self.assertEqual(db.one("SELECT media_id FROM site_seasons WHERE id = ?", (season_id,))["media_id"], 4343)
        self.http.post(f"/admin/recognize/{season_id}", data={"action": "offset", "offset": "3"},
                       headers=HEADERS, base_url=f"http://{HOST}")
        self.assertEqual(db.one("SELECT episode_offset FROM site_seasons WHERE id = ?", (season_id,))["episode_offset"], 3)
        # Sur place (HTMX) : la fiche seule revient, la saison modifiée ouverte avec le message.
        response = self.http.post(f"/admin/recognize/{season_id}",
                                  data={"action": "offset", "offset": "0", "next": f"/admin/recognize/page/{page_id}",
                                        "shown": str(page_id), "open": "999999"},
                                  headers={**HEADERS, "HX-Request": "true"}, base_url=f"http://{HOST}")
        fragment = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Location", response.headers)
        self.assertIn(f'id="rc-page-{page_id}"', fragment)
        self.assertIn("Choix enregistré.", fragment)
        self.assertIn(f'id="rc-editor-{season_id}"', fragment)
        self.assertIn("hx-vals=", fragment)                                       # fiches et saisons gardées
        self.assertNotIn("<html", fragment)
        self.assertEqual(db.one("SELECT episode_offset FROM site_seasons WHERE id = ?", (season_id,))["episode_offset"], 0)
        history = db.one("SELECT id FROM match_history WHERE site_season_id = ? ORDER BY id DESC", (season_id,))["id"]
        response = self.http.post(f"/admin/recognize/undo/{history}", data={"next": f"/admin/recognize/page/{page_id}"},
                                  headers={**HEADERS, "HX-Request": "true"}, base_url=f"http://{HOST}")
        self.assertIn(f'id="rc-page-{page_id}"', response.get_data(as_text=True))

    def test_admin_crawlers(self):
        self.assertEqual(self.http.get("/admin/crawlers").status_code, 200)
        db = self.app.config["DB"]
        crawler_id = db.one("SELECT c.id FROM crawlers c JOIN sources s ON s.id = c.source_id WHERE c.kind = 'catalog' AND s.name = 'anime-sama'")["id"]
        egress_id = db.one("SELECT id FROM egresses")["id"]
        response = self.http.post(f"/admin/crawlers/{crawler_id}", data={"egress_id": str(egress_id), "delay_ms": "2500", "enabled": "1"},
                                  headers=HEADERS, base_url=f"http://{HOST}")
        self.assertEqual(response.status_code, 302)
        row = db.one("SELECT egress_id, delay_ms, enabled FROM crawlers WHERE id = ?", (crawler_id,))
        self.assertEqual((row["egress_id"], row["delay_ms"], row["enabled"]), (egress_id, 2500, 1))
        # Liens FrAnime : la page du lecteur passe obligatoirement par Flaresolverr -> choix de la sortie.
        page = self.http.get("/admin/crawlers").get_data(as_text=True)
        self.assertEqual(page.count("Flaresolverr (page du lecteur)"), 1)
        self.assertEqual(page.count("<label"), page.count("</label>"))
        franime = db.one("SELECT c.id FROM crawlers c JOIN sources s ON s.id = c.source_id "
                         "WHERE c.kind = 'links' AND s.name = 'franime'")["id"]
        self.http.post(f"/admin/crawlers/{franime}", data={"egress_id": str(egress_id), "delay_ms": "12000", "enabled": "1"},
                       headers=HEADERS, base_url=f"http://{HOST}")
        self.assertEqual(db.one("SELECT egress_id FROM crawlers WHERE id = ?", (franime,))["egress_id"], egress_id)
        # Stats en direct : seulement les chiffres, en hx-swap-oob, un bloc par crawler et par source.
        page = self.http.get("/admin/crawlers").get_data(as_text=True)
        self.assertIn("/admin/crawlers/live", page)
        live = self.http.get("/admin/crawlers/live").get_data(as_text=True)
        self.assertIn(f'id="crawler-meta-{crawler_id}" hx-swap-oob="true"', live)
        self.assertIn(f'id="crawler-dot-{franime}"', live)
        self.assertIn('id="src-kpis-', live)
        self.assertNotIn("<form", live)


if __name__ == "__main__":
    unittest.main()
