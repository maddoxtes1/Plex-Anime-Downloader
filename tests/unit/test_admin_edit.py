"""Édition des séries par l'admin et annulation (D35)."""
import tempfile
import unittest

from apps.shared.env import load_env

try:
    import nacl  # noqa: F401
    from apps.server.app import create_app
    from apps.server.core import admin_edit, catalog, merge
    from apps.server.core import anilist as al
    from tests.unit.test_auth import HEADERS, HOST, make_identity
    from tests.unit.test_merge import MergeTest
    READY = True
except ImportError:
    READY = False


@unittest.skipUnless(READY, "dépendances absentes (lancer dans Docker)")
class AdminEditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        env = load_env({"MODE": "server", "DATA_DIR": self.tmp.name, "ADMIN_SETUP_CODE": "TEST-CODE-0000"})
        self.app = create_app(env, start_local_client=False)
        self.db = self.app.config["DB"]
        self.http = self.app.test_client()
        _, body = make_identity("admin1")
        body["setup_code"] = "TEST-CODE-0000"
        self.http.post("/api/v1/auth/setup", json=body, headers=HEADERS, base_url=f"http://{HOST}")
        for anilist_id, title in ((100, "Kaguya-sama"), (200, "Kaguya-sama 2"), (300, "Kaguya-sama Ultra Romantic")):
            self.db.execute("INSERT INTO anilist_media (id, title_romaji, updated_at, episodes, details_version) "
                            "VALUES (?, ?, 0, 12, 99)", (anilist_id, title))
        self.add_series = lambda key, seasons: MergeTest.add_series(self, key, seasons)

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, url, data):
        return self.http.post(url, data=data, headers=HEADERS, base_url=f"http://{HOST}")

    def test_title_lock_survives_anilist(self):
        series_id, _, (s1,) = self.add_series("kaguya-sama", [(1, 100, "matched", 95)])
        admin_edit.set_title(self.db, series_id, "Mon titre", None)
        al.refresh_series_display(self.db, series_id)
        self.assertEqual(self.db.one("SELECT title FROM series WHERE id = ?", (series_id,))["title"], "Mon titre")
        admin_edit.set_title(self.db, series_id, "", None)   # retour au titre AniList
        self.assertEqual(self.db.one("SELECT title FROM series WHERE id = ?", (series_id,))["title"], "Kaguya-sama")

    def test_season_edit_hide_reset(self):
        series_id, _, (s1, s2) = self.add_series("kaguya-sama", [(1, 100, "matched", 95), (2, 200, "matched", 95)])
        with self.assertRaises(admin_edit.EditError):
            admin_edit.update_season(self.db, s2, 1, "x", None)
        admin_edit.update_season(self.db, s2, 3, "Saison 3 (fin)", None)
        admin_edit.set_hidden(self.db, s1, True, None)
        detail = catalog.series_detail(self.db, series_id)
        self.assertEqual([s["season"]["label"] for s in detail["seasons"]], ["Saison 3 (fin)"])
        admin_edit.reset_season(self.db, s2, None)
        self.assertEqual(self.db.one("SELECT anilist_status FROM seasons WHERE id = ?", (s2,))["anilist_status"], "pending")

    def test_undo_misclick(self):
        _, _, (s1,) = self.add_series("kaguya-sama", [(1, 100, "review", 70)])
        al.approve(self.db, s1, 300, user_id=None)     # mauvais clic : la mauvaise œuvre
        [item] = [i for i in admin_edit.recent_activity(self.db) if i["action"] == "manual"]
        admin_edit.undo_anilist(self.db, item["id"], None)
        row = self.db.one("SELECT anilist_id, anilist_status FROM seasons WHERE id = ?", (s1,))
        self.assertEqual((row["anilist_id"], row["anilist_status"]), (100, "review"))
        with self.assertRaises(admin_edit.EditError):
            admin_edit.undo_anilist(self.db, item["id"], None)  # déjà annulée

    def test_undo_auto_match_goes_to_review(self):
        _, _, (s1,) = self.add_series("kaguya-sama", [(1, None, "pending", None)])
        self.db.execute("UPDATE seasons SET anilist_id = 100, anilist_status = 'matched' WHERE id = ?", (s1,))
        al._history(self.db, s1, "auto_match", 100, 95, prev={"anilist_id": None, "anilist_status": "pending"})
        history_id = self.db.one("SELECT id FROM anilist_history")["id"]
        admin_edit.undo_anilist(self.db, history_id, None)
        self.assertEqual(self.db.one("SELECT anilist_status FROM seasons WHERE id = ?", (s1,))["anilist_status"], "review")

    def test_undo_merge(self):
        a, _, _ = self.add_series("kaguya-sama", [(1, 100, "matched", 95)])
        b, b_entry, (b_s1,) = self.add_series("kaguya-ultra", [(1, 300, "pending", None)])
        self.db.execute("INSERT INTO seasons (series_id, number, label, anilist_id, anilist_status) "
                        "VALUES (?, 3, 'Saison 3', 300, 'manual')", (a,))
        al.approve(self.db, b_s1, 300, user_id=None)            # fusion automatique
        self.assertEqual(self.db.one("SELECT series_id FROM source_entries WHERE id = ?", (b_entry,))["series_id"], a)
        merge_row = self.db.one("SELECT id FROM series_merges WHERE status = 'done'")
        [new_series] = admin_edit.undo_merge(self.db, merge_row["id"], None)
        self.assertEqual(self.db.one("SELECT series_id FROM source_entries WHERE id = ?", (b_entry,))["series_id"], new_series)
        links = self.db.all("SELECT s.series_id, s.number FROM episode_links el JOIN episodes e ON e.id = el.episode_id "
                            "JOIN seasons s ON s.id = e.season_id WHERE el.link_key LIKE 'kaguya-ultra%'")
        self.assertEqual({(l["series_id"], l["number"]) for l in links}, {(new_series, 1)})
        # La saison 3 de la série gardée n'avait que cette fiche : elle disparaît.
        self.assertIsNone(self.db.one("SELECT id FROM seasons WHERE series_id = ? AND number = 3", (a,)))
        # Elles ne sont pas refusionnées toutes seules.
        new_s1 = self.db.one("SELECT id FROM seasons WHERE series_id = ?", (new_series,))["id"]
        self.assertIsNone(merge.check_after_match(self.db, new_s1))

    def test_pages(self):
        series_id, entry_id, (s1,) = self.add_series("kaguya-sama", [(1, 100, "matched", 95)])
        self.assertEqual(self.http.get("/admin/series?q=kaguya").status_code, 200)
        self.assertIn("kaguya-sama", self.http.get("/admin/series?q=kaguya").get_data(as_text=True))
        self.assertEqual(self.http.get(f"/admin/series/{series_id}").status_code, 200)
        self.assertEqual(self.post(f"/admin/series/{series_id}", {"action": "season", "season_id": s1,
                                                                   "number": "1", "label": "Première"}).status_code, 302)
        self.assertEqual(self.db.one("SELECT label FROM seasons WHERE id = ?", (s1,))["label"], "Première")
        self.post(f"/admin/series/{series_id}", {"action": "hide", "season_id": s1})
        html = self.http.get("/admin/history").get_data(as_text=True)
        self.assertIn("saison masquée", html)
        self.assertIn("saison modifiée", html)


if __name__ == "__main__":
    unittest.main()
