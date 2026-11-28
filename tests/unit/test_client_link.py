"""Phase 6 : vrai serveur + vrai client WebSocket (jumelage, réclamation, révocation, mode both)."""
import hashlib
import hmac
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from apps.shared import crypto
from apps.shared.env import load_env

try:
    import nacl  # noqa: F401
    import requests
    import simple_websocket  # noqa: F401
    from werkzeug.serving import make_server

    from apps.client.core import claim as claim_mod
    from apps.client.core import connection as conn_mod
    from apps.client.core.db import open_client_db
    from apps.client.core.transport import ClientLink
    from apps.server.app import create_app
    from apps.server.core import clients
    READY = True
except ImportError:
    READY = False


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(predicate, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def identity(host, username):
    seed, box_seed = os.urandom(32), os.urandom(32)
    import nacl.public
    box_pk = crypto.b64e(bytes(nacl.public.PrivateKey(box_seed).public_key))
    sign_pk = crypto.b64e(crypto.public_key_from_seed(seed))
    salt = crypto.b64e(os.urandom(16))
    recovery_pk = crypto.b64e(crypto.public_key_from_seed(os.urandom(32)))
    body = {"username": username, "salt": salt, "kdf_params": dict(crypto.KDF_PARAMS), "sign_pk": sign_pk,
            "box_pk": box_pk, "recovery_pk": recovery_pk}
    body["proof_key"] = crypto.b64e(crypto.sign(seed, crypto.register_message(host, username, salt, sign_pk, box_pk, recovery_pk)))
    return body


@unittest.skipUnless(READY, "dépendances absentes (lancer dans Docker)")
class ClientServerTest(unittest.TestCase):
    mode = "server"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.server_dir = Path(self.tmp.name) / "server"
        self.port = free_port()
        env = load_env({"MODE": self.mode, "DATA_DIR": str(self.server_dir), "PORT": str(self.port),
                        "ADMIN_SETUP_CODE": "TEST-CODE-0000"})
        self.app = create_app(env, start_local_client=False)
        self.db = self.app.config["DB"]
        self.hub = self.app.config["HUB"]
        self.httpd = make_server("127.0.0.1", self.port, self.app, threaded=True)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.port}"
        self.host = f"127.0.0.1:{self.port}"
        self.stop = threading.Event()

    def tearDown(self):
        self.stop.set()
        self.httpd.shutdown()
        self.tmp.cleanup()

    def start_client(self, connection, local_trusted=False):
        client_db = open_client_db(Path(self.tmp.name) / f"client-{connection['client_id']}.db")
        link = ClientLink(client_db, connection, self.stop, local_trusted=local_trusted)
        threading.Thread(target=link.run, daemon=True).start()
        self.assertTrue(link.connected.wait(10), "le client ne s'est pas connecté")
        return link, client_db

    def post(self, path, body):
        return requests.post(self.base + path, json=body, headers={"Origin": self.base}, timeout=20)

    def test_pair_claim_revoke(self):
        code = clients.create_link(self.db, None)
        server_url, parsed_code = conn_mod.parse_link(f"{self.base}/link/{code}")
        connection = conn_mod.pair(server_url, parsed_code, name="Salon")
        with self.assertRaises(conn_mod.PairError):          # usage unique
            conn_mod.pair(server_url, parsed_code)

        link, client_db = self.start_client(connection)
        self.assertTrue(wait_for(lambda: self.hub.is_online(connection["client_id"])))
        self.assertIsNotNone(link.secret)                    # URL de réclamation affichée dans les logs

        # Mauvaise preuve (autre secret) : le CLIENT refuse, le compte créé est retiré.
        bad = identity(self.host, "intrus")
        bad["mode"] = "register"
        bad["proof"] = "0" * 128
        response = self.post(f"/api/v1/clients/{connection['client_id']}/claim", bad)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "claim.bad_proof")
        self.assertIsNone(self.db.one("SELECT id FROM users WHERE username = 'intrus'"))
        self.assertFalse(claim_mod.has_owner(client_db))

        # Bonne preuve : calculée avec le secret affiché par le client (jamais envoyé au serveur).
        good = identity(self.host, "maddox")
        good["mode"] = "register"
        message = clients.claim_message(connection["client_id"], "maddox", good["sign_pk"], good["box_pk"])
        good["proof"] = hmac.new(link.secret.value.encode(), message, hashlib.sha512).hexdigest()
        response = self.post(f"/api/v1/clients/{connection['client_id']}/claim", good)
        self.assertEqual(response.status_code, 200, response.text)
        owner = client_db.one("SELECT username, role FROM members")
        self.assertEqual((owner["username"], owner["role"]), ("maddox", "owner"))
        self.assertEqual(self.db.one("SELECT claimed FROM clients WHERE id = ?", (connection["client_id"],))["claimed"], 1)
        self.assertEqual(self.post(f"/api/v1/clients/{connection['client_id']}/claim", good).json()["error"], "claim.already")

        # Révocation : le client est coupé et son token ne vaut plus rien.
        clients.revoke(self.db, connection["client_id"])
        self.hub.send(connection["client_id"], "revoked")
        self.assertTrue(wait_for(lambda: not self.hub.is_online(connection["client_id"])))
        me = requests.get(f"{self.base}/api/v1/client/me", headers={"Authorization": f"Bearer {connection['token']}"})
        self.assertEqual(me.status_code, 401)

    def test_bad_token_cannot_open_websocket(self):
        import simple_websocket
        with self.assertRaises(Exception):
            simple_websocket.Client.connect(f"ws://127.0.0.1:{self.port}/ws/client",
                                            headers={"Authorization": "Bearer nimporte-quoi"})

    def test_connection_file_is_private(self):
        path = Path(self.tmp.name) / "client" / "connection.json"
        conn_mod.save(path, [{"server_url": self.base, "client_id": 1, "token": "t"}])
        self.assertEqual(conn_mod.load(path)[0]["client_id"], 1)
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


@unittest.skipUnless(READY, "dépendances absentes (lancer dans Docker)")
class BothModeTest(ClientServerTest):
    mode = "both"

    def test_pair_claim_revoke(self):  # remplacé par le test du mode both
        pass

    def test_local_client_is_claimed_by_first_admin(self):
        code = (self.server_dir / "local_link").read_text().strip()
        connection = conn_mod.pair(self.base, code, name="Client local")
        _, client_db = self.start_client(connection, local_trusted=True)
        self.assertEqual(int(self.db.one("SELECT value FROM settings WHERE key = 'local_client_id'")["value"]),
                         connection["client_id"])
        admin = identity(self.host, "admin1")
        admin["setup_code"] = "TEST-CODE-0000"
        admin["proof"] = admin.pop("proof_key")
        self.assertEqual(self.post("/api/v1/auth/setup", admin).status_code, 201)
        self.assertTrue(wait_for(lambda: claim_mod.has_owner(client_db)), "le client local n'a pas été réclamé")
        self.assertEqual(client_db.one("SELECT username FROM members")["username"], "admin1")


if __name__ == "__main__":
    unittest.main()
