"""D55 : scan des bibliothèques du client, reconnaissance AniList, liens avec le catalogue."""
import json
import tempfile
import time
import unittest
from pathlib import Path

try:
    from apps.client.core import actions, library
    from apps.client.core.db import open_client_db, save_config
    from apps.client.core.snapshot import state
    from apps.client.jobs.worker import JobQueue
    READY = True
except ImportError:
    READY = False


def media(mid, romaji, english=None, fmt="TV", episodes=12, year=2020):
    return {"id": mid, "title": {"romaji": romaji, "english": english}, "synonyms": [], "format": fmt,
            "episodes": episodes, "seasonYear": year, "coverImage": {"large": f"https://img/{mid}.jpg"},
            "siteUrl": f"https://anilist.co/anime/{mid}"}


class FakeAniList:
    def __init__(self, answers):
        self.answers = answers
        self.queries = []

    def search(self, text):
        self.queries.append(text)
        return self.answers.get(text, [])

    def media(self, anilist_id):
        return media(anilist_id, f"Anime {anilist_id}")


@unittest.skipUnless(READY, "dépendances absentes (lancer dans Docker)")
class ParseTest(unittest.TestCase):
    def test_clean_name(self):
        self.assertEqual(library.clean_name("a-certain-scientific-railgun"), ("a certain scientific railgun", None, None))
        self.assertEqual(library.clean_name("[Erai] Fool Night (2024) Saison 2 VOSTFR"), ("Fool Night", 2024, 2))
        self.assertEqual(library.clean_name("2.5-jigen-no-ririsa")[0], "2 5 jigen no ririsa")

    def test_parse_episode(self):
        cases = {
            "season 1/Citrus s1 01.mp4": ("tv", 1, 1),
            "Season 2/Show - S02E05 - Titre.mkv": ("tv", 2, 5),
            "Fool Night/Season 1/Fool Night_s1_07.mp4": ("tv", 1, 7),
            "Show 1x03.mp4": ("tv", 1, 3),
            "Season 00/Show S00E02.mkv": ("special", 1, 2),
            "OAV 1/Shana - OAV 1 - 02.mp4": ("ova", 1, 2),
            "Shana - OAV 2 - 03.mp4": ("ova", 2, 3),
            "Show - 12 [1080p].mkv": ("tv", 1, 12),
            "Show Episode 4 VOSTFR.mp4": ("tv", 1, 4),
        }
        for rel, expected in cases.items():
            self.assertEqual(library.parse_episode(Path(rel)), expected, rel)
        self.assertIsNone(library.parse_episode(Path("Some Movie (2019).mkv")))


