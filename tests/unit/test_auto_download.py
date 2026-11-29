"""Phase 9 (D49) : revérification à l'heure de sortie, liens suivis d'abord, mode « une fois »."""
import tempfile
import time
import unittest
from pathlib import Path

from apps.server.core.db import open_server_db

try:
    import requests  # noqa: F401
    from apps.server.core import jobs, links
    from apps.server.scheduler.catalog_crawler import (
        RELEASE_DELAY, RELEASE_EVERY, RELEASE_WINDOW, CatalogCrawlerManager, due_rechecks, release_today,
    )
    READY = True
except ImportError:
    READY = False


@unittest.skipUnless(READY, "dépendances absentes (lancer dans Docker)")
class AutoDownloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        db = self.db = open_server_db(Path(self.tmp.name) / "server.db")
        CatalogCrawlerManager(db).ensure_rows()
        db.execute("INSERT INTO anilist_media (id, title_romaji, updated_at, details_version) VALUES (1, 'A', 0, 99)")
        self.series = {}
        self.seasons = {}
        for key in ("old", "followed"):
            sid = db.execute("INSERT INTO series (title, title_norm, updated_at, anilist_id) VALUES (?, ?, 0, 1)",
                             (key, key)).lastrowid
            entry = db.execute("INSERT INTO source_entries (source_id, series_id, source_key, title, path) "
                               "VALUES (1, ?, ?, ?, ?)", (sid, key, key, f"/catalogue/{key}/")).lastrowid
            season = db.execute("INSERT INTO seasons (series_id, number, label, anilist_id, anilist_status) "
                                "VALUES (?, 1, 'Saison 1', 1, 'matched')", (sid,)).lastrowid
            ss = db.execute("INSERT INTO source_seasons (source_entry_id, season_id, lang, path) VALUES (?, ?, 'vf', ?)",
                            (entry, season, f"/catalogue/{key}/saison1/vf")).lastrowid
            self.series[key], self.seasons[key] = sid, (season, ss)
        self.client = db.execute("INSERT INTO clients (name, token_hash, created_at) VALUES ('c', x'00', 0)").lastrowid

    def add_episode(self, key, number, status="pending", created_at=0):
        season, ss = self.seasons[key]
        ep = self.db.execute("INSERT INTO episodes (season_id, number) VALUES (?, ?)", (season, number)).lastrowid
        return self.db.execute(
            "INSERT INTO episode_links (episode_id, source_season_id, lang, host, link_key, url, status, score, "
            "resolved_at, created_at) VALUES (?, ?, 'vf', 'h', ?, ?, ?, 5, ?, ?)",
            (ep, ss, f"{key}{number}", "https://x/1" if status == "ok" else None, status,
             int(time.time()) if status == "ok" else None, created_at)).lastrowid

    def test_followed_links_first(self):
        old = self.add_episode("old", 1)           # plus ancien dans la file
        followed = self.add_episode("followed", 1)
        crawler = self.db.one("SELECT id FROM crawlers WHERE kind = 'links'")["id"]
        self.assertEqual(links.claim(self.db, 1, crawler)["id"], old)
        links.release(self.db, old)
        jobs.set_subscriptions(self.db, self.client, [{"series_id": self.series["followed"], "season_id": None,
                                                       "lang": "vf", "mode": "auto"}])
        self.assertEqual(links.claim(self.db, 1, crawler)["id"], followed)

    def test_once_mode_ignores_new_episodes(self):
        self.add_episode("followed", 1, status="ok", created_at=int(time.time()) - 100)
        jobs.set_subscriptions(self.db, self.client, [{"series_id": self.series["followed"], "season_id": None,
                                                       "lang": "vf", "mode": "once"}])
        since = self.db.one("SELECT since FROM client_subscriptions")["since"]
        self.add_episode("followed", 2, status="ok", created_at=since + 3600)     # sorti après l'ajout
        numbers = lambda: [j["episode"]["episode_number"] for j in jobs.jobs_for_client(self.db, self.client)]
        self.assertEqual(numbers(), [1])
        # Le client renvoie sa liste (reconnexion) : la date d'ajout ne bouge pas.
        jobs.set_subscriptions(self.db, self.client, [{"series_id": self.series["followed"], "season_id": None,
                                                       "lang": "vf", "mode": "once"}])
        self.assertEqual(self.db.one("SELECT since FROM client_subscriptions")["since"], since)
        self.assertEqual(numbers(), [1])
        # Passé en « suivre » : le nouvel épisode part aussi.
        jobs.set_subscriptions(self.db, self.client, [{"series_id": self.series["followed"], "season_id": None,
                                                       "lang": "vf", "mode": "auto"}])
        self.assertEqual(numbers(), [1, 2])

    def test_recheck_after_release_time(self):
        now = time.time()
        release = int(now) - 7 * 86400 - RELEASE_DELAY - 60     # même heure la semaine dernière, sortie il y a ~1 min
        weekday = time.localtime(now).tm_wday
        self.db.execute("INSERT INTO planning (source_id, source_key, weekday, lang, title, release_ts, fetched_at) "
                        "VALUES (1, 'followed', ?, 'vf', 'F', ?, 0)", (weekday, release))
        self.db.execute("INSERT INTO planning (source_id, source_key, weekday, lang, title, release_ts, fetched_at) "
                        "VALUES (1, 'later', ?, 'vf', 'L', ?, 0)", (weekday, int(now) - 7 * 86400 + 3600))
        last = {}
        self.assertEqual(due_rechecks(self.db, 1, now, last), ["followed"])
        last["followed"] = now
        self.assertEqual(due_rechecks(self.db, 1, now + 60, last), [])                     # pas avant 15 min
        self.assertEqual(due_rechecks(self.db, 1, now + RELEASE_EVERY, last), ["followed"])
        start = release_today(release, now) + RELEASE_DELAY
        self.assertNotIn("followed", due_rechecks(self.db, 1, start + RELEASE_WINDOW + 1, {}))   # fenêtre finie
        self.assertIn("later", due_rechecks(self.db, 1, now + 3600 + RELEASE_DELAY, {}))         # le suivant, à son heure


if __name__ == "__main__":
    unittest.main()
