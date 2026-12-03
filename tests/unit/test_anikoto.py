"""Source Anikoto : sitemaps, fiche, épisodes, 4 versions (VOSTFR / VOSTEN / VA / VASTFR) et résolveur.
Données recopiées en petit d'un HAR du site (2026-12-03), pas de requête réelle."""
import json
import unittest

try:
    import requests  # noqa: F401
    from apps.server.core import links
    from apps.server.scrapers import anikoto as ak
    from apps.server.scrapers.base import CatalogItem, NotFoundError
    READY = True
except ImportError:
    READY = False

INDEX = """<sitemapindex><sitemap><loc>https://anikoto.cz/sitemap/general.xml</loc></sitemap>
<sitemap><loc>https://anikoto.cz/sitemap/list-1.xml</loc></sitemap><sitemap><loc>https://anikoto.cz/sitemap/list-2.xml</loc></sitemap></sitemapindex>"""
LIST = """<urlset><url><loc>https://anikoto.cz/watch/shin-chan-xrihv</loc></url>
<url><loc>https://anikoto.cz/watch/fool-night-faef2</loc></url><url><loc>https://anikoto.cz/watch/fool-night-faef2</loc></url></urlset>"""
WATCH = """<html><head><meta property="og:image" content="https://cdn.anipixcdn.co/thumbnail/ddf6.jpg" /></head><body>
<div id="watch-main" class="layout-page-watchtv watch-wrap" data-id="9038" data-url="https://anikoto.cz/watch/fool-night-faef2">
<h1 class="title d-title" data-jp="フールナイト"> Fool Night </h1>
<div class="bmeta"><div class="meta"><div> Type: <span>ONA</span> </div>
<div> Premiered: <span> <a href="/filter?season[]=fall"> FALL 2026 </a> </span> </div>
<div> Aired: <span>Nov 26, 2026</span> </div>
<div>Status: <span><a href="/status/finished-airing"> Finished Airing </a></span></div></div>
<div class="meta"><div>Episodes: <span> 12</span></div></div></div></div></body></html>"""


def episode(num, sub="1", dub="1", ids=None):
    return (f'<li><a href="#" data-id="1397{num}" data-num="{num}" data-slug="{num}" data-mal="64459" '
            f'data-sub="{sub}" data-dub="{dub}" data-ids="{ids or "IDS" + str(num)}" class=""><b>{num}</b></a></li>')


EPISODES = json.dumps({"status": 200, "result": '<div class="body"><ul class="ep-range">' + episode(1) + episode(2)
                       + episode(3, dub="0") + '<li><a data-num="3.5" data-sub="1" data-dub="0" data-ids="X">3.5</a></li>'
                       + "</ul></div>"})
SERVERS = json.dumps({"status": 200, "result": """<div class="servers"><div class="type" data-type="sub"><label>SUB</label><ul>
<li data-ep-id="139770" data-sv-id="323" data-link-id="SUB-HD1">HD-1</li>
<li data-ep-id="139770" data-sv-id="e54" data-link-id="SUB-VS2">Vidstream-2</li>
<li data-ep-id="139770" data-sv-id="1a7" data-link-id="SUB-VS1">Vidstream-1</li></ul></div>
<div class="type" data-type="dub"><label>DUB</label><ul>
<li data-ep-id="139770" data-sv-id="323" data-link-id="DUB-HD1">HD-1</li>
<li data-ep-id="139770" data-sv-id="e54" data-link-id="DUB-VS2">Vidstream-2</li></ul></div></div>"""})
URLS = {"SUB-VS2": "https://megaplay.buzz/stream/s-2/190261/sub", "SUB-HD1": "https://megaplay.buzz/stream/s-2/190261/sub?s=tcdn",
        "DUB-VS2": "https://megaplay.buzz/stream/s-2/190261/dub", "DUB-HD1": "https://megaplay.buzz/stream/s-2/190261/dub?s=tcdn",
        "SUB-VS1": "https://other.example/e/1"}


class FakeResponse:
    def __init__(self, text, status=200):
        self.text = text
        self.status_code = status
        self.headers = {}


class FakeFetcher:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, referer=None):
        self.calls.append(url)
        if url not in self.pages:
            raise NotFoundError(url)
        return self.pages[url]


class FakeSession:
    def __init__(self, answer):
        self.headers, self.proxies, self.calls, self.answer = {}, {}, [], answer

    def get(self, url, headers=None, timeout=None):
        self.calls.append((url, headers))
        return self.answer(url)


def site(url):
    if "/ajax/episode/list/9038" in url:
        return FakeResponse(EPISODES)
    if "/ajax/server/list" in url:
        return FakeResponse(SERVERS)
    if "/ajax/server?get=" in url:
        key = url.split("get=")[1]
        return FakeResponse(json.dumps({"status": 200, "result": {"url": URLS[key], "skip_data": {}}}))
    return FakeResponse("", 404)