@unittest.skipUnless(READY, "dépendances absentes (lancer dans Docker)")
class LibraryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.plex = self.root / "plex"
        self.db = open_client_db(self.root / "client.db")
        save_config(self.db, {"libraries": [
            {"name": "Anime", "folder": "Anime VOSTFR", "langs": ["vostfr"]},
            {"name": "Films", "folder": "Films", "langs": ["vostfr"], "categories": ["film"]}]})

    def tearDown(self):
        self.tmp.cleanup()

    def touch(self, rel, text=""):
        path = self.plex / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def build(self):
        for n in (1, 2, 3):
            self.touch(f"Anime VOSTFR/a-certain-scientific-railgun/season 1/railgun s1 0{n}.mp4")
        self.touch("Anime VOSTFR/a-certain-scientific-railgun/season 2/railgun s2 01.mp4")
        self.touch("Anime VOSTFR/a-certain-scientific-railgun/tvshow.nfo",
                   "<tvshow><title>A Certain Scientific Railgun</title><originaltitle>とある科学の超電磁砲</originaltitle>"
                   "<year>2009</year></tvshow>")
        self.touch("Anime VOSTFR/mystery/season 1/mystery s1 01.mp4")
        self.touch("Anime VOSTFR/empty/notes.txt")
        self.touch("Films/Your Name (2016)/Your Name (2016).mkv")
        self.touch("Hors config/Truc/Truc s1 01.mp4")        # pas une bibliothèque de la config

    def test_scan_match_and_link(self):
        self.build()
        stats = library.scan(self.db, self.plex)
        self.assertEqual(stats["new"], 3)
        rail = self.db.one("SELECT * FROM library_items WHERE folder = 'a-certain-scientific-railgun'")
        self.assertEqual((rail["name"], rail["alt_name"], rail["year"]),
                         ("A Certain Scientific Railgun", "とある科学の超電磁砲", 2009))
        self.assertEqual(len(json.loads(rail["files_json"])), 4)
        film = self.db.one("SELECT * FROM library_items WHERE folder = 'Your Name (2016)'")
        self.assertEqual(json.loads(film["files_json"])[0][:3], ["film", 1, 1])

        client = FakeAniList({
            "A Certain Scientific Railgun": [media(6213, "Toaru Kagaku no Railgun", "A Certain Scientific Railgun",
                                                   episodes=24, year=2009)],
            "mystery": [media(1, "Mystery Romance"), media(2, "Mystery Detective")],
            "Your Name": [media(21519, "Kimi no Na wa.", "Your Name.", fmt="MOVIE", episodes=1, year=2016)],
        })
        for item in library.items_to_match(self.db):
            library.match_item(self.db, client, item)
        statuses = {r["folder"]: r["status"] for r in self.db.all("SELECT folder, status FROM library_items")}
        self.assertEqual(statuses["a-certain-scientific-railgun"], "matched")
        self.assertEqual(statuses["Your Name (2016)"], "matched")
        self.assertIn(statuses["mystery"], ("review", "not_found"))
        self.assertIn("mystery", client.queries)
        self.assertEqual(library.items_to_match(self.db), [])                  # pas de nouvel essai tout de suite

        # Le serveur ne reçoit que des ID ; il répond par la franchise et ses épisodes.
        ids = library.ids_to_link(self.db)
        self.assertEqual(sorted(ids), [6213, 21519])
        answers = {"6213": {"franchise_id": 40, "matched": {"kind": "tv", "number": 1}, "seasons": [
            {"kind": "tv", "number": 1, "episodes": [[1, 401], [2, 402], [3, 403], [4, 404]]},
            {"kind": "tv", "number": 2, "episodes": [[1, 411], [2, 412]]}]}}
        self.assertEqual(library.apply_lookup(self.db, answers), 1)
        present = {r["episode_id"] for r in self.db.all("SELECT episode_id FROM library_files")}
        self.assertEqual(present, {401, 402, 403, 411})

        snap = state(self.db, self.plex)[1]
        self.assertIn(40, snap["franchises"])
        self.assertEqual(snap["library_episodes"], [401, 402, 403, 411])
        self.assertEqual(len(snap["library"]["items"]), 3)

        # Anti-doublon : un épisode déjà là n'est pas téléchargé, même suivi dans une autre bibliothèque.
        self.db.execute("INSERT INTO watchlist (franchise_id, media_id, lang, library_folder, mode, title_cache, added_by, "
                        "added_at) VALUES (40, NULL, 'vostfr', 'Anime VOSTFR', 'auto', 'Railgun', 1, ?)",
                        (int(time.time()),))
        queue = JobQueue(self.db, self.plex, self.root / "tmp", emit=lambda *a, **k: None)
        base = {"franchise_id": 40, "media_id": 7, "season_number": 1, "lang": "vostfr", "series_title": "Railgun",
                "episode_title": "", "year": 2009}
        links = [{"id": 1, "url": "https://video.sibnet.ru/x", "host": "video.sibnet.ru"}]
        self.assertIsNone(queue.offer(dict(base, id=402, episode_number=2), links))
        self.assertIsNotNone(queue.offer(dict(base, id=404, episode_number=4), links))

        # Dossier supprimé : l'élément et ses épisodes disparaissent.
        import shutil
        shutil.rmtree(self.plex / "Anime VOSTFR" / "a-certain-scientific-railgun")
        library.scan(self.db, self.plex)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM library_files")["n"], 0)

    def test_single_season_folder_goes_to_matched_season(self):
        # « X Saison 2 » rangé à part : reconnu sur l'ID de la saison 2.
        files = [["tv", 2, 1, "a.mp4"], ["tv", 2, 2, "b.mp4"]]
        found = {"franchise_id": 1, "matched": {"kind": "tv", "number": 2}, "seasons": [
            {"kind": "tv", "number": 1, "episodes": [[1, 10]]}, {"kind": "tv", "number": 2, "episodes": [[1, 20], [2, 21]]}]}
        self.assertEqual(library.map_files(files, found), [(20, "a.mp4"), (21, "b.mp4")])
        # Un OAV à part (fichiers « saison 1 ») -> la saison OAV reconnue.
        found["matched"] = {"kind": "ova", "number": 1}
        found["seasons"].append({"kind": "ova", "number": 1, "episodes": [[1, 30]]})
        self.assertEqual(library.map_files([["tv", 1, 1, "o.mp4"]], found), [(30, "o.mp4")])

    def test_own_downloads_are_skipped(self):
        self.touch("Anime VOSTFR/Fool Night/Season 1/Fool Night_s1_01.mp4")
        self.db.execute("INSERT INTO downloads (episode_id, library_folder, lang, final_path, link_host, size_bytes, "
                        "downloaded_at) VALUES (1, 'Anime VOSTFR', 'vostfr', ?, 'h', 1, 1)",
                        (str(self.plex / "Anime VOSTFR/Fool Night/Season 1/Fool Night_s1_01.mp4"),))
        library.scan(self.db, self.plex)
        self.assertIsNone(self.db.one("SELECT 1 FROM library_items"))

    def test_owner_actions(self):
        self.build()
        library.scan(self.db, self.plex)
        item = self.db.one("SELECT id FROM library_items WHERE folder = 'mystery'")["id"]
        library.choose(self.db, item, 999)
        row = self.db.one("SELECT * FROM library_items WHERE id = ?", (item,))
        self.assertEqual((row["status"], row["anilist_id"]), ("manual", 999))
        library.fill_manual(self.db, FakeAniList({}))
        self.assertEqual(self.db.one("SELECT title FROM library_items WHERE id = ?", (item,))["title"], "Anime 999")
        library.set_status(self.db, item, "ignored")
        self.assertEqual(self.db.one("SELECT status FROM library_items WHERE id = ?", (item,))["status"], "ignored")
        with self.assertRaises(ValueError):
            library.choose(self.db, 12345, 1)
        for name in ("library.choose", "library.ignore", "library.reset"):          # Approbation
            self.assertIn(name, actions.APPLY)
            self.assertEqual(actions.PERMISSIONS[name], ("manage_client",))
        for name in ("library.scan", "library.delete"):                             # Bibliothèque
            self.assertIn(name, actions.APPLY)
            self.assertEqual(actions.PERMISSIONS[name], ())
            self.assertFalse(actions._allowed({"role": "member", "user_id": 2, "permissions": json.dumps(
                {"manage_client": True, "manage_queue": True})}, name))
            self.assertTrue(actions._allowed({"role": "owner", "user_id": 1, "permissions": "{}"}, name))

    def test_manual_split(self):
        """Approbation : tranches d'épisodes -> œuvres du catalogue (version Kai comprise)."""
        self.build()
        library.scan(self.db, self.plex)
        item = self.db.one("SELECT id FROM library_items WHERE folder = 'a-certain-scientific-railgun'")["id"]
        ranges = [{"kind": "tv", "season": 1, "from": 1, "to": 3, "media_id": -5, "start": 1},
                  {"kind": "tv", "season": 2, "from": 1, "to": 1, "media_id": -5, "start": 4}]
        library.map_item(self.db, {"item_id": item, "franchise_id": 7, "title": "Railgun Kai", "ranges": ranges})
        row = self.db.one("SELECT * FROM library_items WHERE id = ?", (item,))
        self.assertEqual((row["status"], row["anilist_id"], row["title"]), ("manual", None, "Railgun Kai"))
        for bad in ([], [{**ranges[0], "kind": "x"}], [{**ranges[0], "from": 5, "to": 2}], [{**ranges[0], "media_id": 0}]):
            with self.assertRaises(ValueError):
                library.map_item(self.db, {"item_id": item, "ranges": bad})
        asked = []

        def lookup(ids):
            asked.append(ids)
            return {"-5": {"franchise_id": 9, "episodes": [[n, 100 + n] for n in range(1, 5)]}}
        self.assertEqual(library.link_mapped(self.db, lookup), 1)
        self.assertEqual(asked, [[-5]])
        files = {r["episode_id"]: r["path"] for r in self.db.all("SELECT * FROM library_files WHERE item_id = ?", (item,))}
        self.assertEqual(sorted(files), [101, 102, 103, 104])                       # S2E01 -> ép. 4 de la version
        self.assertEqual(files[104], "season 2/railgun s2 01.mp4")
        self.assertEqual(self.db.one("SELECT franchise_id FROM library_items WHERE id = ?", (item,))["franchise_id"], 9)
        self.assertEqual(library.link_mapped(self.db, lookup), 0)                   # déjà lié
        state = library.state(self.db)
        entry = next(i for i in state["library"]["items"] if i["id"] == item)
        self.assertEqual(entry["groups"], [["tv", 1, 1, 3, 3], ["tv", 2, 1, 1, 1]])
        self.assertEqual(entry["mapping"], ranges)
        library.choose(self.db, item, 42)                                            # un ID AniList remplace la répartition
        self.assertIsNone(self.db.one("SELECT mapping_json FROM library_items WHERE id = ?", (item,))["mapping_json"])
        self.assertIn("library.map", actions.APPLY)

    def test_view_includes_own_downloads(self):
        """La page « Bibliothèque » montre aussi les dossiers remplis par ce client."""
        self.build()
        own = self.plex / "Anime VOSTFR/Fool Night/Season 1/Fool Night - S01E02.mp4"
        own.parent.mkdir(parents=True, exist_ok=True)
        own.write_text("", encoding="utf-8")
        self.db.execute("INSERT INTO jobs (episode_id, franchise_id, season_number, episode_number, lang, library_folder, "
                        "status, created_at, updated_at) VALUES (7, 42, 1, 2, 'vostfr', 'Anime VOSTFR', 'done', 0, 0)")
        self.db.execute("INSERT INTO downloads (episode_id, library_folder, lang, final_path, link_host, size_bytes, "
                        "downloaded_at) VALUES (7, 'Anime VOSTFR', 'vostfr', ?, 'h', 1, 1)", (str(own),))
        library.scan(self.db, self.plex)
        view = {e["folder"]: e for e in library.view(self.db, self.plex)}
        self.assertEqual(view["Fool Night"]["franchise_id"], 42)
        self.assertEqual(view["Fool Night"]["files"], [["tv", 1, 2, "Season 1/Fool Night - S01E02.mp4"]])
        self.assertEqual(len(view["a-certain-scientific-railgun"]["files"]), 4)

    def test_delete(self):
        """Supprimer un épisode, puis toute la série ; jamais en dehors du dossier."""
        self.build()
        library.scan(self.db, self.plex)
        base = {"library": "Anime VOSTFR", "folder": "a-certain-scientific-railgun"}
        library.delete(self.db, self.plex, {**base, "paths": ["season 2/railgun s2 01.mp4"]})
        self.assertFalse((self.plex / "Anime VOSTFR/a-certain-scientific-railgun/season 2").exists())  # dossier vide enlevé
        files = json.loads(self.db.one("SELECT files_json FROM library_items WHERE folder = ?", (base["folder"],))["files_json"])
        self.assertEqual(len(files), 3)
        for bad in ({**base, "paths": ["../mystery/season 1/mystery s1 01.mp4"]}, {**base, "folder": ".."},
                    {**base, "paths": []}, {"library": "Anime VOSTFR", "folder": "nope", "paths": "all"}):
            with self.assertRaises(ValueError):
                library.delete(self.db, self.plex, bad)
        self.assertTrue((self.plex / "Anime VOSTFR/mystery/season 1/mystery s1 01.mp4").exists())
        library.delete(self.db, self.plex, {**base, "paths": "all"})
        self.assertFalse((self.plex / "Anime VOSTFR/a-certain-scientific-railgun").exists())
        self.assertIsNone(self.db.one("SELECT 1 FROM library_items WHERE folder = ?", (base["folder"],)))


