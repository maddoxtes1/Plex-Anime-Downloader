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
        tables = {r["name"] for r in db.all("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertFalse(tables & {"series", "seasons", "episodes", "episode_links", "source_entries"})   # plan v3
        self.assertEqual(names, ["anikoto", "anime-sama", "franime", "nakanime"])
        # Réouverture : rien n'est rejoué.
        self.assertEqual(open_server_db(self.dir / "server.db").version, db.version)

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
