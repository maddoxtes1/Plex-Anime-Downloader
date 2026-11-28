import os
import time
import unittest

from apps.shared import crypto

try:
    import nacl  # noqa: F401
    HAS_NACL = True
except ImportError:
    HAS_NACL = False


class TokenTest(unittest.TestCase):
    def test_hash_and_compare(self):
        token = crypto.new_token()
        self.assertTrue(crypto.tokens_equal(crypto.hash_token(token), crypto.hash_token(token)))
        self.assertFalse(crypto.tokens_equal(crypto.hash_token(token), crypto.hash_token(token + "x")))

    def test_code_format(self):
        self.assertRegex(crypto.new_code(), r"^[2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4}$")

    def test_canonical_json(self):
        self.assertEqual(crypto.canonical_json({"b": 1, "a": "é"}), '{"a":"é","b":1}'.encode())
        with self.assertRaises(crypto.CryptoError):
            crypto.canonical_json({"a": 1.5})

    def test_nonce_cache(self):
        cache = crypto.NonceCache(ttl=10)
        self.assertTrue(cache.check_and_add("n", now=0))
        self.assertFalse(cache.check_and_add("n", now=5))
        self.assertTrue(cache.check_and_add("n", now=11))


@unittest.skipUnless(HAS_NACL, "PyNaCl absent (lancer les tests dans Docker)")
class EnvelopeTest(unittest.TestCase):
    def setUp(self):
        self.seed = os.urandom(32)
        self.pk = crypto.public_key_from_seed(self.seed)

    def test_valid(self):
        env = crypto.make_envelope(self.seed, 1, 7, "watchlist.add", {"series_id": 3})
        body = crypto.verify_envelope(env, self.pk, expected_client_id=7)
        self.assertEqual(body["data"], {"series_id": 3})

    def test_tampered(self):
        env = crypto.make_envelope(self.seed, 1, 7, "watchlist.add", {"series_id": 3})
        env["body"]["data"]["series_id"] = 4
        with self.assertRaisesRegex(crypto.CryptoError, "bad_signature"):
            crypto.verify_envelope(env, self.pk, expected_client_id=7)

    def test_other_key(self):
        env = crypto.make_envelope(os.urandom(32), 1, 7, "x", {})
        with self.assertRaisesRegex(crypto.CryptoError, "bad_signature"):
            crypto.verify_envelope(env, self.pk, expected_client_id=7)

    def test_wrong_client_and_expired(self):
        env = crypto.make_envelope(self.seed, 1, 7, "x", {})
        with self.assertRaisesRegex(crypto.CryptoError, "wrong_client"):
            crypto.verify_envelope(env, self.pk, expected_client_id=8)
        old = crypto.make_envelope(self.seed, 1, 7, "x", {}, ts=int(time.time()) - 3600)
        with self.assertRaisesRegex(crypto.CryptoError, "expired"):
            crypto.verify_envelope(old, self.pk, expected_client_id=7)

    def test_seal_for_recipients(self):
        import nacl.public
        alice, bob = nacl.public.PrivateKey.generate(), nacl.public.PrivateKey.generate()
        sealed = crypto.seal_for_recipients(b"etat", {1: bytes(alice.public_key), 2: bytes(bob.public_key)})
        self.assertEqual(crypto.open_sealed(sealed, 1, bytes(alice)), b"etat")
        self.assertEqual(crypto.open_sealed(sealed, 2, bytes(bob)), b"etat")
        self.assertNotIn("3", sealed["keys"])


if __name__ == "__main__":
    unittest.main()
