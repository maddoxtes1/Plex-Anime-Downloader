"""Phase 5 : crawlers de liens (D39)."""
import tempfile
import time
import unittest
from pathlib import Path

from apps.server.core.db import open_server_db

try:
    import requests  # noqa: F401
    from apps.server.core import egress as eg
    from apps.server.core import links
    from apps.server.core import proxies as px
    from apps.server.scheduler.catalog_crawler import CatalogCrawlerManager
    from apps.server.scheduler.link_crawler import LinkCrawler
    READY = True
except ImportError:
    READY = False


class FakeResponse:
    def __init__(self, status=200, text="", headers=None):
        self.status_code, self.text, self.headers = status, text, headers or {}


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.headers, self.proxies, self.calls = {}, {}, []

    def get(self, url, params=None, headers=None, timeout=None, proxies=None):
        self.calls.append((url, params, headers))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeResolver:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)

    def resolve(self, link):
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@unittest.skipUnless(READY, "dépendances absentes (lancer dans Docker)")
class LinksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = open_server_db(Path(self.tmp.name) / "server.db")
        CatalogCrawlerManager(self.db).ensure_rows()
        self.crawler_id = self.db.one("SELECT id FROM crawlers WHERE kind = 'links'")["id"]
        self.db.execute("UPDATE crawlers SET delay_ms = 0")
        series = self.db.execute("INSERT INTO series (title, title_norm, updated_at, anilist_id) VALUES ('A', 'a', 0, 1)").lastrowid
        entry = self.db.execute("INSERT INTO source_entries (source_id, series_id, source_key, title, path) "
                                "VALUES (1, ?, 'a', 'A', '/catalogue/a/')", (series,)).lastrowid
        season = self.db.execute("INSERT INTO seasons (series_id, number, label, anilist_status) VALUES (?, 1, 'S1', 'matched')",
                                 (series,)).lastrowid
        self.ss = self.db.execute("INSERT INTO source_seasons (source_entry_id, season_id, lang, path, jeton) "
                                  "VALUES (?, ?, 'vostfr', '/catalogue/a/saison1/vostfr', 'JET')", (entry, season)).lastrowid
        self.links = []
        for n in (1, 2, 3):
            episode = self.db.execute("INSERT INTO episodes (season_id, number) VALUES (?, ?)", (season, n)).lastrowid
            self.links.append(self.db.execute(
                "INSERT INTO episode_links (episode_id, source_season_id, lang, host, link_key) VALUES (?, ?, 'vostfr', "
                "'video.sibnet.ru', ?)", (episode, self.ss, str(100 + n))).lastrowid)
        eg.record_ok(self.db, eg.add_egress(self.db, "vpn", "http://flaresolverr:8191"), "1.1.1.1")
        self.proxy_id = px.add_proxy(self.db, "gluetun", "http://gluetun:8888")
        px.record_ok(self.db, self.proxy_id, "5.5.5.5")

    def tearDown(self):
        self.tmp.cleanup()

    def crawler(self, outcomes):
        sleeps = []
        resolver = FakeResolver(outcomes)        # le même pour tous les pas
        crawler = LinkCrawler(self.db, self.crawler_id, sleep=sleeps.append, resolver_factory=lambda row: resolver)
        return crawler, sleeps

    def link(self, link_id):
        return self.db.one("SELECT * FROM episode_links WHERE id = ?", (link_id,))

    def test_new_queue_first_and_feeds_old_catalogue(self):
        """Plan v3, transition : la nouvelle file passe avant l'ancienne ; l'URL trouvée sert aux deux."""
        from apps.server.core import sites
        from apps.server.scrapers.base import EpisodeLinkRef, SeasonLangPage, SeasonRef, SeriesDetails
        page_id = sites.store_page(self.db, 1, SeriesDetails(key="a", title="A", path="/catalogue/a/", seasons=[]))
        season_id = sites.store_season(self.db, page_id, SeasonRef(label="S1", path="/catalogue/a/saison1",
                                                                   lang="vostfr", number=1))
        sites.store_lang(self.db, season_id, SeasonLangPage(
            lang="vostfr", path="/catalogue/a/saison1/vostfr", available_langs=["vostfr"], jeton="JET",
            episodes=[[EpisodeLinkRef(link_key="102", host="video.sibnet.ru")]]))
        crawler, _ = self.crawler(["https://video.sibnet.ru/shell.php?videoid=2",
                                   "https://video.sibnet.ru/shell.php?videoid=1"])
        self.assertEqual(crawler.step(), "waiting")              # nouvelle file (saison pas encore reconnue)
        self.assertEqual(self.db.one("SELECT url FROM link_keys WHERE key = '102'")["url"],
                         "https://video.sibnet.ru/shell.php?videoid=2")
        self.assertEqual(self.link(self.links[1])["status"], "ok")      # l'ancien catalogue en profite
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM resolve_queue")["n"], 0)
        self.assertEqual(crawler.step(), "ok")                   # nouvelle file vide : l'ancienne reprend
        self.assertEqual(self.link(self.links[0])["status"], "ok")

    def test_claim_locks_and_expires(self):
        first = links.claim(self.db, 1, self.crawler_id)
        second = links.claim(self.db, 1, 999)
        self.assertNotEqual(first["id"], second["id"])           # une réservation par crawler
        self.assertEqual(first["jeton"], "JET")
        later = int(time.time()) + links.LOCK_TTL + 1
        self.assertEqual(links.claim(self.db, 1, 999, now=later)["id"], first["id"])  # réservation expirée reprise

    def test_ok_and_unsupported_host(self):
        crawler, _ = self.crawler(["https://video.sibnet.ru/shell.php?videoid=1", "https://voe.sx/e/abc"])
        self.assertEqual(crawler.step(), "ok")
        self.assertEqual((self.link(self.links[0])["status"], self.link(self.links[0])["url"]),
                         ("ok", "https://video.sibnet.ru/shell.php?videoid=1"))
        self.assertEqual(crawler.step(), "dead")                 # lecteur que mp4mdl ne lit pas

    def test_failure_backoff_then_dead(self):
        crawler, _ = self.crawler([links.LinkError("lien.php : origine")] * links.MAX_ATTEMPTS)
        self.assertEqual(crawler.step(), "failed_retry")
        row = self.link(self.links[0])
        self.assertEqual(row["attempts"], 1)
        self.assertGreater(row["next_try_at"], int(time.time()) + 60)
        self.db.execute("UPDATE episode_links SET attempts = ? WHERE id = ?", (links.MAX_ATTEMPTS - 1, self.links[1]))
        self.db.execute("UPDATE episode_links SET next_try_at = 0 WHERE id = ?", (self.links[0],))
        results = [crawler.step() for _ in range(2)]
        self.assertIn("failed_dead", results)

    def test_rate_limit_releases_and_slows_down(self):
        crawler, sleeps = self.crawler([links.RateLimited(12)])
        self.assertEqual(crawler.step(), "rate_limited")
        self.assertIsNone(self.link(self.links[0])["locked_by"])  # rendu à la file
        self.assertEqual(self.link(self.links[0])["attempts"], 0) # ne compte pas comme un échec du lien
        self.assertEqual(sleeps[-1], 12)
        self.assertEqual(crawler.slowdown, 2)

    def test_repeated_blocks_take_a_long_pause(self):
        crawler, sleeps = self.crawler([links.Blocked("403")] * 3)
        for _ in range(3):
            crawler.step()
        self.assertIn(30 * 60, sleeps)                  # IP du serveur bloquée : longue pause

    def test_blocks_through_proxy_pause_it(self):
        self.db.execute("UPDATE crawlers SET proxy_id = ? WHERE id = ?", (self.proxy_id, self.crawler_id))
        crawler, sleeps = self.crawler([links.Blocked("403")] * 3)
        for _ in range(3):
            crawler.step()
        self.assertNotIn(30 * 60, sleeps)
        self.assertEqual(self.db.one("SELECT status FROM proxies")["status"], "paused")
        self.assertEqual(crawler.step(), "proxy_unavailable")

    def test_default_resolver_uses_proxy(self):
        self.db.execute("UPDATE crawlers SET proxy_id = ? WHERE id = ?", (self.proxy_id, self.crawler_id))
        crawler = LinkCrawler(self.db, self.crawler_id)
        resolver = crawler.resolver_factory(crawler._row())
        self.assertEqual(resolver.session.proxies["https"], "http://gluetun:8888")

    def test_network_error_releases(self):
        crawler, _ = self.crawler([links.NetworkError("proxy down")])
        self.assertEqual(crawler.step(), "network")
        self.assertEqual(self.link(self.links[0])["attempts"], 0)

    def test_idle_when_nothing(self):
        self.db.execute("UPDATE episode_links SET status = 'ok', url = 'x'")
        crawler, _ = self.crawler([])
        self.assertEqual(crawler.step(), "idle")

    def test_resolver_parsing(self):
        link = links.claim(self.db, 1, self.crawler_id)
        ok = links.AnimeSamaResolver("https://anime-sama.to", session=FakeSession([FakeResponse(200, '{"u":"https://video.sibnet.ru/x"}')]))
        self.assertEqual(ok.resolve(link), "https://video.sibnet.ru/x")
        url, params, headers = ok.session.calls[0]
        self.assertEqual((url, params["j"], params["l"]), ("https://anime-sama.to/api/lien.php", "JET", "101"))
        self.assertEqual(headers["Referer"], "https://anime-sama.to/catalogue/a/saison1/vostfr/")
        self.assertEqual((headers["Sec-Fetch-Mode"], headers["Sec-Fetch-Site"]), ("cors", "same-origin"))
        cases = [
            (FakeResponse(200, '{"erreur":"trop"}'), links.RateLimited),
            (FakeResponse(429, "", {"Retry-After": "30"}), links.RateLimited),
            (FakeResponse(200, '{"erreur":"origine"}'), links.LinkError),
            (FakeResponse(403, "denied"), links.Blocked),
            (FakeResponse(502, "bad gateway"), links.NetworkError),
            (requests.exceptions.ProxyError("no proxy"), links.NetworkError),
            (FakeResponse(200, "<html>"), links.LinkError),
        ]
        for response, error in cases:
            with self.subTest(error=error.__name__):
                resolver = links.AnimeSamaResolver("https://anime-sama.to", session=FakeSession([response]))
                with self.assertRaises(error):
                    resolver.resolve(link)




if __name__ == "__main__":
    unittest.main()
