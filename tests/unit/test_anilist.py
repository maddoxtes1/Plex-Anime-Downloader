"""Indexation AniList (D32/D33) : recherche, note, décision auto / à valider, choix de l'admin."""
import tempfile
import unittest
from pathlib import Path

from apps.server.core.db import open_server_db

try:
    import requests  # noqa: F401
    from apps.server.core import anilist as al
    READY = True
except ImportError:
    READY = False


def media(id_, romaji, english=None, fmt="TV", episodes=12, year=2024, synonyms=()):
    return {"id": id_, "idMal": id_ + 1000, "title": {"romaji": romaji, "english": english, "native": None},
            "synonyms": list(synonyms), "coverImage": {"large": f"https://img/{id_}.jpg"},
            "bannerImage": None, "description": "Une <i>histoire</i>.<br>Fin &amp; suite&rsquo;.", "seasonYear": year,
            "startDate": {"year": year}, "format": fmt, "episodes": episodes, "status": "FINISHED",
            "genres": ["Action"], "siteUrl": f"https://anilist.co/anime/{id_}"}


class FakeAniList:
    def __init__(self, results):
        self.results = results
        self.calls = []

    def search(self, text):
        self.calls.append(text)
        return self.results.get(text, [])

    def media(self, anilist_id):
        for items in self.results.values():
            for m in items:
                if m["id"] == anilist_id:
                    return m
        return None


@unittest.skipUnless(READY, "requests absent")
class ScoringTest(unittest.TestCase):
    def test_names(self):
        self.assertEqual(al.base_name("fool-night"), "fool night")
        self.assertEqual(al.query_for("fool-night", 1), "fool night")
        self.assertEqual(al.query_for("fool-night", 3), "fool night 3")

    def test_sequel_detection(self):
        self.assertEqual(al.sequel_number("Kaguya-sama: Love is War Season 2"), 2)
        self.assertEqual(al.sequel_number("Shingeki no Kyojin 3rd Season"), 3)
        self.assertEqual(al.sequel_number("Mob Psycho 100 II"), 2)
        self.assertIsNone(al.sequel_number("Fool Night"))
        self.assertEqual(al.strip_sequel("Shingeki no Kyojin 3rd Season"), "shingeki no kyojin")



if __name__ == "__main__":
    unittest.main()