try:
    from apps.server.core.db import open_server_db
    from apps.server.core.jobs import library_lookup
    SERVER = True
except ImportError:
    SERVER = False


@unittest.skipUnless(SERVER, "dépendances absentes (lancer dans Docker)")
class ServerLookupTest(unittest.TestCase):
    def test_lookup(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = open_server_db(Path(tmp) / "server.db")
            fid = db.execute("INSERT INTO franchises (title, created_at, updated_at) VALUES ('X', 0, 0)").lastrowid
            for media_id, kind, date in ((500, "tv", "2010"), (502, "tv", "2012"), (503, "film", "2011")):
                db.execute("INSERT INTO anilist_media (id, title_romaji, updated_at) VALUES (?, 'X', 0)", (media_id,))
                db.execute("INSERT INTO works (media_id, franchise_id, kind, start_date, created_at, updated_at) "
                           "VALUES (?, ?, ?, ?, 0, 0)", (media_id, fid, kind, date))
            db.execute("INSERT INTO work_episodes (media_id, number) VALUES (502, 1)")
            out = library_lookup(db, [502, 501, "x", True])
            self.assertEqual(list(out), ["502"])
            self.assertEqual(out["502"]["franchise_id"], fid)
            self.assertEqual(out["502"]["matched"], {"kind": "tv", "number": 2})     # 2e saison TV par date
            seasons = {(s["kind"], s["number"]): s for s in out["502"]["seasons"]}
            self.assertEqual(seasons[("tv", 2)]["episodes"][0][0], 1)
            self.assertIn(("film", 1), seasons)


if __name__ == "__main__":
    unittest.main()
