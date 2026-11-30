import tempfile
import unittest
from pathlib import Path

from apps.shared.env import EnvError, load_env

try:
    from apps.server.app import create_app
    HAS_FLASK = True
except ImportError:
    HAS_FLASK = False


@unittest.skipUnless(HAS_FLASK, "Flask absent")
class ServerAppTest(unittest.TestCase):
    def test_info_and_secret_key_persistence(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            env = load_env({"MODE": "server", "DATA_DIR": tmp})
            app = create_app(env, start_local_client=False)
            info = app.test_client().get("/api/v1/info").get_json()
            self.assertEqual(info["protocol"], 2)               # 2 : plan v3 (franchises)
            self.assertEqual(info["registration_mode"], "invite")
            self.assertEqual(app.test_client().get("/healthz").status_code, 200)
            again = create_app(env, start_local_client=False)
            self.assertEqual(app.secret_key, again.secret_key)
            self.assertTrue((Path(tmp) / "server.db").exists())


class EnvTest(unittest.TestCase):
    def test_env_validation(self):
        for bad in ({"MODE": "x"}, {"PORT": "0"}, {"PUBLIC_URL": "ftp://a"}):
            with self.subTest(bad=bad):
                with self.assertRaises(EnvError):
                    load_env(bad)
        self.assertTrue(load_env({"PUBLIC_URL": "http://anime.example.com"}).public_url_is_insecure())
        self.assertFalse(load_env({"PUBLIC_URL": "http://192.168.1.5:8080"}).public_url_is_insecure())

    def test_two_paths_like_v1(self):
        env = load_env({"DATA": "/srv/pad", "PLEX": "/srv/plex"})
        self.assertEqual((str(env.data_dir), str(env.plex_dir), str(env.temp_dir)), ("/srv/pad", "/srv/plex", "/srv/pad/tmp"))
        self.assertEqual(str(load_env({}).plex_dir), "/plex")
        self.assertEqual(str(load_env({"DATA_DIR": "/a", "DOWNLOADS_DIR": "/b"}).plex_dir), "/b")   # anciens noms


if __name__ == "__main__":
    unittest.main()
