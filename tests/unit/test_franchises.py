"""Plan v3, étape 3 : franchises AniList, avec de vraies fiches enregistrées
(tests/fixtures/anilist/franchises.json, via tests/tools/record_anilist_franchises.py)."""
import json
import tempfile
import unittest
from pathlib import Path

from apps.server.core import franchises as fr
from apps.server.core.db import open_server_db

FIXTURE = Path(__file__).parents[1] / "fixtures" / "anilist" / "franchises.json"
MEDIA = {m["id"]: m for m in json.loads(FIXTURE.read_text(encoding="utf-8"))["media"]}
NOW = 1_800_000_000

DATE_A_LIVE = {15583, 17641, 19163, 20741, 20767, 100722, 111852, 116605, 121034, 151380, 190244}
DATE_A_BULLET = 111852
KONOSUBA, REZERO, ISEKAI_QUARTET, OVERLORD = 21202, 21355, 104454, 20832
FATE_SN, UBW_TV, FATE_ZERO, HEAVENS_FEEL = 356, 19603, 10087, 20791


class FakeAniList:
    """Répond avec les fiches enregistrées ; compte les appels."""

    def __init__(self, media=MEDIA):
        self.media = media
        self.calls = 0

    def media_batch(self, ids):
        self.calls += 1
        return [self.media[i] for i in ids if i in self.media]


class FranchiseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = open_server_db(Path(self.tmp.name) / "server.db")
        self.client = FakeAniList()

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def works(self, franchise_id):
        return {r["media_id"]: r for r in fr.works_of(self.db, franchise_id)}

    def franchise_of(self, media_id):
        return self.db.one("SELECT franchise_id FROM works WHERE media_id = ?", (media_id,))["franchise_id"]

    # --- Construction ---------------------------------------------------------------------------

    def test_date_a_live_everything_together(self):
        fid = fr.build(self.db, self.client, 15583, NOW)
        works = self.works(fid)
        self.assertEqual(set(works), DATE_A_LIVE)              # saisons, films, OAV, Date A Bullet
        kinds = {k: sorted(m for m, w in works.items() if w["kind"] == k) for k in ("tv", "film", "ova")}
        self.assertEqual(kinds["tv"], [15583, 19163, 100722, 116605, 151380])
        self.assertEqual(kinds["film"], [20741, 111852, 121034, 190244])   # Mayuri Judgement, Date A Bullet x2
        self.assertEqual(kinds["ova"], [17641, 20767])
        franchise = self.db.one("SELECT * FROM franchises WHERE id = ?", (fid,))
        self.assertEqual((franchise["title"], franchise["cover_media_id"]), ("Date A Live", 15583))
        # Ordre : saisons TV par date de sortie, puis films, puis OAV.
        order = [w["media_id"] for w in fr.works_of(self.db, fid)]
        self.assertEqual(order[:5], [15583, 19163, 100722, 116605, 151380])
        self.assertEqual(works[15583]["start_date"], "2013-04-06")

    def test_any_entry_point_gives_the_same_franchise(self):
        first = fr.build(self.db, self.client, DATE_A_BULLET, NOW)   # en partant d'un spin-off
        calls = self.client.calls
        self.assertEqual(fr.build(self.db, self.client, 151380, NOW), first)
        self.assertEqual(self.client.calls, calls)                 # tout était déjà en cache
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM franchises")["n"], 1)

    def test_crossover_does_not_merge(self):
        quartet = fr.build(self.db, self.client, ISEKAI_QUARTET, NOW)
        konosuba = fr.build(self.db, self.client, KONOSUBA, NOW)
        rezero = fr.build(self.db, self.client, REZERO, NOW)
        overlord = fr.build(self.db, self.client, OVERLORD, NOW)
        self.assertEqual(len({quartet, konosuba, rezero, overlord}), 4)
        self.assertNotIn(KONOSUBA, self.works(quartet))
        self.assertEqual(self.db.one("SELECT title FROM franchises WHERE id = ?", (konosuba,))["title"],
                         fr.best_title(self.db.one("SELECT * FROM anilist_media WHERE id = ?", (KONOSUBA,))))

    def test_fate_alternative_versions_together(self):
        fid = fr.build(self.db, self.client, FATE_SN, NOW)
        works = self.works(fid)
        for media_id in (UBW_TV, FATE_ZERO, HEAVENS_FEEL):
            self.assertIn(media_id, works)
        self.assertEqual(self.db.one("SELECT cover_media_id FROM franchises WHERE id = ?", (fid,))["cover_media_id"],
                         FATE_SN)                                     # première saison TV sortie (2006)

    def test_offline_without_cache(self):
        fid = fr.build(self.db, None, 999999, NOW)
        self.assertEqual(set(self.works(fid)), {999999})
        self.assertEqual(self.db.one("SELECT title FROM franchises WHERE id = ?", (fid,))["title"], "AniList 999999")

    # --- Fusion -----------------------------------------------------------------------------------

    def test_two_franchises_merge_when_linked(self):
        fr.fetch_missing(self.db, self.client, [15583, 19163], NOW)
        one = fr.place(self.db, [15583], NOW)
        two = fr.place(self.db, [19163], NOW)
        self.assertNotEqual(one, two)
        d = self.db
        d.execute("INSERT INTO site_pages (source_id, key, path, title, franchise_id, first_seen, last_seen) "
                  "VALUES (1, 'dal2', '/catalogue/dal2/', 'DAL II', ?, 0, 0)", (two,))
        d.execute("INSERT INTO clients (id, token_hash, name, created_at) VALUES (1, 'h', 'c', 0)")
        d.execute("INSERT INTO client_follows (client_id, franchise_id, lang, include_films, since) "
                  "VALUES (1, ?, 'vostfr', 0, 50)", (one,))
        d.execute("INSERT INTO client_follows (client_id, franchise_id, lang, include_films, since) "
                  "VALUES (1, ?, 'vostfr', 1, 10)", (two,))
        d.execute("INSERT INTO client_follows (client_id, franchise_id, lang, since) VALUES (1, ?, 'vf', 0)", (two,))

        merged = fr.place(self.db, [15583, 19163], NOW)
        self.assertEqual(merged, one)                                # la plus ancienne garde son ID
        self.assertIsNone(d.one("SELECT 1 FROM franchises WHERE id = ?", (two,)))
        self.assertEqual(d.one("SELECT franchise_id FROM site_pages")["franchise_id"], one)
        follows = {r["lang"]: r for r in d.all("SELECT * FROM client_follows")}
        self.assertEqual(set(follows), {"vostfr", "vf"})              # un seul suivi par langue
        self.assertEqual((follows["vostfr"]["include_films"], follows["vostfr"]["since"]), (1, 10))
        self.assertEqual(follows["vf"]["franchise_id"], one)
        edit = d.one("SELECT * FROM franchise_edits WHERE action = 'merge'")
        self.assertEqual(json.loads(edit["old_value"])["franchise_id"], two)

    # --- Gestes à la main -------------------------------------------------------------------------

    def test_detach_stays_detached_and_undo(self):
        fid = fr.build(self.db, self.client, 15583, NOW)
        alone = fr.detach(self.db, DATE_A_BULLET, user_id=None, now=NOW)
        self.assertNotEqual(alone, fid)
        self.assertEqual(set(self.works(alone)), {DATE_A_BULLET})
        self.assertEqual(self.db.one("SELECT title FROM franchises WHERE id = ?", (alone,))["title"],
                         fr.best_title(self.db.one("SELECT * FROM anilist_media WHERE id = ?", (DATE_A_BULLET,))))
        # Le recalcul ne la remet pas dans Date A Live, et ne passe pas par elle.
        self.assertEqual(fr.build(self.db, self.client, 15583, NOW), fid)
        self.assertEqual(self.franchise_of(DATE_A_BULLET), alone)
        self.assertEqual(fr.build(self.db, self.client, DATE_A_BULLET, NOW), alone)
        self.assertNotIn(121034, self.works(alone))                   # l'autre film Date A Bullet reste
        edit = self.db.one("SELECT id FROM franchise_edits WHERE action = 'detach'")["id"]
        fr.undo(self.db, edit, user_id=None, now=NOW)
        self.assertEqual(self.franchise_of(DATE_A_BULLET), fid)
        self.assertEqual(self.db.one("SELECT detached FROM works WHERE media_id = ?", (DATE_A_BULLET,))["detached"], 0)
        self.assertIsNone(self.db.one("SELECT 1 FROM franchises WHERE id = ?", (alone,)))

    def test_attach_to_other_franchise(self):
        dal = fr.build(self.db, self.client, 15583, NOW)
        konosuba = fr.build(self.db, self.client, KONOSUBA, NOW)
        fr.attach(self.db, 17641, konosuba, user_id=None, now=NOW)
        self.assertEqual(self.franchise_of(17641), konosuba)
        fr.build(self.db, self.client, 15583, NOW)
        self.assertEqual(self.franchise_of(17641), konosuba)          # placé à la main : ne bouge plus
        self.assertNotIn(17641, self.works(dal))

    def test_rename_cover_hide_and_undo(self):
        fid = fr.build(self.db, self.client, 15583, NOW)
        fr.rename(self.db, fid, "Date A Live (tout)", user_id=None, now=NOW)
        fr.set_cover(self.db, fid, 151380, user_id=None, now=NOW)
        fr.build(self.db, self.client, 15583, NOW)                    # le recalcul ne touche pas au choix
        row = self.db.one("SELECT * FROM franchises WHERE id = ?", (fid,))
        self.assertEqual((row["title"], row["cover_media_id"]), ("Date A Live (tout)", 151380))
        with self.assertRaises(ValueError):
            fr.set_cover(self.db, fid, KONOSUBA, user_id=None, now=NOW)   # pas dans la franchise
        fr.set_hidden(self.db, fid, True, user_id=None, now=NOW)
        for edit in self.db.all("SELECT id FROM franchise_edits ORDER BY id DESC"):
            fr.undo(self.db, edit["id"], user_id=None, now=NOW)
        row = self.db.one("SELECT * FROM franchises WHERE id = ?", (fid,))
        self.assertEqual((row["title"], row["cover_media_id"], row["title_locked"], row["hidden"]),
                         ("Date A Live", 15583, 0, 0))
        with self.assertRaises(ValueError):
            fr.undo(self.db, edit["id"], user_id=None, now=NOW)       # déjà annulé

    # --- Recalcul ---------------------------------------------------------------------------------

    def test_refresh_picks_up_a_new_sequel(self):
        # AniList ne connaissait pas encore Date A Live V : on la retire des relations de IV.
        media = dict(MEDIA)
        iv = json.loads(json.dumps(media[116605]))
        iv["relations"]["edges"] = [e for e in iv["relations"]["edges"] if e["node"]["id"] != 151380]
        media[116605] = iv
        v = json.loads(json.dumps(media[151380]))
        v["relations"]["edges"] = []
        media[151380] = v
        old_client = FakeAniList(media)
        fid = fr.build(self.db, old_client, 15583, NOW)
        self.assertNotIn(151380, self.works(fid))
        # Une semaine plus tard, AniList a la suite : le recalcul la range dans la franchise.
        later = NOW + fr.REFRESH_AFTER + 1
        self.assertGreater(fr.refresh_some(self.db, self.client, limit=100, now=later), 0)
        self.assertIn(151380, self.works(fid))
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM franchises")["n"], 1)
        self.assertEqual(fr.refresh_some(self.db, self.client, limit=100, now=later), 0)   # rien de plus à relire


if __name__ == "__main__":
    unittest.main()
