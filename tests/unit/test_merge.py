"""Fusion de séries par ID AniList (D34)."""
import tempfile
import time
import unittest
from pathlib import Path

from apps.server.core.db import open_server_db

try:
    import requests  # noqa: F401
    from apps.server.core import anilist as al
    from apps.server.core import catalog, merge
    from apps.server.scrapers.base import EpisodeLinkRef, SeasonLangPage, SeasonRef
    READY = True
except ImportError:
    READY = False


@unittest.skipUnless(READY, "dépendances absentes (lancer dans Docker)")
class MergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = open_server_db(Path(self.tmp.name) / "server.db")
        for anilist_id, title in ((100, "Kaguya-sama"), (200, "Kaguya-sama 2"), (300, "Kaguya-sama Ultra Romantic")):
            self.db.execute("INSERT INTO anilist_media (id, title_romaji, updated_at, episodes) VALUES (?, ?, 0, 12)",
                            (anilist_id, title))

    def tearDown(self):
        self.tmp.cleanup()

    def add_series(self, key, seasons):
        """seasons : [(numéro, anilist_id, statut, note)]"""
        series_id = self.db.execute("INSERT INTO series (title, title_norm, updated_at) VALUES (?, ?, 0)", (key, key)).lastrowid
        entry_id = self.db.execute("INSERT INTO source_entries (source_id, series_id, source_key, title, path) "
                                   "VALUES (1, ?, ?, ?, ?)", (series_id, key, key, f"/catalogue/{key}/")).lastrowid
        ids = []
        for number, anilist_id, status, score in seasons:
            season_id = self.db.execute(
                "INSERT INTO seasons (series_id, number, label, anilist_id, anilist_status, anilist_score) VALUES (?, ?, ?, ?, ?, ?)",
                (series_id, number, f"Saison {number}", anilist_id, status, score)).lastrowid
            ss = self.db.execute("INSERT INTO source_seasons (source_entry_id, season_id, lang, path, episode_count) "
                                 "VALUES (?, ?, 'vostfr', ?, 2)", (entry_id, season_id, f"/catalogue/{key}/saison{number}/vostfr")).lastrowid
            for n in (1, 2):
                episode_id = self.db.execute("INSERT INTO episodes (season_id, number) VALUES (?, ?)", (season_id, n)).lastrowid
                self.db.execute("INSERT INTO episode_links (episode_id, source_season_id, lang, host, link_key, score) "
                                "VALUES (?, ?, 'vostfr', 'video.sibnet.ru', ?, 7)", (episode_id, ss, f"{key}-{number}-{n}"))
            ids.append(season_id)
        return series_id, entry_id, ids

    def test_sure_match_merges_automatically(self):
        a, _, _ = self.add_series("kaguya-sama", [(1, 100, "matched", 95), (2, 200, "matched", 95)])
        b, b_entry, (b_s1,) = self.add_series("kaguya-sama-ultra-romantic", [(1, 300, "pending", None)])
        # La saison 1 de la 2e fiche est en fait la saison 3 : l'admin l'associe à l'œuvre 300…
        self.db.execute("INSERT INTO seasons (series_id, number, label, anilist_id, anilist_status, anilist_score) "
                        "VALUES (?, 3, 'Saison 3', 300, 'matched', 99)", (a,))
        al.approve(self.db, b_s1, 300, user_id=None)       # manuel = sûr
        self.assertIsNone(self.db.one("SELECT id FROM series WHERE id = ?", (b,)))
        self.assertEqual(self.db.one("SELECT series_id FROM source_entries WHERE id = ?", (b_entry,))["series_id"], a)
        # Les liens (et leur note) ont suivi vers la saison 3 de la série gardée.
        links = self.db.all("SELECT el.score, s.number FROM episode_links el JOIN episodes e ON e.id = el.episode_id "
                            "JOIN seasons s ON s.id = e.season_id WHERE el.link_key LIKE 'kaguya-sama-ultra%'")
        self.assertEqual({(l["score"], l["number"]) for l in links}, {(7, 3)})
        self.assertEqual(self.db.one("SELECT status FROM series_merges")["status"], "done")

    def test_same_id_always_merges(self):
        # Note basse et saison 2 pas encore indexée d'un côté : même ID AniList -> fusion sans rien demander.
        a, _, _ = self.add_series("kaguya-sama", [(1, 100, "matched", 95), (2, 200, "matched", 95)])
        b, _, (b_s1, b_s2) = self.add_series("kaguya-love", [(1, 100, "matched", 70), (2, None, "pending", None)])
        self.assertEqual(merge.check_after_match(self.db, b_s1), "merged")
        self.assertIsNone(self.db.one("SELECT id FROM series WHERE id = ?", (b,)))
        self.assertEqual(merge.pending(self.db), [])
        # Saison 1 (même œuvre) et saison 2 (pas indexée en face) : rejointes, pas de « saison 3 ».
        self.assertEqual([r["number"] for r in self.db.all("SELECT number FROM seasons WHERE series_id = ? ORDER BY number", (a,))],
                         [1, 2])
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM episodes")["n"], 4)
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM episode_links")["n"], 8)

    def test_unindexed_keep_season_takes_the_id(self):
        a, _, (a_s1, a_s2) = self.add_series("show", [(1, 100, "manual", None), (2, None, "pending", None)])
        _, _, (b_s1, _) = self.add_series("show-bis", [(1, 100, "manual", None), (2, 200, "matched", 95)])
        self.assertEqual(merge.check_after_match(self.db, b_s1), "merged")
        self.assertEqual(self.db.one("SELECT anilist_id, anilist_status FROM seasons WHERE id = ?", (a_s2,))["anilist_id"], 200)

    def test_different_ids_same_number_stay_apart(self):
        a, _, _ = self.add_series("show", [(1, 100, "manual", None), (2, 200, "manual", None)])
        _, _, (b_s1, _) = self.add_series("show-bis", [(1, 100, "manual", None), (2, 300, "manual", None)])
        self.assertEqual(merge.check_after_match(self.db, b_s1), "merged")
        rows = self.db.all("SELECT number, anilist_id FROM seasons WHERE series_id = ? ORDER BY number", (a,))
        self.assertEqual([(r["number"], r["anilist_id"]) for r in rows], [(1, 100), (2, 200), (3, 300)])

    def test_similar_names_with_different_ids_ask_for_a_check(self):
        a, _, _ = self.add_series("Kaguya-sama Love is War", [(1, 100, "matched", 95)])
        b, _, (b_s1,) = self.add_series("Kaguya sama: Love is War", [(1, 200, "matched", 92)])
        self.add_series("Something Else", [(1, 300, "matched", 92)])
        self.assertEqual(merge.check_after_match(self.db, b_s1), "proposed")
        [item] = merge.pending(self.db)
        self.assertIn("ID AniList différents", item["merge"]["reason"])
        self.assertEqual({s["series"]["id"] for s in item["sides"]}, {a, b})
        merge.reject(self.db, item["merge"]["id"], user_id=None)
        self.assertIsNone(merge.check_after_match(self.db, b_s1))   # ne repropose pas
        # Approuvée : fusion, la saison venue de l'autre fiche prend le numéro suivant.
        self.db.execute("DELETE FROM series_merges")
        merge.check_after_match(self.db, b_s1)
        merge.approve(self.db, merge.pending(self.db)[0]["merge"]["id"], user_id=None)
        self.assertIsNone(self.db.one("SELECT id FROM series WHERE id = ?", (b,)))

    def test_sweep_merges_old_proposals(self):
        a, _, _ = self.add_series("show", [(1, 100, "manual", None)])
        b, _, _ = self.add_series("show-2", [(1, 100, "matched", 60)])
        c, _, _ = self.add_series("show-3", [(1, 100, "matched", 99)])
        merge.propose(self.db, a, b, 100, "association pas assez sûre")      # ancienne règle
        self.assertEqual(merge.sweep(self.db), 2)
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM series")["n"], 1)
        self.assertEqual(merge.pending(self.db), [])

    def test_lone_ova_joins_its_parent_series(self):
        # FrAnime : « Shakugan no Shana S » est une fiche OVA à part ; AniList la relie à la série TV.
        self.db.execute("INSERT INTO anilist_media (id, title_romaji, updated_at, format, relations) VALUES "
                        "(400, 'Shakugan no Shana S', 0, 'OVA', ?)", ('[{"type": "PARENT", "id": 100, "format": "TV"}]',))
        a, _, _ = self.add_series("shana", [(1, 100, "matched", 95), (2, 200, "matched", 95)])
        b, b_entry, (ova,) = self.add_series("shana-s", [(1, 400, "matched", 90)])
        self.db.execute("UPDATE seasons SET kind = 'ova', label = 'OAV 1' WHERE id = ?", (ova,))
        # Une 2e fiche OVA déjà rattachée occupe « OAV 1 » : la nouvelle devient « OAV 2 ».
        self.db.execute("INSERT INTO anilist_media (id, title_romaji, updated_at, format) VALUES (500, 'Shana OVA', 0, 'OVA')")
        self.db.execute("INSERT INTO seasons (series_id, number, kind, label, anilist_id, anilist_status) "
                        "VALUES (?, 1, 'ova', 'OAV 1', 500, 'matched')", (a,))
        self.assertEqual(merge.check_after_match(self.db, ova), "merged")
        self.assertIsNone(self.db.one("SELECT id FROM series WHERE id = ?", (b,)))
        row = self.db.one("SELECT series_id, kind, number, label FROM seasons WHERE id = ?", (ova,))
        self.assertEqual(tuple(row), (a, "ova", 2, "OAV 2"))
        # La série garde son titre et son affiche de série TV.
        self.assertEqual(self.db.one("SELECT anilist_id FROM series WHERE id = ?", (a,))["anilist_id"], 100)

    def test_lone_ova_waits_when_parent_is_ambiguous_or_unknown(self):
        self.db.execute("INSERT INTO anilist_media (id, title_romaji, updated_at, format, relations) VALUES "
                        "(400, 'X OVA', 0, 'OVA', ?)", ('[{"type": "SIDE_STORY", "id": 100}, {"type": "SIDE_STORY", "id": 200}]',))
        self.add_series("x", [(1, 100, "matched", 95)])
        self.add_series("y", [(1, 200, "matched", 95)])
        b, _, (ova,) = self.add_series("x-ova", [(1, 400, "matched", 90)])
        self.db.execute("UPDATE seasons SET kind = 'ova' WHERE id = ?", (ova,))
        self.assertIsNone(merge.check_after_match(self.db, ova))      # deux séries possibles : on ne choisit pas
        self.assertIsNotNone(self.db.one("SELECT id FROM series WHERE id = ?", (b,)))

    def test_recrawl_after_merge_keeps_season_mapping(self):
        a, _, _ = self.add_series("kaguya-sama", [(1, 100, "matched", 95)])
        b, b_entry, (b_s1,) = self.add_series("kaguya-ultra", [(1, 300, "pending", None)])
        self.db.execute("INSERT INTO seasons (series_id, number, label, anilist_id, anilist_status) VALUES (?, 3, 'Saison 3', 300, 'manual')", (a,))
        al.approve(self.db, b_s1, 300, user_id=None)
        season3 = self.db.one("SELECT id FROM seasons WHERE series_id = ? AND number = 3", (a,))["id"]
        # Le crawler repasse sur la 2e fiche : « saison1 » doit rester la saison 3.
        ref = SeasonRef(label="Saison 1", path="/catalogue/kaguya-ultra/saison1", lang="vostfr", number=1)
        page = SeasonLangPage(lang="vostfr", path="/catalogue/kaguya-ultra/saison1/vostfr", available_langs=["vostfr"],
                              jeton=None, episodes=[[EpisodeLinkRef("kaguya-ultra-1-1", "video.sibnet.ru")]] * 3)
        catalog.store_season_lang(self.db, a, b_entry, ref, page, 0)
        self.assertEqual(self.db.one("SELECT season_id FROM source_seasons WHERE path = ?", (page.path,))["season_id"], season3)
        # Une nouvelle saison 2 de cette fiche ne se mélange pas à une saison existante d'une autre fiche.
        ref2 = SeasonRef(label="Saison 2", path="/catalogue/kaguya-ultra/saison2", lang="vostfr", number=1)
        page2 = SeasonLangPage(lang="vostfr", path="/catalogue/kaguya-ultra/saison2/vostfr", available_langs=["vostfr"],
                               jeton=None, episodes=[[EpisodeLinkRef("new-1", "video.sibnet.ru")]])
        catalog.store_season_lang(self.db, a, b_entry, ref2, page2, 0)
        season1 = self.db.one("SELECT id FROM seasons WHERE series_id = ? AND number = 1", (a,))["id"]
        self.assertNotEqual(self.db.one("SELECT season_id FROM source_seasons WHERE path = ?", (page2.path,))["season_id"], season1)


if __name__ == "__main__":
    unittest.main()
