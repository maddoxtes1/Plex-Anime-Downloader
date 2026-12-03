"""Source Nakanime : déchiffrement de l'API, sitemaps, page d'épisode, lecteurs (pas de requête réelle).
Les octets chiffrés viennent d'un HAR du site (2026-12-02)."""
import json
import unittest

try:
    import requests  # noqa: F401
    from apps.server.core import links
    from apps.server.core.egress import FlaresolverrResponse
    from apps.server.scrapers import nakanime as nk
    from apps.server.scrapers.base import CatalogItem, FetchError, FlaresolverrFetcher
    READY = True
except ImportError:
    READY = False

OK_SAMPLE = bytes.fromhex("bc65a82ce57db335b222ba")          # /api/t-ou/jsuisla
REACTIONS_SAMPLE = bytes.fromhex(
    "67debfd3e912284f3ec6a79efa152e593ec6ea90be11355278a3bed0f30b321e26cdea90be12355f79dee689e1507e48"
    "7388bdd0be466e0b30deb1d5f2197e067289b0d0b05e2a55798baf9ea64b6b0c2881")

SITEMAP_INDEX = """<?xml version="1.0"?><sitemapindex>
<sitemap><loc>https://nakanime.tv/sitemap-static.xml</loc></sitemap>
<sitemap><loc>https://nakanime.tv/sitemap-anime/1.xml</loc></sitemap>
<sitemap><loc>https://nakanime.tv/sitemap-episodes/1.xml</loc></sitemap></sitemapindex>"""
SITEMAP_ANIME = """<urlset><url><loc>https://nakanime.tv/anime/1633/voyage-vers-agartha</loc></url>
<url><loc>https://nakanime.tv/anime/482/gamers</loc></url>
<url><loc>https://nakanime.tv/anime/482/gamers</loc></url></urlset>"""

PICKER = {"animeId": 1326, "seasons": [
    {"id": 5125, "number": 1, "name": "Saison 1", "episodes": [
        {"number": 1, "title": "À toi qui vis 2000 ans plus tard", "isFiller": False},
        {"number": 2, "title": "Ce jour-là", "isFiller": False},
        {"number": 3, "title": "Une faible étincelle", "isFiller": False}]},
    {"id": 5126, "number": 2, "name": "Saison 2", "episodes": [{"number": 1, "title": "Bête titan"}]},
    {"id": 5199, "number": 1, "name": "OAV", "episodes": [{"number": 1, "title": "Ilse"}]},
    {"id": 5200, "number": 3, "name": "Saison 3", "episodes": []}]}
SIDEBAR = {"animeId": 1326, "slug": "l-attaque-des-titans", "title": "L'Attaque des Titans",
           "posterUrl": "https://image.tmdb.org/t/p/w500/x.jpg", "formatLabel": "Série", "seasonYear": 2013,
           "totalEpisodes": 89, "isSingleEpisode": False}


def episode_page(ep_id, picker=PICKER, sidebar=SIDEBAR):
    return (f'<html><body><main data-page="anime-episode" data-anime-id="1326" data-episode-id="{ep_id}">'
            f'<script id="episode-picker-data" type="application/json">{json.dumps(picker)}</script>'
            f'<script id="episode-sidebar-data" type="application/json">{json.dumps(sidebar)}</script>'
            '</main></body></html>')


def encrypt(obj, a=0x51, b=0x81):
    return nk.xor_stream(json.dumps(obj).encode("utf-8"), a, b)


SOURCES = [
    {"id": 1, "url": "https://caseyseemavoid.com/e/jehkvl8yayma", "host": "voe", "language": "VOSTFR"},
    {"id": 2, "url": "https://vidmoly.org/embed-yr6midd401e5.html", "host": "vidmoly", "language": "VOSTFR"},
    {"id": 3, "url": "https://vidmoly.org/embed-mztw47u1c4or.html", "host": "vidmoly", "language": "VF"},
    {"id": 4, "url": "https://uqload.vc/embed-i9iccro4v5dz.html", "host": "uqload", "language": "VF"},
    {"id": 5, "url": "https://vidmoly.org/embed-mztw47u1c4or.html", "host": "vidmoly", "language": "VF"},
    {"id": 6, "url": "http://insecure.example/e/1", "host": "x", "language": "VF"},
    {"id": 7, "url": "https://vidmoly.org/embed-zz.html", "host": "vidmoly", "language": "VA"},
]


