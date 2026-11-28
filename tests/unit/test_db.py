import sqlite3
import tempfile
import unittest
from pathlib import Path

from apps.client.core.db import load_config, open_client_db
from apps.server.core.db import get_setting, open_server_db, set_setting


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_server_schema(self):
        db = open_server_db(self.dir / "server.db")
        self.assertEqual(db.version, len(list((Path(__file__).parents[2] / "apps/server/core/migrations").glob("*.sql"))))
        self.assertEqual(get_setting(db, "registration_mode"), "invite")
        set_setting(db, "registration_mode", "public")
        self.assertEqual(get_setting(db, "registration_mode"), "public")
        names = [r["name"] for r in db.all("SELECT name FROM sources ORDER BY name")]
        self.assertEqual(names, ["anime-sama", "franime"])
        # Réouverture : rien n'est rejoué.
        self.assertEqual(open_server_db(self.dir / "server.db").version, db.version)

    def test_link_score_bounds(self):
        db = open_server_db(self.dir / "server.db")
        db.execute("INSERT INTO series (title, title_norm, updated_at) VALUES ('A', 'a', 0)")
        db.execute("INSERT INTO seasons (series_id, number, label) VALUES (1, 1, 'Saison 1')")
        db.execute("INSERT INTO episodes (season_id, number) VALUES (1, 1)")
        db.execute("INSERT INTO source_entries (source_id, series_id, source_key, title, path) "
                   "VALUES (1, 1, 'a', 'A', '/catalogue/a/')")
        db.execute("INSERT INTO source_seasons (source_entry_id, season_id, lang, path) "
                   "VALUES (1, 1, 'vf', '/catalogue/a/saison1/vf')")
        db.execute("INSERT INTO episode_links (episode_id, source_season_id, lang, host, link_key) "
                   "VALUES (1, 1, 'vf', 'video.sibnet.ru', '42')")
        self.assertEqual(db.one("SELECT score FROM episode_links")["score"], 5)
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("UPDATE episode_links SET score = 11")
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("UPDATE episode_links SET score = -1")

    def test_client_schema_and_single_owner(self):
        db = open_client_db(self.dir / "client.db")
        version, config = load_config(db)
        self.assertEqual(version, 0)
        self.assertEqual(config["max_parallel_downloads"], 2)
        key = b"k" * 32
        insert = ("INSERT INTO members (user_id, username, sign_pk, box_pk, recovery_pk, role, added_at) "
                  "VALUES (?, ?, ?, ?, ?, 'owner', 0)")
        db.execute(insert, (1, "a", key, key, key))
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute(insert, (2, "b", key, key, key))

    def test_newer_database_is_refused(self):
        open_server_db(self.dir / "server.db").execute("INSERT INTO schema_version VALUES (99)")
        with self.assertRaises(RuntimeError):
            open_server_db(self.dir / "server.db")


if __name__ == "__main__":
    unittest.main()
