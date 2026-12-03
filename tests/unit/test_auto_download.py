"""Phase 9 (D49) puis plan v3 : revérification à l'heure de sortie, liens suivis d'abord, mode
« une fois », suivi d'une franchise (saisons TV + cases films / OAV) ou d'une seule œuvre."""
import tempfile
import time
import unittest
from pathlib import Path

from apps.server.core.db import open_server_db

try:
    import requests  # noqa: F401
    from apps.server.core import jobs, resolve, sites
    from apps.server.scheduler.catalog_crawler import (
        RELEASE_DELAY, RELEASE_EVERY, RELEASE_WINDOW, CatalogCrawlerManager, due_rechecks, release_today,
    )
    READY = True
except ImportError:
    READY = False

# Deux franchises : « old » (œuvre 1) et « followed » (saison 2, film 3, OAV 4).
WORKS = {"old": [(1, "tv")], "followed": [(2, "tv"), (3, "film"), (4, "ova")]}


@unittest.skipUnless(READY, "dépendances absentes (lancer dans Docker)")
class AutoDownloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        db = self.db = open_server_db(Path(self.tmp.name) / "server.db")
        CatalogCrawlerManager(db).ensure_rows()
        self.franchise, self.langs = {}, {}
        for key, works in WORKS.items():
            fid = db.execute("INSERT INTO franchises (title, created_at, updated_at) VALUES (?, 0, 0)", (key,)).lastrowid
            self.franchise[key] = fid
            page = db.execute("INSERT INTO site_pages (source_id, key, path, title, franchise_id, first_seen, last_seen) "
                              "VALUES (1, ?, ?, ?, ?, 0, 0)", (key, f"/catalogue/{key}/", key, fid)).lastrowid
            for media_id, kind in works:
                db.execute("INSERT INTO anilist_media (id, title_romaji, updated_at, details_version) VALUES (?, ?, 0, 99)",
                           (media_id, f"{key} {kind}"))
                db.execute("INSERT INTO works (media_id, franchise_id, kind, start_date, created_at, updated_at) "
                           "VALUES (?, ?, ?, ?, 0, 0)", (media_id, fid, kind, f"2020-0{media_id}"))
                season = db.execute(
                    "INSERT INTO site_seasons (site_page_id, label, path, kind, media_id, match_state, first_seen, last_seen) "
                    "VALUES (?, ?, ?, ?, ?, 'auto', 0, 0)", (page, kind, f"/catalogue/{key}/{kind}", kind, media_id)).lastrowid
                self.langs[media_id] = db.execute(
                    "INSERT INTO site_langs (site_season_id, lang, path) VALUES (?, 'vf', ?)",
                    (season, f"/catalogue/{key}/{kind}/vf")).lastrowid
        self.client = db.execute("INSERT INTO clients (name, token_hash, created_at) VALUES ('c', x'00', 0)").lastrowid

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def add_episode(self, media_id, number, resolved=False, first_seen=0):
        """Un lien du site pour l'épisode `number`, résolu (URL envoyable) ou dans la file."""
        db = self.db
        key = db.execute("INSERT INTO link_keys (site_lang_id, key, site_episode, host, first_seen, last_seen) "
                         "VALUES (?, ?, ?, 'video.sibnet.ru', 0, 0)",
                         (self.langs[media_id], f"{media_id}-{number}", number)).lastrowid
        db.execute("UPDATE link_keys SET episode_id = ? WHERE id = ?",
                   (sites.episode_for(db, db.one("SELECT site_season_id FROM site_langs WHERE id = ?",
                                                 (self.langs[media_id],))["site_season_id"], number), key))
        if resolved:
            resolve.mark_ok(db, key, f"https://video.sibnet.ru/shell.php?videoid={media_id}{number}", now=first_seen)
        else:
            db.execute("INSERT INTO resolve_queue (link_key_id, queued_at) VALUES (?, ?)", (key, key))
        return key

    def follow(self, **item):
        jobs.set_subscriptions(self.db, self.client, [{"franchise_id": self.franchise["followed"], "media_id": None,
                                                       "lang": "vf", "mode": "auto", **item}])

    def sent(self):
        return [(j["episode"]["media_id"], j["episode"]["episode_number"]) for j in jobs.jobs_for_client(self.db, self.client)]

    def test_followed_links_first(self):
        old = self.add_episode(1, 1)              # plus ancien dans la file
        followed = self.add_episode(2, 1)
        crawler = self.db.one("SELECT c.id FROM crawlers c JOIN sources s ON s.id = c.source_id WHERE c.kind = 'links' AND s.name = 'anime-sama'")["id"]
        self.assertEqual(resolve.claim(self.db, 1, crawler)["id"], old)
        resolve.release(self.db, old)
        self.follow()
        self.assertEqual(resolve.claim(self.db, 1, crawler)["id"], followed)

    def test_once_mode_ignores_new_episodes(self):
        self.add_episode(2, 1, resolved=True, first_seen=int(time.time()) - 100)
        self.follow(mode="once")
        since = self.db.one("SELECT since FROM client_follows")["since"]
        self.add_episode(2, 2, resolved=True, first_seen=since + 3600)        # sorti après l'ajout
        self.assertEqual(self.sent(), [(2, 1)])
        # Le client renvoie sa liste (reconnexion) : la date d'ajout ne bouge pas.
        self.follow(mode="once")
        self.assertEqual(self.db.one("SELECT since FROM client_follows")["since"], since)
        self.assertEqual(self.sent(), [(2, 1)])
        # Passé en « suivre » : le nouvel épisode part aussi.
        self.follow(mode="auto")
        self.assertEqual(self.sent(), [(2, 1), (2, 2)])

    def test_franchise_follow_with_films_and_ova(self):
        for media_id in (2, 3, 4):
            self.add_episode(media_id, 1, resolved=True)
        self.follow()                                                          # saisons TV seulement
        self.assertEqual(self.sent(), [(2, 1)])
        self.follow(include_films=True)
        self.assertEqual(self.sent(), [(2, 1), (3, 1)])
        self.follow(include_films=True, include_ova=True)
        self.assertEqual(sorted(self.sent()), [(2, 1), (3, 1), (4, 1)])
        # Une seule œuvre (le film) : seulement elle.
        jobs.set_subscriptions(self.db, self.client, [{"franchise_id": self.franchise["followed"], "media_id": 3,
                                                       "lang": "vf", "mode": "auto"}])
        self.assertEqual(self.sent(), [(3, 1)])
        payload = jobs.jobs_for_client(self.db, self.client)[0]["episode"]
        self.assertEqual((payload["series_title"], payload["season_kind"], payload["season_label"]),
                         ("followed", "film", "Film 1"))
        # Une nouvelle saison TV qui arrive dans la franchise est suivie toute seule.
        self.follow()
        self.db.execute("INSERT INTO anilist_media (id, title_romaji, updated_at, details_version) VALUES (5, 's2', 0, 99)")
        self.db.execute("INSERT INTO works (media_id, franchise_id, kind, start_date, created_at, updated_at) "
                        "VALUES (5, ?, 'tv', '2021-01', 0, 0)", (self.franchise["followed"],))
        page = self.db.one("SELECT id FROM site_pages WHERE key = 'followed'")["id"]
        season = self.db.execute("INSERT INTO site_seasons (site_page_id, label, path, media_id, match_state, "
                                 "first_seen, last_seen) VALUES (?, 'S2', '/s2', 5, 'auto', 0, 0)", (page,)).lastrowid
        self.langs[5] = self.db.execute("INSERT INTO site_langs (site_season_id, lang, path) VALUES (?, 'vf', '/s2/vf')",
                                        (season,)).lastrowid
        self.add_episode(5, 1, resolved=True)
        self.assertEqual(self.sent(), [(2, 1), (5, 1)])
        self.assertEqual([j["episode"]["season_number"] for j in jobs.jobs_for_client(self.db, self.client)], [1, 2])

    def test_votes_only_count_dead_links(self):
        self.add_episode(2, 1, resolved=True)
        url = self.db.one("SELECT id, score FROM player_urls")
        self.assertIsNone(jobs.record_link_result(self.db, self.client, url["id"], False, "network"))   # passager
        self.assertIsNone(jobs.record_link_result(self.db, self.client, url["id"], False, "blocked"))
        self.assertEqual(jobs.record_link_result(self.db, self.client, url["id"], False, "not_found"), url["score"] - 1)
        self.assertEqual(jobs.record_link_result(self.db, self.client, url["id"], True), url["score"] + 1)   # vote remplacé

    def test_recheck_after_release_time(self):
        today = time.localtime()
        now = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 12, 0, 0, 0, 0, -1))   # midi : pas de minuit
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
