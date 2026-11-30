"""Plan v3, étape 2 : tables des franchises, pages de site, liens et suivis (migration 017)."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from apps.server.core.db import open_server_db


class SchemaV3Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = open_server_db(Path(self.tmp.name) / "server.db")
        d = self.db
        d.execute("INSERT INTO franchises (id, title, created_at, updated_at) VALUES (1, 'Date A Live', 0, 0)")
        d.execute("INSERT INTO works (media_id, franchise_id, kind, start_date, created_at, updated_at) "
                  "VALUES (15583, 1, 'tv', '2013-04-06', 0, 0)")
        d.execute("INSERT INTO work_episodes (id, media_id, number) VALUES (1, 15583, 1)")
        d.execute("INSERT INTO site_pages (id, source_id, key, path, title, first_seen, last_seen) "
                  "VALUES (1, 1, 'date-a-live', '/catalogue/date-a-live/', 'Date A Live', 0, 0)")
        d.execute("INSERT INTO site_seasons (id, site_page_id, label, path, first_seen, last_seen) "
                  "VALUES (1, 1, 'Saison 1', '/catalogue/date-a-live/saison1', 0, 0)")
        d.execute("INSERT INTO site_langs (id, site_season_id, lang, path) "
                  "VALUES (1, 1, 'vostfr', '/catalogue/date-a-live/saison1/vostfr')")
        d.execute("INSERT INTO clients (id, token_hash, name, created_at) VALUES (1, 'h', 'c', 0)")

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_site_page_and_season_unique(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("INSERT INTO site_pages (source_id, key, path, title, first_seen, last_seen) "
                            "VALUES (1, 'date-a-live', '/x/', 'X', 0, 0)")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("INSERT INTO site_seasons (site_page_id, label, path, first_seen, last_seen) "
                            "VALUES (1, 'S1', '/catalogue/date-a-live/saison1', 0, 0)")

    def test_recognized_season_needs_a_work(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE site_seasons SET match_state = 'auto' WHERE id = 1")
        self.db.execute("UPDATE site_seasons SET match_state = 'auto', media_id = 15583 WHERE id = 1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE site_seasons SET media_id = 999 WHERE id = 1")   # œuvre inconnue

    def test_link_key_once_and_queue_once(self):
        d = self.db
        d.execute("INSERT INTO link_keys (id, site_lang_id, key, site_episode, first_seen, last_seen) "
                  "VALUES (1, 1, '42', 1, 0, 0)")
        with self.assertRaises(sqlite3.IntegrityError):
            d.execute("INSERT INTO link_keys (site_lang_id, key, site_episode, first_seen, last_seen) "
                      "VALUES (1, '42', 1, 0, 0)")
        d.execute("INSERT INTO resolve_queue (link_key_id, queued_at) VALUES (1, 0)")
        # Déjà dans la file : on attend, pas de deuxième place.
        d.execute("INSERT INTO resolve_queue (link_key_id, queued_at) VALUES (1, 5) ON CONFLICT DO NOTHING")
        self.assertEqual(d.one("SELECT COUNT(*) AS n FROM resolve_queue")["n"], 1)

    def test_player_url_unique_per_episode_and_lang(self):
        d = self.db
        insert = ("INSERT INTO player_urls (episode_id, lang, url, host, first_seen) "
                  "VALUES (1, ?, 'https://vidmoly.to/embed-a.html', 'vidmoly.to', 0)")
        d.execute(insert, ("vostfr",))
        d.execute(insert, ("vf",))
        with self.assertRaises(sqlite3.IntegrityError):
            d.execute(insert, ("vostfr",))
        self.assertEqual(d.one("SELECT score FROM player_urls WHERE lang = 'vf'")["score"], 5)
        with self.assertRaises(sqlite3.IntegrityError):
            d.execute("UPDATE player_urls SET score = 11")

    def test_removing_a_work_keeps_site_pages(self):
        d = self.db
        d.execute("UPDATE site_seasons SET match_state = 'pending', media_id = 15583 WHERE id = 1")
        d.execute("INSERT INTO link_keys (id, site_lang_id, key, site_episode, episode_id, first_seen, last_seen) "
                  "VALUES (1, 1, '42', 1, 1, 0, 0)")
        d.execute("INSERT INTO player_urls (id, episode_id, lang, url, host, first_seen) "
                  "VALUES (1, 1, 'vostfr', 'https://x/embed-a.html', 'x', 0)")
        d.execute("UPDATE link_keys SET url_id = 1")
        d.execute("INSERT INTO player_votes (url_id, client_id, vote, ts) VALUES (1, 1, 1, 0)")
        d.execute("DELETE FROM works WHERE media_id = 15583")
        self.assertIsNone(d.one("SELECT media_id FROM site_seasons")["media_id"])
        key = d.one("SELECT episode_id, url_id FROM link_keys")
        self.assertEqual((key["episode_id"], key["url_id"]), (None, None))   # le lien du site reste
        self.assertEqual(d.one("SELECT COUNT(*) AS n FROM player_votes")["n"], 0)

    def test_follow_franchise_or_work(self):
        d = self.db
        d.execute("INSERT INTO client_follows (client_id, franchise_id, lang, include_films, since) "
                  "VALUES (1, 1, 'vostfr', 1, 0)")
        d.execute("INSERT INTO client_follows (client_id, media_id, lang, since) VALUES (1, 15583, 'vostfr', 0)")
        with self.assertRaises(sqlite3.IntegrityError):   # les deux à la fois
            d.execute("INSERT INTO client_follows (client_id, franchise_id, media_id, lang, since) "
                      "VALUES (1, 1, 15583, 'vf', 0)")
        with self.assertRaises(sqlite3.IntegrityError):   # aucun des deux
            d.execute("INSERT INTO client_follows (client_id, lang, since) VALUES (1, 'vf', 0)")
        with self.assertRaises(sqlite3.IntegrityError):   # même suivi deux fois
            d.execute("INSERT INTO client_follows (client_id, franchise_id, lang, since) VALUES (1, 1, 'vostfr', 0)")
        d.execute("DELETE FROM clients WHERE id = 1")
        self.assertEqual(d.one("SELECT COUNT(*) AS n FROM client_follows")["n"], 0)

    def test_new_columns(self):
        d = self.db
        d.execute("INSERT INTO anilist_media (id, updated_at, start_date) VALUES (1, 0, '2013-04-06')")
        d.execute("INSERT INTO planning (source_id, source_key, weekday, lang, title, fetched_at, site_page_id) "
                  "VALUES (1, 'date-a-live', 0, 'vostfr', 'Date A Live', 0, 1)")
        self.assertEqual(d.one("SELECT site_page_id FROM planning")["site_page_id"], 1)


if __name__ == "__main__":
    unittest.main()
