"""Lien fixe du mode public (D41)."""
import tempfile
import unittest
from pathlib import Path

from apps.server.core import clients
from apps.server.core.db import open_server_db, set_setting
from apps.shared.env import load_env

try:
    import nacl  # noqa: F401
    from apps.server.app import create_app
    from tests.unit.test_auth import HEADERS, HOST, make_identity
    WEB = True
except ImportError:
    WEB = False


class PublicLinkTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = open_server_db(Path(self.tmp.name) / "server.db")

    def tearDown(self):
        self.tmp.cleanup()

    def pair(self, code):
        return clients.pair(self.db, code, "c", "linux", "2")

    def test_public_code_is_reusable(self):
        set_setting(self.db, "registration_mode", "public")
        code = clients.public_code(self.db)
        self.assertEqual(clients.public_code(self.db), code)      # toujours le même
        first, second = self.pair(code), self.pair(code.lower())  # réutilisable
        self.assertNotEqual(first[0], second[0])

    def test_public_code_only_works_in_public_mode(self):
        set_setting(self.db, "registration_mode", "public")
        code = clients.public_code(self.db)
        set_setting(self.db, "registration_mode", "invite")
        with self.assertRaises(clients.ClientError):
            self.pair(code)
        one_shot = clients.create_link(self.db, None)               # en invitation : usage unique
        self.pair(one_shot)
        with self.assertRaises(clients.ClientError):
            self.pair(one_shot)

    def test_rotate(self):
        set_setting(self.db, "registration_mode", "public")
        old = clients.public_code(self.db)
        new = clients.public_code(self.db, rotate=True)
        self.assertNotEqual(old, new)
        with self.assertRaises(clients.ClientError):
            self.pair(old)
        self.pair(new)


@unittest.skipUnless(WEB, "dépendances absentes (lancer dans Docker)")
class PublicLinkPagesTest(unittest.TestCase):
    def test_home_and_admin_show_the_fixed_link(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            app = create_app(load_env({"MODE": "server", "DATA_DIR": tmp, "ADMIN_SETUP_CODE": "TEST-CODE-0000"}),
                             start_local_client=False)
            http = app.test_client()
            _, body = make_identity("admin1")
            body["setup_code"] = "TEST-CODE-0000"
            http.post("/api/v1/auth/setup", json=body, headers=HEADERS, base_url=f"http://{HOST}")
            http.post("/welcome", headers=HEADERS, base_url=f"http://{HOST}")
            set_setting(app.config["DB"], "registration_mode", "public")
            code = clients.public_code(app.config["DB"])
            self.assertIn(f"/link/{code}", http.get("/admin/links").get_data(as_text=True))
            http.post("/api/v1/auth/logout", json={}, headers=HEADERS, base_url=f"http://{HOST}")
            self.assertIn(f"/link/{code}", http.get("/").get_data(as_text=True))
            set_setting(app.config["DB"], "registration_mode", "invite")
            self.assertNotIn("/link/", http.get("/").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