class FakeClient:
    """Flaresolverr factice : une page par URL, avec des cookies comme le vrai."""

    base_url = "http://flaresolverr:8191"

    def __init__(self, pages):
        self.pages = pages
        self.calls = []
        self.sessions = []
        self.used = set()

    def create_session(self, name):
        self.sessions.append(name)

    def get(self, url, timeout_ms=None, session=None, session_ttl_minutes=None):
        self.calls.append(url)
        if session is not None:
            self.used.add(session)
        if url not in self.pages:
            return FlaresolverrResponse(404, url, "not found", [], "")
        return FlaresolverrResponse(200, url, self.pages[url],
                                    [{"name": "XSRF-TOKEN", "value": "e%3Aabc", "domain": "nakanime.tv"}],
                                    "Mozilla/5.0 Flaresolverr")


class FakeResponse:
    def __init__(self, content, status=200, headers=None):
        self.content = content
        self.status_code = status
        self.headers = headers or {"x-enc": "1"}


class FakeSession:
    def __init__(self, answers):
        import requests as rq
        self.answers = answers           # episode_id -> réponse
        self.headers = {}
        self.cookies = rq.cookies.RequestsCookieJar()
        self.posts = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append((url, json, headers))
        return self.answers.get(json["episode_id"], FakeResponse(encrypt([])))


@unittest.skipUnless(READY, "dépendances serveur absentes")
class DecodeTests(unittest.TestCase):
    def test_real_samples(self):
        self.assertEqual(nk.decode_body(OK_SAMPLE), {"ok": True})
        self.assertEqual(nk.decode_body(REACTIONS_SAMPLE)["counts"]["mind_blown"], 16)

    def test_key_restarts_every_32_bytes(self):
        data = [{"url": "https://vidmoly.org/embed-" + "x" * 60 + ".html", "language": "VF"}] * 3
        for a, b in ((0x51, 0x81), (0x16, 0x60), (0xF5, 0x00), (0x00, 0xFF)):
            self.assertEqual(nk.decode_body(encrypt(data, a, b)), data)
            self.assertEqual(nk.decode_body(encrypt({"x": 1}, a, b)), {"x": 1})

    def test_plain_and_garbage(self):
        self.assertEqual(nk.parse_api(b'{"a": 1}', encrypted=False), {"a": 1})
        self.assertEqual(nk.parse_api(encrypt({"a": 1}), encrypted=False), {"a": 1})
        with self.assertRaises(FetchError):
            nk.decode_body(b"\x00\x01\x02\x03")
        with self.assertRaises(FetchError):
            nk.decode_body(b"")


