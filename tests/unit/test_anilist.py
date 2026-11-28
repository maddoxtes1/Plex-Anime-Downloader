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


@unittest.skipUnless(READY, "requests absent")
class MatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = open_server_db(Path(self.tmp.name) / "server.db")
        self.series_id = self.db.execute("INSERT INTO series (title, title_norm, updated_at) VALUES ('fool night', 'fool night', 0)").lastrowid
        self.db.execute("INSERT INTO source_entries (source_id, series_id, source_key, title, path) "
                        "VALUES (1, ?, 'fool-night', 'Fool Night', '/catalogue/fool-night/')", (self.series_id,))

    def tearDown(self):
        self.tmp.cleanup()

    def add_season(self, number, episodes=12):
        season_id = self.db.execute("INSERT INTO seasons (series_id, number, label) VALUES (?, ?, ?)",
                                    (self.series_id, number, f"Saison {number}")).lastrowid
        for n in range(1, episodes + 1):
            self.db.execute("INSERT INTO episodes (season_id, number) VALUES (?, ?)", (season_id, n))
        return season_id

    def run_matcher(self, client):
        return al.AniListMatcher(self.db, client=client).run_once()

    def status(self, season_id):
        return self.db.one("SELECT anilist_status, anilist_id, anilist_score FROM seasons WHERE id = ?", (season_id,))

    def test_clear_match_is_automatic_and_fills_series(self):
        s1 = self.add_season(1)
        client = FakeAniList({"fool night": [media(10, "Fool Night"), media(11, "Fool Night Zero", fmt="OVA", episodes=1)]})
        self.run_matcher(client)
        row = self.status(s1)
        self.assertEqual((row["anilist_status"], row["anilist_id"]), ("matched", 10))
        series = self.db.one("SELECT title, cover_url, description, anilist_id FROM series WHERE id = ?", (self.series_id,))
        self.assertEqual(series["title"], "Fool Night")
        self.assertEqual(series["cover_url"], "https://img/10.jpg")
        self.assertEqual(series["description"], "Une histoire.\nFin & suite’.")  # balises et entités retirées
        self.assertEqual(self.db.one("SELECT action FROM anilist_history")["action"], "auto_match")
        self.assertEqual(self.db.one("SELECT mal_id FROM anilist_media WHERE id = 10")["mal_id"], 1010)

    def test_uncertain_goes_to_review(self):
        s2 = self.add_season(2, episodes=12)
        # Rien ne dit « saison 2 » : note trop basse pour l'auto, assez pour être proposé.
        client = FakeAniList({"fool night 2": [], "fool night": [media(10, "Fool Night", episodes=24)]})
        self.run_matcher(client)
        self.assertEqual(self.status(s2)["anilist_status"], "review")
        queue = al.review_queue(self.db)
        self.assertEqual(queue[0]["candidates"][0]["media"]["id"], 10)

    def test_sequel_is_found(self):
        s2 = self.add_season(2)
        client = FakeAniList({"fool night 2": [media(20, "Fool Night 2nd Season")], "fool night": [media(10, "Fool Night")]})
        self.run_matcher(client)
        self.assertEqual(self.status(s2)["anilist_id"], 20)
        self.assertEqual(self.status(s2)["anilist_status"], "matched")

    def test_fallback_on_site_title_then_first_words(self):
        s1 = self.add_season(1)
        self.db.execute("UPDATE source_entries SET source_key = 'a-returners-magic-should-be-special-x', "
                        "title = 'A Returner''s Magic Should Be Special'")
        client = FakeAniList({"A Returner's Magic Should Be Special": [media(30, "A Returner's Magic Should Be Special")]})
        self.run_matcher(client)
        self.assertEqual(self.status(s1)["anilist_id"], 30)
        self.assertEqual(client.calls[-1], "A Returner's Magic Should Be Special")

    def test_episode_mismatch_goes_to_review(self):
        s1 = self.add_season(1, episodes=1)   # « saison » de 1 épisode sur le site, 25 sur AniList
        self.run_matcher(FakeAniList({"fool night": [media(10, "Fool Night", episodes=25)]}))
        self.assertEqual(self.status(s1)["anilist_status"], "review")

    def test_nothing_found(self):
        s1 = self.add_season(1)
        self.run_matcher(FakeAniList({}))
        self.assertEqual(self.status(s1)["anilist_status"], "not_found")

    def test_manual_choice_is_never_overwritten(self):
        s1 = self.add_season(1)
        client = FakeAniList({"fool night": [media(10, "Fool Night"), media(11, "Autre chose")]})
        al.set_manual_id(self.db, client, s1, 11, user_id=None)
        self.db.execute("UPDATE seasons SET anilist_checked_at = 0")
        self.run_matcher(client)  # ne doit rien changer
        row = self.status(s1)
        self.assertEqual((row["anilist_status"], row["anilist_id"]), ("manual", 11))
        self.assertEqual(client.calls, [])

    def test_conflict_with_other_season_goes_to_review(self):
        s1, s2 = self.add_season(1), self.add_season(2)
        client = FakeAniList({"fool night": [media(10, "Fool Night")], "fool night 2": [media(10, "Fool Night")]})
        self.run_matcher(client)
        self.assertEqual(self.status(s1)["anilist_status"], "matched")
        self.assertNotEqual(self.status(s2)["anilist_status"], "matched")

    def test_search_cache(self):
        self.add_season(1)
        client = FakeAniList({"fool night": [media(10, "Fool Night")]})
        al.cached_search(self.db, client, "fool night")
        al.cached_search(self.db, client, "fool night")
        self.assertEqual(client.calls, ["fool night"])

    def test_reject(self):
        s1 = self.add_season(1)
        self.run_matcher(FakeAniList({"fool night": [media(10, "Fool Night")]}))
        al.reject(self.db, s1, user_id=None)
        self.assertEqual(self.status(s1)["anilist_status"], "not_found")


if __name__ == "__main__":
    unittest.main()
