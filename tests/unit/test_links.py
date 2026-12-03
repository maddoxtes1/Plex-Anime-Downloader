"""Phase 5 puis plan v3 : crawlers de liens (D39), file de résolution (resolve.py)."""
import tempfile
import time
import unittest
from pathlib import Path

from apps.server.core.db import open_server_db

try:
    import requests  # noqa: F401
    from apps.server.core import egress as eg
    from apps.server.core import links, resolve, sites
    from apps.server.scrapers.base import EpisodeLinkRef, SeasonLangPage, SeasonRef, SeriesDetails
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
        self.crawler_id = self.db.one("SELECT c.id FROM crawlers c JOIN sources s ON s.id = c.source_id WHERE c.kind = 'links' AND s.name = 'anime-sama'")["id"]
        self.db.execute("UPDATE crawlers SET delay_ms = 0")
        # Plan v3 : une page de site, une saison reconnue, trois liens dans la file de résolution.
        page_id = sites.store_page(self.db, 1, SeriesDetails(key="a", title="A", path="/catalogue/a/", seasons=[]))
        season_id = sites.store_season(self.db, page_id, SeasonRef(label="S1", path="/catalogue/a/saison1",
                                                                   lang="vostfr", number=1))
        self.db.execute("INSERT INTO franchises (id, title, created_at, updated_at) VALUES (1, 'A', 0, 0)")
        self.db.execute("INSERT INTO works (media_id, franchise_id, kind, created_at, updated_at) VALUES (1, 1, 'tv', 0, 0)")
        self.db.execute("UPDATE site_seasons SET media_id = 1, match_state = 'auto' WHERE id = ?", (season_id,))
        sites.store_lang(self.db, season_id, SeasonLangPage(
            lang="vostfr", path="/catalogue/a/saison1/vostfr", available_langs=["vostfr"], jeton="JET",
            episodes=[[EpisodeLinkRef(link_key=str(100 + n), host="video.sibnet.ru")] for n in (1, 2, 3)]))
        self.links = [r["id"] for r in self.db.all("SELECT id FROM link_keys ORDER BY key")]
        eg.record_ok(self.db, eg.add_egress(self.db, "vpn", "http://flaresolverr:8191"), "1.1.1.1")
        self.proxy_id = px.add_proxy(self.db, "gluetun", "http://gluetun:8888")
        px.record_ok(self.db, self.proxy_id, "5.5.5.5")

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def crawler(self, outcomes):
        sleeps = []
        resolver = FakeResolver(outcomes)        # le même pour tous les pas
        crawler = LinkCrawler(self.db, self.crawler_id, sleep=sleeps.append, resolver_factory=lambda row: resolver)
        return crawler, sleeps

    def link(self, key_id):
        """Le lien du site et sa place dans la file (None si sorti de la file)."""
        return self.db.one("SELECT lk.*, q.attempts, q.next_try_at, q.locked_by, q.link_key_id AS queued "
                           "FROM link_keys lk LEFT JOIN resolve_queue q ON q.link_key_id = lk.id WHERE lk.id = ?",
                           (key_id,))

    def test_claim_locks_and_expires(self):
        first = resolve.claim(self.db, 1, self.crawler_id)
        second = resolve.claim(self.db, 1, 999)
        self.assertNotEqual(first["id"], second["id"])           # une réservation par crawler
        self.assertEqual(first["jeton"], "JET")
        later = int(time.time()) + resolve.LOCK_TTL + 1
        self.assertEqual(resolve.claim(self.db, 1, 999, now=later)["id"], first["id"])  # réservation expirée reprise

    def test_ok_and_unsupported_host(self):
        crawler, _ = self.crawler(["https://video.sibnet.ru/shell.php?videoid=1", "https://voe.sx/e/abc"])
        self.assertEqual(crawler.step(), "new")                  # URL ajoutée pour l'épisode
        row = self.link(self.links[0])
        self.assertEqual((row["url"], row["queued"]), ("https://video.sibnet.ru/shell.php?videoid=1", None))
        self.assertEqual(crawler.step(), "new")
        status = {r["host"]: r["status"] for r in self.db.all("SELECT host, status FROM player_urls")}
        self.assertEqual(status, {"video.sibnet.ru": "ok", "voe.sx": "dead"})   # lecteur que mp4mdl ne lit pas

    def test_failure_backoff_then_dead(self):
        crawler, _ = self.crawler([links.LinkError("lien.php : origine")] * resolve.MAX_ATTEMPTS)
        self.assertEqual(crawler.step(), "failed_retry")
        row = self.link(self.links[0])
        self.assertEqual(row["attempts"], 1)
        self.assertGreater(row["next_try_at"], int(time.time()) + 60)
        self.db.execute("UPDATE resolve_queue SET attempts = ? WHERE link_key_id = ?",
                        (resolve.MAX_ATTEMPTS - 1, self.links[1]))
        results = [crawler.step() for _ in range(2)]
        self.assertIn("failed_dropped", results)                  # sort de la file (revient au prochain scan)
        self.assertIsNone(self.link(self.links[1])["queued"])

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

    def test_blocks_through_proxy_are_counted(self):
        self.db.execute("UPDATE crawlers SET proxy_id = ? WHERE id = ?", (self.proxy_id, self.crawler_id))
        crawler, sleeps = self.crawler([links.Blocked("403")] * 3)
        for _ in range(3):
            crawler.step()
        self.assertNotIn(30 * 60, sleeps)
        row = self.db.one("SELECT status, fail_count FROM proxies")
        self.assertEqual((row["status"], row["fail_count"]), ("ok", 1))   # jamais de pause : on réessaie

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
        self.db.execute("DELETE FROM resolve_queue")
        crawler, _ = self.crawler([])
        self.assertEqual(crawler.step(), "idle")

    def test_resolver_parsing(self):
        link = resolve.claim(self.db, 1, self.crawler_id)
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