@unittest.skipUnless(READY, "dépendances serveur absentes")
class ParserTests(unittest.TestCase):
    def test_sitemaps(self):
        self.assertEqual(nk.parse_sitemap_index(SITEMAP_INDEX), [1])
        items = nk.parse_sitemap_anime(SITEMAP_ANIME)
        self.assertEqual([(i.key, i.path) for i in items],
                         [("482", "/anime/482/gamers"), ("1633", "/anime/1633/voyage-vers-agartha")])
        self.assertEqual(items[1].title, "Voyage Vers Agartha")
        # XML affiché par le Chrome de Flaresolverr (échappé dans la page)
        self.assertEqual(len(nk.parse_sitemap_anime(SITEMAP_ANIME.replace("<", "&lt;"))), 2)

    def test_series(self):
        details = nk.parse_series(episode_page(95409), "1326")
        self.assertEqual(details.title, "L'Attaque des Titans")
        self.assertEqual(details.path, "/anime/1326/l-attaque-des-titans")
        self.assertEqual([(s.label, s.kind, s.path, s.announced) for s in details.seasons],
                         [("Saison 1", "tv", "/anime/1326/season/1", 3), ("Saison 2", "tv", "/anime/1326/season/2", 1),
                          ("OAV 1", "ova", "/anime/1326/season/1?k=ova", 1)])
        self.assertEqual(details.seasons[0].episodes[1], (2, "Ce jour-là"))
        self.assertEqual(details.info["start"], 2013)
        self.assertEqual(nk.episode_id(episode_page(95410)), 95410)

    def test_film(self):
        film = dict(SIDEBAR, formatLabel="Film", isSingleEpisode=True)
        picker = {"animeId": 7, "seasons": [{"number": 1, "name": "Film", "episodes": [{"number": 1, "title": "Film"}]}]}
        details = nk.parse_series(episode_page(1, picker, film), "7")
        self.assertEqual([(s.label, s.kind) for s in details.seasons], [("Film 1", "film")])

    def test_page_without_picker(self):
        from apps.server.scrapers.base import NotFoundError
        with self.assertRaises(NotFoundError):                    # sauté, ne bloque pas le crawler
            nk.parse_series("<html>Just a moment</html>", "1", "/anime/1/season/1/episode/1")

    def test_film_page_without_picker(self):
        film = dict(SIDEBAR, title="5 centimètres par seconde", formatLabel="Film", isSingleEpisode=True)
        page = (f'<main data-episode-id="77"><script id="episode-sidebar-data" type="application/json">'
                f'{json.dumps(film)}</script></main>')
        details = nk.parse_series(page, "12", "/anime/12/season/1/episode/1")
        self.assertEqual([(s.label, s.kind, s.episodes) for s in details.seasons],
                         [("Film 1", "film", ((1, "5 centimètres par seconde"),))])

    def test_players(self):
        players = nk.parse_players(SOURCES)
        self.assertEqual([(r.host, r.link_key) for r in players["vf"]],
                         [("vidmoly.org", "https://vidmoly.org/embed-mztw47u1c4or.html"),
                          ("uqload.vc", "https://uqload.vc/embed-i9iccro4v5dz.html")])
        self.assertEqual([r.host for r in players["vostfr"]], ["caseyseemavoid.com", "vidmoly.org"])
        self.assertEqual(nk.parse_players({"error": "x"}), {})

    def test_lang_page(self):
        season = nk.parse_series(episode_page(1), "1326").seasons[0]
        vf = nk.parse_players(SOURCES[2:4])
        page = nk.build_lang_page(season, "vf", {1: {}, 2: vf, 3: {}})
        self.assertEqual(page.episode_count, 2)                 # s'arrête au dernier épisode avec un lecteur
        self.assertEqual(page.episodes[0], [])
        self.assertEqual(len(page.episodes[1]), 2)
        self.assertEqual(page.available_langs, ["vf"])
        self.assertEqual(nk.build_lang_page(season, "vostfr", {2: vf}).episode_count, 0)