@unittest.skipUnless(READY, "dépendances serveur absentes")
class ParserTests(unittest.TestCase):
    def test_sitemaps(self):
        self.assertEqual(ak.parse_sitemap_index(INDEX), [1, 2])
        items = ak.parse_sitemap_list(LIST)
        self.assertEqual([(i.key, i.title, i.path) for i in items],
                         [("fool-night-faef2", "Fool Night", "/watch/fool-night-faef2"),
                          ("shin-chan-xrihv", "Shin Chan", "/watch/shin-chan-xrihv")])

    def test_series(self):
        details, anime_id = ak.parse_series(WATCH, "fool-night-faef2")
        self.assertEqual(anime_id, 9038)
        self.assertEqual((details.title, details.path), ("Fool Night", "/watch/fool-night-faef2"))
        season = details.seasons[0]
        self.assertEqual((season.label, season.kind, season.announced, season.lang), ("Saison 1", "tv", 12, "vostfr"))
        self.assertEqual(details.info["titles"], ["Fool Night", "フールナイト"])
        self.assertEqual((details.info["format"], details.info["start"]), ("ONA", "Nov 26, 2026"))
        double = WATCH.replace(" Fool Night </h1>", " Love, Chunibyo &amp;amp; Other Delusions! </h1>")
        self.assertEqual(ak.parse_series(double, "x")[0].title, "Love, Chunibyo & Other Delusions!")   # échappé deux fois
        movie = WATCH.replace("<span>ONA</span>", "<span>Movie</span>")
        self.assertEqual(ak.parse_series(movie, "x")[0].seasons[0].label, "Film 1")
        with self.assertRaises(NotFoundError):
            ak.parse_series("<html></html>", "x")

    def test_episodes_and_four_versions(self):
        episodes = ak.parse_episodes(json.loads(EPISODES)["result"])
        self.assertEqual([(e.number, e.sub, e.dub, e.mal) for e in episodes],
                         [(1, True, True, 64459), (2, True, True, 64459), (3, True, False, 64459)])
        season = ak.parse_series(WATCH, "fool-night-faef2")[0].seasons[0]
        pages = {lang: ak.build_lang_page(season, lang, episodes) for lang in ("vostfr", "vosten", "va", "vastfr")}
        self.assertEqual(pages["vostfr"].available_langs, ["vostfr", "vosten", "va", "vastfr"])
        self.assertEqual(pages["vostfr"].episode_count, 3)
        self.assertEqual(pages["va"].episode_count, 2)                    # épisode 3 pas doublé
        self.assertEqual([r.link_key for e in pages["vosten"].episodes for r in e], ["IDS1#sub", "IDS2#sub", "IDS3#sub"])
        self.assertEqual([r.link_key for e in pages["vastfr"].episodes for r in e], ["IDS1#dub", "IDS2#dub"])
        self.assertEqual({r.host for e in pages["vostfr"].episodes for r in e}, {"megaplay.buzz"})
        self.assertEqual(pages["va"].path, "/watch/fool-night-faef2?lang=va")


WEEK = json.dumps({"status": 200, "result": '<div class="sc-week"><div class="sc-day past" data-time="1795996800" '
                   'data-label="Mon 30 Nov"></div><div class="sc-day on today" data-time="1796256000" data-label="Thu 3 Dec">'
                   '</div></div>'})
DAY = json.dumps({"status": 200, "result": """<div class="items"><a class="item" href="https://anikoto.cz/watch/rilakkuma-qvmgp/ep-35?type=sub">
  <div class="time" data-tip="8745">00:26</div><div class="ep"><span>Episode 35</span></div>
  <div class="title d-title" data-jp="Rilakkuma">
    Rilakkuma
  </div></a><a class="item" href="https://anikoto.cz/watch/keroro-gunsou-1c327/ep-10?type=dub">
  <div class="time">23:30</div><div class="title d-title">Keroro Gunsou</div></a></div>"""})


