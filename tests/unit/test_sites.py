"""Plan v3, étape 4 : pages de site, liens et file de résolution (§ 4 bis)."""
import tempfile
import unittest
from pathlib import Path

from apps.server.core import resolve, sites
from apps.server.core.db import open_server_db
from apps.server.scrapers.base import EpisodeLinkRef, SeasonLangPage, SeasonRef, SeriesDetails

NOW = 1_800_000_000
VIDMOLY = "vidmoly.to"


def details(key="date-a-live"):
    return SeriesDetails(key=key, title="Date A Live", path=f"/catalogue/{key}/", seasons=[])


def season(path="/catalogue/date-a-live/saison1", number=1):
    return SeasonRef(label=f"Saison {number}", path=path, lang="vostfr", number=number)


def lang_page(episodes, lang="vostfr", path="/catalogue/date-a-live/saison1/vostfr"):
    """episodes = [[("clé", "hôte"), …] par épisode]"""
    return SeasonLangPage(lang=lang, path=path, available_langs=[lang], jeton="j",
                          episodes=[[EpisodeLinkRef(link_key=k, host=h) for k, h in refs] for refs in episodes])


class SitesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = open_server_db(Path(self.tmp.name) / "server.db")
        self.page_id = sites.store_page(self.db, 1, details(), NOW)
        self.season_id = sites.store_season(self.db, self.page_id, season(), NOW)

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def recognize(self, media_id=15583, offset=0):
        d = self.db
        d.execute("INSERT OR IGNORE INTO franchises (id, title, created_at, updated_at) VALUES (1, 'DAL', 0, 0)")
        d.execute("INSERT OR IGNORE INTO works (media_id, franchise_id, kind, created_at, updated_at) "
                  "VALUES (?, 1, 'tv', 0, 0)", (media_id,))
        d.execute("UPDATE site_seasons SET media_id = ?, match_state = 'auto', episode_offset = ? WHERE id = ?",
                  (media_id, offset, self.season_id))
        sites.rebind_season(d, self.season_id, NOW)

    def queue(self):
        return [r["key"] for r in self.db.all(
            "SELECT lk.key FROM resolve_queue q JOIN link_keys lk ON lk.id = q.link_key_id "
            "ORDER BY q.first_time DESC, q.queued_at, q.link_key_id")]

    def resolve_all(self, urls):
        """Résout toute la file avec `urls[clé]`."""
        results = []
        while (link := resolve.claim(self.db, 1, crawler_id=1, now=NOW)) is not None:
            results.append(resolve.mark_ok(self.db, link["id"], urls[link["link_key"]], now=NOW))
        return results

    # --- Pages : jamais supprimées, reconnaissance gardée ----------------------------------------

    def test_page_and_season_kept_with_their_work(self):
        self.recognize()
        again = sites.store_page(self.db, 1, details(), NOW + 10)
        self.assertEqual(again, self.page_id)
        self.assertEqual(sites.store_season(self.db, again, season(), NOW + 10), self.season_id)
        row = self.db.one("SELECT media_id, match_state, last_seen FROM site_seasons WHERE id = ?", (self.season_id,))
        self.assertEqual((row["media_id"], row["match_state"], row["last_seen"]), (15583, "auto", NOW + 10))

    def test_planning_points_to_the_page(self):
        self.db.execute("INSERT INTO planning (source_id, source_key, weekday, lang, title, fetched_at) "
                        "VALUES (1, 'date-a-live', 0, 'vostfr', 'DAL', 0)")
        sites.store_page(self.db, 1, details(), NOW)
        self.assertEqual(self.db.one("SELECT site_page_id FROM planning")["site_page_id"], self.page_id)

    # --- File : une place par lien, nouveaux d'abord -----------------------------------------------

    def test_link_already_in_queue_waits(self):
        page = lang_page([[("a", VIDMOLY)], [("b", VIDMOLY)]])
        first = sites.store_lang(self.db, self.season_id, page, NOW)
        self.assertEqual((first["new"], first["queued"]), (2, 2))
        second = sites.store_lang(self.db, self.season_id, page, NOW + 5)   # nouveau scan, rien de résolu
        self.assertEqual((second["new"], second["queued"]), (0, 0))
        self.assertEqual(self.queue(), ["a", "b"])

    def test_new_links_before_rechecks(self):
        sites.store_lang(self.db, self.season_id, lang_page([[("a", VIDMOLY)]]), NOW)
        self.resolve_all({"a": "https://vidmoly.to/embed-a.html"})
        # Nouveau scan : « a » revient pour être revérifié, « b » (nouvel épisode) passe devant.
        sites.store_lang(self.db, self.season_id, lang_page([[("a", VIDMOLY)], [("b", VIDMOLY)]]), NOW + 5)
        self.assertEqual(self.queue(), ["b", "a"])

    def test_unreadable_player_kept_not_queued(self):
        sites.store_lang(self.db, self.season_id, lang_page([[("a", VIDMOLY), ("d", "doodstream")]]), NOW)
        self.assertEqual(self.queue(), ["a"])
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM link_keys")["n"], 2)
        self.assertEqual(sites.unreadable_hosts(self.db), [{"host": "doodstream", "links": 1}])

    # --- URL : on ajoute, on ne supprime jamais ----------------------------------------------------

    def test_same_url_keeps_its_score_new_url_is_added(self):
        self.recognize()
        sites.store_lang(self.db, self.season_id, lang_page([[("a", VIDMOLY)]]), NOW)
        self.assertEqual(self.resolve_all({"a": "https://vidmoly.to/embed-1.html"}), ["new"])
        self.db.execute("UPDATE player_urls SET score = 8")
        # Revérification : même URL -> rien ne change.
        sites.store_lang(self.db, self.season_id, lang_page([[("a", VIDMOLY)]]), NOW + 5)
        self.assertEqual(self.resolve_all({"a": "https://vidmoly.to/embed-1.html"}), ["same"])
        self.assertEqual(self.db.one("SELECT score FROM player_urls")["score"], 8)
        # Le site a changé l'URL derrière le même lien : la nouvelle est ajoutée, l'ancienne gardée.
        sites.store_lang(self.db, self.season_id, lang_page([[("a", VIDMOLY)]]), NOW + 10)
        self.assertEqual(self.resolve_all({"a": "https://vidmoly.to/embed-2.html"}), ["new"])
        urls = {r["url"]: r["score"] for r in self.db.all("SELECT url, score FROM player_urls")}
        self.assertEqual(urls, {"https://vidmoly.to/embed-1.html": 8, "https://vidmoly.to/embed-2.html": 5})

    def test_same_url_from_two_links_is_one_row(self):
        self.recognize()
        sites.store_lang(self.db, self.season_id, lang_page([[("a", VIDMOLY), ("b", VIDMOLY)]]), NOW)
        self.resolve_all({"a": "https://vidmoly.to/embed-1.html", "b": "https://vidmoly.to/embed-1.html"})
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM player_urls")["n"], 1)
        self.assertEqual(self.db.one("SELECT COUNT(DISTINCT url_id) AS n FROM link_keys")["n"], 1)

    def test_link_gone_from_site_still_sent(self):
        self.recognize()
        sites.store_lang(self.db, self.season_id, lang_page([[("a", VIDMOLY), ("b", VIDMOLY)]]), NOW)
        self.resolve_all({"a": "https://vidmoly.to/embed-a.html", "b": "https://vidmoly.to/embed-b.html"})
        self.db.execute("UPDATE player_urls SET score = 7 WHERE url LIKE '%embed-b%'")
        stats = sites.store_lang(self.db, self.season_id, lang_page([[("a", VIDMOLY)]]), NOW + 5)
        self.assertEqual(stats["gone"], 1)
        self.assertEqual(self.queue(), ["a"])                              # « b » n'est plus revérifié
        episode = self.db.one("SELECT id FROM work_episodes")["id"]
        sent = sites.urls_for_episode(self.db, episode, "vostfr")
        self.assertEqual([(r["url"][-12:], r["on_site"]) for r in sent],
                         [("embed-b.html", 0), ("embed-a.html", 1)])        # toujours envoyée (note 7)
        # Ce sont les clients qui la désactivent : note 0 -> plus envoyée.
        self.db.execute("UPDATE player_urls SET score = 0 WHERE url LIKE '%embed-b%'")
        self.assertEqual(len(sites.urls_for_episode(self.db, episode, "vostfr")), 1)
        # Le lien revient sur le site : il retourne dans la file avec sa note d'avant.
        sites.store_lang(self.db, self.season_id, lang_page([[("a", VIDMOLY), ("b", VIDMOLY)]]), NOW + 9)
        self.assertEqual(self.db.one("SELECT on_site FROM link_keys WHERE key = 'b'")["on_site"], 1)
        self.assertIn("b", self.queue())

    def test_dead_player_not_sent(self):
        self.recognize()
        sites.store_lang(self.db, self.season_id, lang_page([[("a", VIDMOLY)]]), NOW)
        self.resolve_all({"a": "https://autre-lecteur.com/e/1"})          # mp4mdl ne sait pas le lire
        self.assertEqual(self.db.one("SELECT status FROM player_urls")["status"], "dead")
        episode = self.db.one("SELECT id FROM work_episodes")["id"]
        self.assertEqual(sites.urls_for_episode(self.db, episode, "vostfr"), [])

    # --- Saison pas encore reconnue ----------------------------------------------------------------

    def test_links_wait_for_recognition_then_join(self):
        sites.store_lang(self.db, self.season_id, lang_page([[("a", VIDMOLY)], [("b", VIDMOLY)]]), NOW)
        self.assertEqual(self.resolve_all({"a": "https://vidmoly.to/embed-a.html",
                                           "b": "https://vidmoly.to/embed-b.html"}), ["waiting", "waiting"])
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM player_urls")["n"], 0)
        # Le site a un épisode en trop au début : épisode 2 du site = épisode 1 de l'œuvre (décalage -1).
        self.recognize(media_id=19163, offset=-1)
        rows = self.db.all("SELECT we.number, pu.url FROM player_urls pu JOIN work_episodes we ON we.id = pu.episode_id")
        self.assertEqual([(r["number"], r["url"][-12:]) for r in rows], [(1, "embed-b.html")])

    def test_episode_map_overrides(self):
        self.recognize()
        self.db.execute("INSERT INTO works (media_id, franchise_id, kind, created_at, updated_at) "
                        "VALUES (20741, 1, 'film', 0, 0)")
        self.db.execute("INSERT INTO episode_map VALUES (?, 2, 20741, 1)", (self.season_id,))
        sites.rebind_season(self.db, self.season_id, NOW)
        sites.store_lang(self.db, self.season_id, lang_page([[("a", VIDMOLY)], [("b", VIDMOLY)]]), NOW)
        self.resolve_all({"a": "https://vidmoly.to/embed-a.html", "b": "https://vidmoly.to/embed-b.html"})
        rows = {r["url"][-12:]: (r["media_id"], r["number"]) for r in self.db.all(
            "SELECT pu.url, we.media_id, we.number FROM player_urls pu JOIN work_episodes we ON we.id = pu.episode_id")}
        self.assertEqual(rows, {"embed-a.html": (15583, 1), "embed-b.html": (20741, 1)})

    def test_franime_ghost_season_removed(self):
        """Une ancienne saison sans marqueur (?s=3), vide, disparaît quand la saison ?s=3&k=ova est rangée."""
        ghost = sites.store_season(self.db, self.page_id, season(path="/anime/x?s=3", number=3), NOW)
        kept = sites.store_season(self.db, self.page_id, season(path="/anime/y?s=3", number=3), NOW)   # autre chemin
        sites.store_season(self.db, self.page_id, season(path="/anime/x?s=3&k=ova", number=3), NOW)
        ids = {r["id"] for r in self.db.all("SELECT id FROM site_seasons")}
        self.assertNotIn(ghost, ids)
        self.assertIn(kept, ids)

    def test_failures_leave_the_queue(self):
        sites.store_lang(self.db, self.season_id, lang_page([[("a", VIDMOLY)]]), NOW)
        key = self.db.one("SELECT id FROM link_keys")["id"]
        for _ in range(resolve.MAX_ATTEMPTS - 1):
            self.assertEqual(resolve.mark_failed(self.db, key, "x", now=NOW), "retry")
        self.assertEqual(resolve.mark_failed(self.db, key, "x", now=NOW), "dropped")
        self.assertEqual(self.queue(), [])
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM link_keys")["n"], 1)   # le lien reste


if __name__ == "__main__":
    unittest.main()