@unittest.skipUnless(READY, "dépendances serveur absentes")
class PlanningTests(unittest.TestCase):
    def test_week_bounds(self):
        import datetime as dt
        now = dt.datetime(2026, 12, 2, 12, 0, tzinfo=nk.SITE_TZ).timestamp()     # mercredi
        self.assertEqual(nk.week_bounds(now), (dt.date(2026, 11, 30), dt.date(2026, 12, 6)))

    def test_grouped_by_day(self):
        import datetime as dt
        data = {"days": [
            {"date": "2026-12-02", "releases": [
                {"animeId": 1266, "anime": {"title": "Sasaki and Peeps", "posterUrl": "https://img/x.jpg"},
                 "seasonNumber": 2, "episode": {"number": 9}, "releaseTime": "14:20", "languages": ["VOSTFR"]},
                {"animeId": 33, "anime": {"title": "Moi quand je me réincarne en épée"}, "seasonNumber": 2,
                 "episodeNumber": 10, "releaseTime": "16:50", "languages": ["VOSTFR", "VF", "VA"]}]},
            {"date": "2026-12-08", "releases": [                                  # semaine suivante : ignorée
                {"animeId": 5, "anime": {"title": "Plus tard"}, "seasonNumber": 1, "episodeNumber": 1,
                 "releaseTime": "10:00", "languages": ["VOSTFR"]}]}]}
        items = nk.parse_schedule(data, dt.date(2026, 11, 30), dt.date(2026, 12, 6))
        self.assertEqual([(i.key, i.weekday, i.lang, i.season_path, i.episode, i.season_label) for i in items], [
            ("1266", 2, "vostfr", "/anime/1266/season/2?lang=vostfr", 9, "S2"),
            ("33", 2, "vostfr", "/anime/33/season/2?lang=vostfr", 10, "S2"),
            ("33", 2, "vf", "/anime/33/season/2?lang=vf", 10, "S2")])
        when = dt.datetime.fromtimestamp(items[0].release_ts, nk.SITE_TZ)
        self.assertEqual((when.day, when.hour, when.minute), (2, 14, 40))      # + 20 min : « Dispo vers »
        self.assertEqual(items[0].image_url, "https://img/x.jpg")

    def test_real_shape(self):
        import datetime as dt
        data = {"days": [{"date": "2026-11-30", "episodes": [
            {"id": 190824, "number": 43, "title": "My Partner", "seasonNumber": 1, "languages": ["VOSTFR"],
             "anime": {"id": 2663, "slug": "star-detective-precure", "title": "Star Detective PreCure!",
                       "posterUrl": "https://image.tmdb.org/t/p/w500/z.jpg", "releaseTime": "07:45"}}]}]}
        items = nk.parse_schedule(data, dt.date(2026, 11, 30), dt.date(2026, 12, 6))
        self.assertEqual([(i.key, i.weekday, i.lang, i.episode, i.title) for i in items],
                         [("2663", 0, "vostfr", 43, "Star Detective PreCure!")])
        when = dt.datetime.fromtimestamp(items[0].release_ts, nk.SITE_TZ)
        self.assertEqual((when.day, when.hour, when.minute), (30, 8, 5))

    def test_flat_iso_list(self):
        import datetime as dt
        data = {"data": [{"anime": {"id": 7, "title": "X"}, "seasonNumber": 1, "episodeNumber": 3,
                          "releaseAt": "2026-12-05T13:30:00Z", "languages": [{"code": "vf"}]}]}
        items = nk.parse_schedule(data, dt.date(2026, 11, 30), dt.date(2026, 12, 6))
        self.assertEqual([(i.key, i.weekday, i.lang) for i in items], [("7", 5, "vf")])
        self.assertEqual(dt.datetime.fromtimestamp(items[0].release_ts, nk.SITE_TZ).hour, 14)   # 13:30 UTC = 14:30 Paris

    def test_planning_calls_the_week(self):
        import datetime as dt
        session = FakeSession({})
        answer = {"days": [{"date": "2026-12-03", "releases": [
            {"animeId": 9, "anime": {"title": "Y"}, "seasonNumber": 1, "episodeNumber": 2, "releaseTime": "20:00",
             "languages": ["VOSTFR"]}]}]}
        calls = []
        session.get = lambda url, headers=None, timeout=None: calls.append(url) or FakeResponse(nk.xor_stream(
            json.dumps(answer).encode(), 0x33, 0x44))
        source = nk.NakanimeSource("https://nakanime.tv", FlaresolverrFetcher(FakeClient({})), session=session,
                                   clock=lambda: dt.datetime(2026, 12, 2, 9, 0, tzinfo=nk.SITE_TZ).timestamp())
        items = source.planning()
        self.assertEqual(calls, ["https://nakanime.tv/api/schedule?from=2026-11-30&to=2026-12-06"])
        self.assertEqual([(i.key, i.weekday) for i in items], [("9", 3)])


