import json
import unittest

from apps.shared.protocol import ProtocolError, decode, encode


class ProtocolTest(unittest.TestCase):
    def test_roundtrip(self):
        raw = encode("link_result", "to_server", link_id=3, ok=False)
        self.assertEqual(decode(raw, "to_server"), {"type": "link_result", "link_id": 3, "ok": False})

    def test_rejects(self):
        for raw, direction in [
            ("not json", "to_server"),
            (json.dumps({"type": "nope"}), "to_server"),
            (json.dumps({"type": "link_result", "link_id": True, "ok": True}), "to_server"),
            (json.dumps({"type": "job", "episode": {}, "links": []}), "to_server"),  # mauvais sens
            ("x" * (1024 * 1024 + 1), "to_client"),
        ]:
            with self.subTest(raw=raw[:40]):
                with self.assertRaises(ProtocolError):
                    decode(raw, direction)


if __name__ == "__main__":
    unittest.main()