@unittest.skipUnless(READY, "dépendances serveur absentes")
class PlanningTests(unittest.TestCase):
    def test_day(self):
        import datetime as dt
        items = ak.parse_schedule_day(json.loads(DAY)["result"], 1796256000)          # jeu. 3 déc. 00:00 UTC
        self.assertEqual([(i.key, i.lang, i.episode, i.season_path) for i in items], [
            ("rilakkuma-qvmgp", "vostfr", 35, "/watch/rilakkuma-qvmgp?lang=vostfr"),
            ("rilakkuma-qvmgp", "vosten", 35, "/watch/rilakkuma-qvmgp?lang=vosten"),
            ("keroro-gunsou-1c327", "va", 10, "/watch/keroro-gunsou-1c327?lang=va"),
            ("keroro-gunsou-1c327", "vastfr", 10, "/watch/keroro-gunsou-1c327?lang=vastfr")])
        self.assertEqual(items[0].title, "Rilakkuma")
        self.assertEqual(dt.datetime.fromtimestamp(items[0].release_ts, dt.timezone.utc).strftime("%d %H:%M"), "03 00:26")
        self.assertEqual(items[0].weekday, 3)                                          # jeudi (heure de Paris)
        self.assertEqual(items[2].weekday, 4)                                          # 23:30 UTC = vendredi à Paris

    def test_week_calls_each_day(self):
        calls = []

        def answer(url):
            calls.append(url)
            return FakeResponse(WEEK if "schedule/page" in url else DAY)
        source = ak.AnikotoSource("https://anikoto.cz", FakeFetcher({}), session=FakeSession(answer))
        self.assertEqual(len(source.planning()), 8)
        self.assertEqual(calls, ["https://anikoto.cz/ajax/schedule/page?tz=0",
                                 "https://anikoto.cz/ajax/schedule/date?tz=0&time=1795996800",
                                 "https://anikoto.cz/ajax/schedule/date?tz=0&time=1796256000"])


@unittest.skipUnless(READY, "dépendances serveur absentes")
class SourceTests(unittest.TestCase):
    def setUp(self):
        ak.clear_cache()
        base = "https://anikoto.cz"
        self.fetcher = FakeFetcher({f"{base}/sitemap.xml": INDEX, f"{base}/sitemap/list-1.xml": LIST,
                                    f"{base}/sitemap/list-2.xml": "<urlset></urlset>",
                                    f"{base}/watch/fool-night-faef2": WATCH})
        self.session = FakeSession(site)
        self.source = ak.AnikotoSource(base, self.fetcher, session=self.session)

    def test_catalog(self):
        page = self.source.catalog_page(1)
        self.assertEqual((page.last_page, len(page.items)), (2, 2))
        self.assertEqual(self.source.catalog_page(2).items, [])

    def test_series_and_langs_need_one_episode_call(self):
        details = self.source.series(CatalogItem("fool-night-faef2", "x", "/watch/fool-night-faef2"))
        self.assertEqual((details.info["mal"], details.info["mal_url"]), (64459, "https://myanimelist.net/anime/64459"))
        season = details.seasons[0]
        for lang in ("vostfr", "vosten", "va", "vastfr"):
            self.assertGreater(self.source.season_lang(season, lang).episode_count, 0)
        self.assertEqual(len(self.session.calls), 1)
        url, headers = self.session.calls[0]
        self.assertEqual(url, "https://anikoto.cz/ajax/episode/list/9038?vrf=")
        self.assertEqual(headers["X-Requested-With"], "XMLHttpRequest")
        self.assertIsNone(self.source.season_lang(season, "vf"))


@unittest.skipUnless(READY, "dépendances serveur absentes")
class ResolverTests(unittest.TestCase):
    def resolver(self, answer=site):
        session = FakeSession(answer)
        return links.RESOLVERS["anikoto"]("https://anikoto.cz", proxy_url=None, session=session), session

    def link(self, key, lang):
        return {"link_key": key, "lang": lang, "season_path": "/watch/fool-night-faef2?lang=" + lang}

    def test_versions(self):
        resolver, session = self.resolver()
        self.assertEqual(resolver.resolve(self.link("IDS1#sub", "vostfr")), "https://megaplay.buzz/stream/s-2/190261/sub#subs=fr")
        self.assertEqual(resolver.resolve(self.link("IDS1#sub", "vosten")), "https://megaplay.buzz/stream/s-2/190261/sub#subs=en")
        self.assertEqual(resolver.resolve(self.link("IDS1#dub", "va")), "https://megaplay.buzz/stream/s-2/190261/dub#subs=none")
        self.assertEqual(resolver.resolve(self.link("IDS1#dub", "vastfr")), "https://megaplay.buzz/stream/s-2/190261/dub#subs=fr")
        # Vidstream-2 d'abord : un seul appel « get » par lien
        self.assertEqual([u.split("get=")[1] for u, _ in session.calls if "get=" in u], ["SUB-VS2", "SUB-VS2", "DUB-VS2", "DUB-VS2"])
        self.assertEqual(session.calls[0][1]["Referer"], "https://anikoto.cz/watch/fool-night-faef2")

    def test_errors(self):
        resolver, _ = self.resolver()
        with self.assertRaises(links.LinkError):
            resolver.resolve(self.link("IDS1#raw", "vostfr"))
        resolver, _ = self.resolver(lambda url: FakeResponse("", 429))
        with self.assertRaises(links.RateLimited):
            resolver.resolve(self.link("IDS1#sub", "vostfr"))
        resolver, _ = self.resolver(lambda url: FakeResponse("", 403))
        with self.assertRaises(links.Blocked):
            resolver.resolve(self.link("IDS1#sub", "vostfr"))


if __name__ == "__main__":
    unittest.main()