@unittest.skipUnless(READY, "dépendances serveur absentes")
class SourceTests(unittest.TestCase):
    def setUp(self):
        nk.clear_cache()
        base = "https://nakanime.tv"
        self.client = FakeClient({
            f"{base}/sitemap.xml": SITEMAP_INDEX,
            f"{base}/sitemap-anime/1.xml": SITEMAP_ANIME,
            f"{base}/anime/1326/season/1/episode/1": episode_page(95409),
            f"{base}/anime/1326/season/1/episode/2": episode_page(95410),
            f"{base}/anime/1326/season/1/episode/3": episode_page(95411),
            f"{base}/anime/1326/season/2/episode/1": episode_page(95500),
            f"{base}/anime/9/season/0/episode/1": episode_page(1, {"animeId": 9, "seasons": [
                {"number": 0, "name": "Spécial", "episodes": [{"number": 1, "title": "x"}]}]}),
            f"{base}/anime/9/special": '<a href="/anime/9/season/0/episode/1">Ep 1</a>',
        })
        self.session = FakeSession({95410: FakeResponse(encrypt(SOURCES)),
                                    95409: FakeResponse(json.dumps(SOURCES[:2]).encode(), headers={})})
        self.source = nk.NakanimeSource(base, FlaresolverrFetcher(self.client), session=self.session,
                                        sleep=lambda s: None)

    def test_catalog(self):
        page = self.source.catalog_page(1)
        self.assertEqual((page.page, page.last_page, len(page.items)), (1, 1, 2))
        self.source.catalog_page(1)
        self.assertEqual(self.client.calls.count("https://nakanime.tv/sitemap.xml"), 1)    # en cache

    def test_series_and_links(self):
        details = self.source.series(CatalogItem("1326", "x", "/anime/1326/l-attaque-des-titans"))
        season = details.seasons[0]
        vostfr = self.source.season_lang(season, "vostfr")
        self.assertEqual(vostfr.available_langs, ["vostfr", "vf"])
        self.assertEqual([[r.host for r in e] for e in vostfr.episodes],
                         [["caseyseemavoid.com", "vidmoly.org"], ["caseyseemavoid.com", "vidmoly.org"]])
        vf = self.source.season_lang(season, "vf")
        self.assertEqual([[r.host for r in e] for e in vf.episodes], [[], ["vidmoly.org", "uqload.vc"]])
        # Épisode 1 : id lu sur la page de la fiche (pas rechargée) ; une seule API par épisode.
        self.assertEqual(self.client.calls.count("https://nakanime.tv/anime/1326/season/1/episode/1"), 1)
        self.assertEqual(len(self.session.posts), 3)
        url, payload, headers = self.session.posts[1]
        self.assertEqual(url, "https://nakanime.tv/api/sources/anime")
        self.assertEqual(payload, {"title": "S1E2 – Ce jour-là", "anime_id": 1326, "turnstile_token": "",
                                   "episode_id": 95410})
        self.assertEqual(headers["X-XSRF-TOKEN"], "e:abc")
        self.assertEqual(len(self.session.cookies), 1)            # remplacés à chaque page, pas empilés
        self.assertEqual(self.session.headers["User-Agent"], "Mozilla/5.0 Flaresolverr")

    def test_pages_share_one_solver_session(self):
        self.source.series(CatalogItem("1326", "x", "/anime/1326/x"))
        self.source.page("/anime/1326/season/1/episode/2")
        self.assertEqual(self.client.sessions, ["pad-nakanime"])     # créée une seule fois
        self.assertEqual(self.client.used, {"pad-nakanime"})
        nk.NakanimeSource("https://nakanime.tv", FlaresolverrFetcher(self.client), session=self.session,
                          sleep=lambda s: None).page("/anime/1326/season/1/episode/3")
        self.assertEqual(self.client.sessions, ["pad-nakanime"])     # gardée entre deux instances

    def test_lost_session_is_recreated(self):
        from apps.server.core.egress import EgressError
        real_get, fails = self.client.get, [1]

        def lost(url, timeout_ms=None, **kw):
            if fails[0]:
                fails[0] -= 1
                raise EgressError("egress.solver_error", "This session does not exist.")
            return real_get(url, **kw)
        self.client.get = lost
        self.source.page("/anime/1326/season/1/episode/2")
        self.assertEqual(self.client.sessions, ["pad-nakanime", "pad-nakanime"])

    def test_first_episode_fallback(self):
        details = self.source.series(CatalogItem("9", "x", "/anime/9/special"))
        self.assertEqual([(s.label, s.kind) for s in details.seasons], [("Spécial 0", "special")])

    def test_rate_limit(self):
        from apps.server.scrapers.base import BlockedError
        self.session.answers[95410] = FakeResponse(b"", 429, {"Retry-After": "30"})
        season = self.source.series(CatalogItem("1326", "x", "/anime/1326/x")).seasons[0]
        with self.assertRaises(BlockedError) as caught:
            self.source.season_lang(season, "vf")
        self.assertEqual(caught.exception.retry_after, 30.0)

    def test_refused_episode_is_skipped(self):
        self.session.answers[95410] = FakeResponse(b"", 400, {})
        season = self.source.series(CatalogItem("1326", "x", "/anime/1326/x")).seasons[0]
        page = self.source.season_lang(season, "vostfr")
        self.assertEqual([len(e) for e in page.episodes], [2])          # épisode 2 sans lecteur, pas d'erreur

    def test_challenge_failure_is_retried(self):
        from apps.server.core.egress import EgressError
        from apps.server.scrapers.base import BlockedError
        real_get, fails = self.client.get, [2]

        def flaky(url, timeout_ms=None, **_):
            if fails[0]:
                fails[0] -= 1
                raise EgressError("egress.solver_error", "Timeout after 60.0 seconds")
            return real_get(url)
        self.client.get = flaky
        self.assertEqual(self.source.series(CatalogItem("1326", "x", "/anime/1326/x")).key, "1326")
        fails[0] = 3
        with self.assertRaises(BlockedError):
            self.source.page("/anime/1326/season/1/episode/2")

    def test_resolver(self):
        resolver = links.RESOLVERS["nakanime"]("https://nakanime.tv", proxy_url=None)
        self.assertEqual(resolver.resolve({"link_key": "https://uqload.vc/embed-a.html"}), "https://uqload.vc/embed-a.html")
        with self.assertRaises(links.LinkError):
            resolver.resolve({"link_key": "/api/x"})


