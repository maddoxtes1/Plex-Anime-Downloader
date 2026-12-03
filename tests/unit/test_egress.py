"""Sorties réseau (D15) : validation, pause/bascule, test de sortie, pages admin."""
import os
import tempfile
import time
import unittest
from pathlib import Path

from apps.server.core import egress as eg
from apps.server.core.db import open_server_db
from apps.shared.env import load_env

try:
    import nacl  # noqa: F401
    from apps.server.app import create_app
    from tests.unit.test_auth import HEADERS, HOST, make_identity
    READY = True
except ImportError:
    READY = False


class FakeClient:
    """Remplace FlaresolverrClient : pas de réseau dans les tests."""
    healthy = True
    body = '<html><body><pre>{"ip":"185.1.2.3"}</pre></body></html>'

    def __init__(self, base_url):
        self.base_url = base_url

    def health(self):
        return self.healthy

    def get(self, url, timeout_ms=None):
        return eg.FlaresolverrResponse(200, url, self.body, [], "UA")


class EgressUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = open_server_db(Path(self.tmp.name) / "server.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_normalize_url(self):
        self.assertEqual(eg.normalize_url("http://gluetun-1:8191/"), "http://gluetun-1:8191")
        self.assertEqual(eg.normalize_url("http://flaresolverr:8191/v1"), "http://flaresolverr:8191")
        for bad in ("ftp://x", "gluetun:8191", "http://u:p@h:1", "http://h:1/autre", "http://h?x=1", "", None):
            with self.subTest(bad=bad):
                with self.assertRaises(eg.EgressError):
                    eg.normalize_url(bad)

    def test_add_duplicate_and_delete(self):
        egress_id = eg.add_egress(self.db, "vpn-1", "http://gluetun-1:8191")
        with self.assertRaises(eg.EgressError):
            eg.add_egress(self.db, "vpn-1", "http://autre:8191")
        with self.assertRaises(eg.EgressError):
            eg.add_egress(self.db, "vpn-2", "http://gluetun-1:8191/")
        # Un crawler de liens rattaché : la suppression ne doit pas bloquer.
        self.db.execute("INSERT INTO crawlers (source_id, kind, egress_id) VALUES (1, 'links', ?)", (egress_id,))
        eg.delete_egress(self.db, egress_id)
        self.assertIsNone(self.db.one("SELECT egress_id FROM crawlers")["egress_id"])

    def test_session_created_once_and_recreated_when_lost(self):
        class Solver:
            base_url = "http://solver-test:8191"

            def __init__(self):
                self.created, self.lose = [], 0

            def create_session(self, name):
                self.created.append(name)

            def get(self, url, session=None, session_ttl_minutes=None):
                if self.lose:
                    self.lose -= 1
                    raise eg.EgressError("egress.solver_error", "This session does not exist.")
                return eg.FlaresolverrResponse(200, url, "ok", [], "")
        solver = Solver()
        eg.get_in_session(solver, "https://a", "s1")
        eg.get_in_session(solver, "https://b", "s1")
        self.assertEqual(solver.created, ["s1"])
        solver.lose = 1
        self.assertEqual(eg.get_in_session(solver, "https://c", "s1").body, "ok")
        self.assertEqual(solver.created, ["s1", "s1"])
        solver.lose = 5
        with self.assertRaises(eg.EgressError):
            eg.get_in_session(solver, "https://d", "s1")

    def test_ban_is_counted_never_paused(self):
        a = eg.add_egress(self.db, "a", "http://a:8191")
        b = eg.add_egress(self.db, "b", "http://b:8191")
        eg.record_ok(self.db, a, "1.1.1.1")
        eg.record_ok(self.db, b, "2.2.2.2")
        self.assertEqual([r["id"] for r in eg.usable_egresses(self.db)], [a, b])
        eg.record_failure(self.db, a, banned=True)
        eg.record_failure(self.db, a, banned=True)
        self.assertEqual([r["id"] for r in eg.usable_egresses(self.db)], [a, b])     # toujours réessayée
        row = self.db.one("SELECT status, fail_count, fail_streak, last_fail_at FROM egresses WHERE id = ?", (a,))
        self.assertEqual((row["status"], row["fail_count"], row["fail_streak"]), ("ok", 2, 2))
        self.assertIsNotNone(row["last_fail_at"])
        eg.record_ok(self.db, a, "1.1.1.1")                       # le compteur total reste
        row = self.db.one("SELECT fail_count, fail_streak FROM egresses WHERE id = ?", (a,))
        self.assertEqual((row["fail_count"], row["fail_streak"]), (2, 0))
        eg.record_failure(self.db, b)                             # ne répond plus : hors ligne
        self.assertEqual([r["id"] for r in eg.usable_egresses(self.db)], [a])

    def test_check_egress(self):
        egress_id = eg.add_egress(self.db, "a", "http://a:8191")
        row = self.db.one("SELECT * FROM egresses WHERE id = ?", (egress_id,))
        result = eg.check_egress(self.db, row, client_factory=FakeClient)
        self.assertEqual(result, {"ok": True, "status": "ok", "ip": "185.1.2.3"})
        FakeClient.healthy = False
        try:
            row = self.db.one("SELECT * FROM egresses WHERE id = ?", (egress_id,))
            self.assertEqual(eg.check_egress(self.db, row, client_factory=FakeClient)["status"], "offline")
        finally:
            FakeClient.healthy = True
        self.assertEqual(self.db.one("SELECT last_ip FROM egresses")["last_ip"], "185.1.2.3")

    def test_proxies(self):
        from apps.server.core import proxies as px
        for bad in ("", "192.168.3.4:8888", "http://gluetun", "socks5://g:1080", "http://g:8888/x"):
            with self.subTest(bad=bad), self.assertRaises(eg.EgressError):
                px.normalize_proxy(bad)
        proxy_id = px.add_proxy(self.db, "g1", "http://192.168.3.4:8888/")
        with self.assertRaises(eg.EgressError):
            px.add_proxy(self.db, "g2", "http://192.168.3.4:8888")
        row = self.db.one("SELECT * FROM proxies WHERE id = ?", (proxy_id,))
        self.assertEqual(row["url"], "http://192.168.3.4:8888")
        self.assertEqual(px.check_proxy(self.db, row, ip_lookup=lambda u, c: "5.1.2.3"),
                         {"ok": True, "status": "ok", "ip": "5.1.2.3"})
        self.assertTrue(px.is_usable(self.db, proxy_id))
        row = self.db.one("SELECT * FROM proxies WHERE id = ?", (proxy_id,))
        self.assertEqual(px.check_proxy(self.db, row, ip_lookup=lambda u, c: None)["status"], "offline")
        self.assertFalse(px.is_usable(self.db, proxy_id))
        self.db.execute("INSERT INTO crawlers (source_id, kind, proxy_id) VALUES (1, 'links', ?)", (proxy_id,))
        px.delete_proxy(self.db, proxy_id)
        self.assertIsNone(self.db.one("SELECT proxy_id FROM crawlers WHERE proxy_id IS NOT NULL"))

    def test_extract_ip(self):
        self.assertEqual(eg.extract_ip('<pre>{"ip":"9.9.9.9"}</pre>'), "9.9.9.9")
        self.assertEqual(eg.extract_ip("ton ip est 8.8.4.4 !"), "8.8.4.4")
        self.assertIsNone(eg.extract_ip("rien"))


@unittest.skipUnless(READY, "PyNaCl / Flask absents (lancer dans Docker)")
class AdminPagesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        env = load_env({"MODE": "server", "DATA_DIR": self.tmp.name, "ADMIN_SETUP_CODE": "TEST-CODE-0000"})
        self.app = create_app(env, start_local_client=False)
        self.app.config["FLARESOLVERR_CLIENT"] = FakeClient
        self.http = self.app.test_client()
        _, body = make_identity("admin1")
        body["setup_code"] = "TEST-CODE-0000"
        self.assertEqual(self.http.post("/api/v1/auth/setup", json=body, headers=HEADERS,
                                        base_url=f"http://{HOST}").status_code, 201)
        self.http.post("/welcome", headers=HEADERS, base_url=f"http://{HOST}")

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, url, data):
        return self.http.post(url, data=data, headers={**HEADERS, "HX-Request": "true"}, base_url=f"http://{HOST}")

    def test_pages_and_banner(self):
        for url in ("/admin/", "/admin/egresses", "/admin/settings", "/admin/players", "/admin/planning",
                    "/admin/users", "/admin/logs", "/admin/logs?level=all&q=x", "/admin/crawlers", "/admin/links"):
            self.assertEqual(self.http.get(url).status_code, 200, url)
        overview = self.http.get("/admin/").get_data(as_text=True)
        self.assertIn("les scrapers sont en pause", overview)
        self.assertIn("Flaresolverr", overview)                         # santé du serveur
        self.assertIn("animes visibles", overview)                     # chiffres clés

    def test_add_test_delete(self):
        html = self.post("/admin/egresses", {"name": "vpn-1", "url": "http://gluetun-1:8191"}).get_data(as_text=True)
        self.assertIn("vpn-1", html)
        self.assertIn('hx-swap-oob="true"', html)
        html = self.post("/admin/egresses", {"name": "x", "url": "pas une url"}).get_data(as_text=True)
        self.assertIn("URL invalide", html)
        self.assertIn('value="pas une url"', html)  # la saisie est gardée
        egress_id = self.app.config["DB"].one("SELECT id FROM egresses")["id"]
        html = self.post(f"/admin/egresses/{egress_id}/test", {}).get_data(as_text=True)
        self.assertIn("185.1.2.3", html)
        self.assertNotIn("les scrapers sont en pause", self.http.get("/admin/").get_data(as_text=True))
        self.post(f"/admin/egresses/{egress_id}/delete", {})
        self.assertIsNone(self.app.config["DB"].one("SELECT id FROM egresses"))

    def test_proxy_pages(self):
        self.app.config["PROXY_IP_LOOKUP"] = lambda url, check: "5.181.233.70"
        html = self.post("/admin/proxies", {"name": "gluetun-1", "url": "http://192.168.3.4:8888"}).get_data(as_text=True)
        self.assertIn("gluetun-1", html)
        self.assertIn("URL invalide", self.post("/admin/proxies", {"name": "x", "url": "8888"}).get_data(as_text=True))
        db = self.app.config["DB"]
        proxy_id = db.one("SELECT id FROM proxies")["id"]
        self.assertIn("5.181.233.70", self.post(f"/admin/proxies/{proxy_id}/test", {}).get_data(as_text=True))
        self.assertIn("Proxys HTTP", self.http.get("/admin/egresses").get_data(as_text=True))
        links = db.one("SELECT c.id FROM crawlers c JOIN sources s ON s.id = c.source_id WHERE c.kind = 'links' AND s.name = 'anime-sama'")
        if links:
            self.post(f"/admin/crawlers/{links['id']}", {"proxy_id": str(proxy_id), "delay_ms": "1500", "enabled": "1"})
            self.assertEqual(db.one("SELECT proxy_id FROM crawlers WHERE id = ?", (links["id"],))["proxy_id"], proxy_id)
            self.assertIn("proxy gluetun-1", self.http.get("/admin/crawlers").get_data(as_text=True))
        self.post(f"/admin/proxies/{proxy_id}/delete", {})
        self.assertIsNone(db.one("SELECT id FROM proxies"))

    def test_ram_warning(self):
        for i in range(4):
            self.post("/admin/egresses", {"name": f"vpn-{i}", "url": f"http://g{i}:8191"})
        html = self.http.get("/admin/egresses/list").get_data(as_text=True)
        self.assertIn("1600 Mo", html)
        self.assertIn("plus de 3 sorties", html)

    def test_settings(self):
        response = self.post("/admin/settings", {"server_name": "Serveur de Max", "registration_mode": "public",
                                                  "unclaimed_client_ttl_days": "14", "ram_warning_threshold": "5"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.http.get("/api/v1/info").get_json()["registration_mode"], "public")
        response = self.post("/admin/settings", {"server_name": "", "registration_mode": "nope",
                                                  "unclaimed_client_ttl_days": "0", "ram_warning_threshold": "x"})
        self.assertEqual(response.status_code, 400)

    def test_non_admin_and_cross_origin(self):
        response = self.http.post("/admin/egresses", data={"name": "a", "url": "http://a:1"},
                                  headers={"Origin": "https://evil.example"}, base_url=f"http://{HOST}")
        self.assertEqual(response.status_code, 403)
        self.app.config["DB"].execute("UPDATE users SET is_server_admin = 0")
        self.assertEqual(self.http.get("/admin/").status_code, 403)


if __name__ == "__main__":
    unittest.main()
