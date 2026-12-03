"""Setup admin et connexion par défi signé (D20), avec des clés générées en Python."""
import os
import tempfile
import unittest

from apps.shared import crypto
from apps.shared.env import load_env

try:
    import nacl.signing  # noqa: F401
    from apps.server.app import create_app
    READY = True
except ImportError:
    READY = False

HOST = "localhost"
HEADERS = {"Origin": f"http://{HOST}"}


def make_identity(username="maddox"):
    seed = os.urandom(32)
    salt = crypto.b64e(os.urandom(16))
    body = {
        "username": username,
        "salt": salt,
        "kdf_params": dict(crypto.KDF_PARAMS),
        "sign_pk": crypto.b64e(crypto.public_key_from_seed(seed)),
        "box_pk": crypto.b64e(os.urandom(32)),
        "recovery_pk": crypto.b64e(crypto.public_key_from_seed(os.urandom(32))),
    }
    message = crypto.register_message(HOST, username, salt, body["sign_pk"], body["box_pk"], body["recovery_pk"])
    body["proof"] = crypto.b64e(crypto.sign(seed, message))
    return seed, body


@unittest.skipUnless(READY, "PyNaCl / Flask absents (lancer dans Docker)")
class AuthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        env = load_env({"MODE": "server", "DATA_DIR": self.tmp.name, "ADMIN_SETUP_CODE": "TEST-CODE-0000"})
        self.app = create_app(env, start_local_client=False)
        self.http = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, url, body, headers=HEADERS):
        return self.http.post(url, json=body, headers=headers, base_url=f"http://{HOST}")

    def setup_admin(self, username="maddox", accept=True):
        seed, body = make_identity(username)
        body["setup_code"] = "test-code-0000"  # insensible à la casse
        response = self.post("/api/v1/auth/setup", body)
        self.assertEqual(response.status_code, 201, response.get_json())
        if accept:
            self.post("/welcome", {})                      # « Je comprends » (avertissement des nouveaux comptes)
        return seed

    def login(self, username, seed):
        ch = self.post("/api/v1/auth/challenge", {"username": username}).get_json()
        signature = crypto.sign(seed, crypto.login_message(HOST, username, ch["challenge"]))
        return self.post("/api/v1/auth/login", {"challenge_id": ch["challenge_id"], "signature": crypto.b64e(signature)})

    def test_setup_page_then_404(self):
        self.assertEqual(self.http.get("/").status_code, 302)
        self.assertEqual(self.http.get("/setup").status_code, 200)
        self.setup_admin()
        self.assertEqual(self.http.get("/setup").status_code, 404)
        _, body = make_identity("autre")
        body["setup_code"] = "TEST-CODE-0000"
        self.assertEqual(self.post("/api/v1/auth/setup", body).status_code, 404)

    def test_setup_rejects_bad_code_and_bad_proof(self):
        _, body = make_identity()
        body["setup_code"] = "WRONG"
        self.assertEqual(self.post("/api/v1/auth/setup", body).status_code, 403)
        _, body = make_identity()
        body["setup_code"] = "TEST-CODE-0000"
        body["username"] = "quelquun"  # la preuve ne correspond plus
        self.assertEqual(self.post("/api/v1/auth/setup", body).get_json()["error"], "auth.bad_proof")
        _, body = make_identity()
        body["setup_code"] = "TEST-CODE-0000"
        body["kdf_params"]["m"] = 1024  # paramètres affaiblis refusés
        self.assertEqual(self.post("/api/v1/auth/setup", body).get_json()["error"], "auth.bad_kdf_params")

    def test_no_password_stored(self):
        self.setup_admin()
        columns = {r["name"] for r in self.app.config["DB"].all("PRAGMA table_info(users)")}
        self.assertFalse({"password", "password_hash"} & columns)

    def test_new_account_sees_the_notice_once(self):
        self.setup_admin(accept=False)
        response = self.http.get("/catalogue")
        self.assertEqual((response.status_code, response.headers["Location"]), (302, "/welcome"))
        self.assertEqual(self.http.get("/admin").headers["Location"], "/welcome")
        page = self.http.get("/welcome").get_data(as_text=True)
        self.assertIn("Je comprends", page)
        self.assertIn("rapporter de l'argent", page.replace("&#39;", "'"))
        self.assertEqual(self.http.get("/static/css/app.css").status_code, 200)        # pas bloqué
        response = self.post("/welcome", {})
        self.assertEqual((response.status_code, response.headers["Location"]), (302, "/catalogue"))
        self.assertEqual(self.http.get("/catalogue").status_code, 200)
        self.assertEqual(self.http.get("/welcome").headers["Location"], "/catalogue")   # une seule fois
        self.assertIsNotNone(self.app.config["DB"].one("SELECT notice_accepted_at FROM users")["notice_accepted_at"])

    def test_login_flow(self):
        seed = self.setup_admin()
        self.post("/api/v1/auth/logout", {})
        self.assertEqual(self.http.get("/catalogue").status_code, 302)
        response = self.login("maddox", seed)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(self.http.get("/catalogue").status_code, 200)
        self.assertEqual(self.http.get("/admin").status_code, 200)

    def test_login_wrong_key_and_replay(self):
        seed = self.setup_admin()
        self.post("/api/v1/auth/logout", {})
        self.assertEqual(self.login("maddox", os.urandom(32)).status_code, 401)
        ch = self.post("/api/v1/auth/challenge", {"username": "maddox"}).get_json()
        sig = crypto.b64e(crypto.sign(seed, crypto.login_message(HOST, "maddox", ch["challenge"])))
        self.assertEqual(self.post("/api/v1/auth/login", {"challenge_id": ch["challenge_id"], "signature": sig}).status_code, 200)
        # Le même défi ne sert qu'une fois.
        self.assertEqual(self.post("/api/v1/auth/login", {"challenge_id": ch["challenge_id"], "signature": sig}).status_code, 401)

    def test_signature_for_other_host_is_refused(self):
        seed = self.setup_admin()
        ch = self.post("/api/v1/auth/challenge", {"username": "maddox"}).get_json()
        sig = crypto.b64e(crypto.sign(seed, crypto.login_message("evil.example", "maddox", ch["challenge"])))
        self.assertEqual(self.post("/api/v1/auth/login", {"challenge_id": ch["challenge_id"], "signature": sig}).status_code, 401)

    def test_unknown_user_gets_stable_fake_salt(self):
        self.setup_admin()
        a = self.post("/api/v1/auth/kdf", {"username": "inconnu"}).get_json()
        b = self.post("/api/v1/auth/kdf", {"username": "inconnu"}).get_json()
        self.assertEqual(a, b)
        self.assertEqual(a["kdf_params"], crypto.KDF_PARAMS)

    def test_cross_origin_post_is_refused(self):
        response = self.post("/api/v1/auth/challenge", {"username": "maddox"}, headers={"Origin": "https://evil.example"})
        self.assertEqual(response.status_code, 403)
        response = self.post("/api/v1/auth/challenge", {"username": "maddox"}, headers={})
        self.assertEqual(response.status_code, 403)

    def test_rate_limit_per_user(self):
        self.setup_admin()
        codes = [self.post("/api/v1/auth/challenge", {"username": "maddox"}).status_code for _ in range(11)]
        self.assertEqual(codes[-1], 429)

    def test_banned_user_loses_session(self):
        self.setup_admin()
        self.assertEqual(self.http.get("/catalogue").status_code, 200)
        self.app.config["DB"].execute("UPDATE users SET banned = 1")
        self.assertEqual(self.http.get("/catalogue").status_code, 302)

    def test_security_headers_and_open_redirect(self):
        response = self.http.get("/login?next=https://evil.example/")
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
        self.assertIn('data-next="/catalogue"', response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