@unittest.skipUnless(READY, "dépendances serveur absentes")
class CrawlerTests(unittest.TestCase):
    def test_catalog_crawler_uses_flaresolverr_by_default(self):
        import tempfile
        from pathlib import Path
        from apps.server.core import egress as eg
        from apps.server.core.db import open_server_db
        from apps.server.scheduler.catalog_crawler import CatalogCrawler, CatalogCrawlerManager
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = open_server_db(Path(tmp) / "server.db")
            CatalogCrawlerManager(db).ensure_rows()
            crawler_id = db.one("SELECT c.id FROM crawlers c JOIN sources s ON s.id = c.source_id "
                                "WHERE s.name = 'nakanime' AND c.kind = 'catalog'")["id"]
            seen = []
            crawler = CatalogCrawler(db, crawler_id, sleep=lambda s: None,
                                     fetcher_factory=lambda row: seen.append(dict(row)) or object())
            row = crawler._row()
            self.assertIsNone(row["egress_id"])
            self.assertIsNone(crawler._source(row))                 # aucune sortie : on attend
            eg.record_ok(db, eg.add_egress(db, "vpn", "http://flaresolverr:8191"), "1.1.1.1")
            self.assertIsInstance(crawler._source(row), nk.NakanimeSource)
            self.assertEqual(seen[-1]["flaresolverr_url"], "http://flaresolverr:8191")


if __name__ == "__main__":
    unittest.main()
