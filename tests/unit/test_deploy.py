"""Phase 12 : sorties réseau déclarées dans l'environnement, healthcheck."""
import tempfile
import unittest
from pathlib import Path

from apps.shared.env import load_env

try:
    from apps.server.core.bootstrap import seed_network
    from apps.server.core.db import open_server_db
    READY = True
except ImportError:
    READY = False


class EnvTest(unittest.TestCase):
    def test_lists(self):
        env = load_env({"FLARESOLVERR_URLS": "http://gluetun-1:8191, http://gluetun-2:8191 http://gluetun-1:8191"})
        self.assertEqual(env.flaresolverr_urls, ("http://gluetun-1:8191", "http://gluetun-2:8191"))
        self.assertEqual(load_env({}).proxy_urls, ())


@unittest.skipUnless(READY, "dépendances absentes (lancer dans Docker)")
class SeedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = open_server_db(Path(self.tmp.name) / "server.db")

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, **values):
        return load_env({k.upper(): v for k, v in values.items()})

    def test_seed_and_spread(self):
        env = self.env(flaresolverr_urls="http://gluetun-1:8191,http://gluetun-2:8191,http://gluetun-3:8191,bad",
                       proxy_urls="http://gluetun-1:8888,http://gluetun-2:8888,http://gluetun-3:8888")
        seed_network(self.db, env)
        names = [r["name"] for r in self.db.all("SELECT name FROM egresses ORDER BY id")]
        self.assertEqual(names, ["flaresolverr-1", "flaresolverr-2", "flaresolverr-3"])   # « bad » ignorée
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM proxies")["n"], 3)
        catalog = self.db.all("SELECT egress_id FROM crawlers WHERE kind = 'catalog' ORDER BY id")
        links = self.db.all("SELECT proxy_id, egress_id FROM crawlers WHERE kind = 'links' ORDER BY id")
        self.assertTrue(catalog and all(r["egress_id"] for r in catalog))
        self.assertEqual(len({r["egress_id"] for r in catalog}), min(len(catalog), 3))    # à tour de rôle
        self.assertTrue(links and all(r["proxy_id"] for r in links))

        # Choix de l'admin : remis en direct. Un redémarrage avec les mêmes URL ne touche à rien.
        self.db.execute("UPDATE crawlers SET egress_id = NULL WHERE kind = 'catalog'")
        seed_network(self.db, env)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM egresses")["n"], 3)
        self.assertIsNone(self.db.one("SELECT egress_id FROM crawlers WHERE kind = 'catalog' LIMIT 1")["egress_id"])

    def test_nothing_declared(self):
        seed_network(self.db, self.env())
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM egresses")["n"], 0)


if __name__ == "__main__":
    unittest.main()
