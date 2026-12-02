"""D53 : OAV, films et spéciaux côté client (bibliothèques, rangement)."""
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

from apps.shared.config_schema import ConfigError, accepts, library_formats, validate_config
from apps.shared.naming import EpisodeInfo, NamingError, build_path, render_relative, validate_format


def config(*libraries):
    cfg, _ = validate_config({"libraries": list(libraries)})
    return cfg


SERIES_LIB = {"name": "Anime", "folder": "anime", "langs": ["vostfr"], "categories": ["tv", "ova"]}
FILM_LIB = {"name": "Films", "folder": "films", "langs": ["vostfr", "vf"], "categories": ["film"]}


class ConfigTest(unittest.TestCase):
    def test_old_library_takes_everything(self):
        cfg = config({"name": "A", "folder": "a", "langs": ["vf"]})
        lib = cfg["libraries"][0]
        self.assertEqual((lib["categories"], lib["ova_mode"]), (["tv", "ova", "film"], "season"))
        self.assertTrue(accepts(lib, "vf", "film") and accepts(lib, "vf", "special"))

    def test_bad_values(self):
        for bad in ({"categories": []}, {"categories": ["tv", "porn"]}, {"ova_mode": "x"},
                    {"film_file_format": "{oops}"}, {"ova_file_format": "{series} {part}"}):  # OAV : {episode} requis
            with self.assertRaises(ConfigError, msg=bad):
                config({"name": "A", "folder": "a", "langs": ["vf"], **bad})

    def test_categories(self):
        cfg = config(SERIES_LIB, FILM_LIB)
        series, films = cfg["libraries"]
        self.assertTrue(accepts(series, "vostfr", "special"))       # un spécial va avec les OAV
        self.assertFalse(accepts(series, "vostfr", "film"))
        self.assertFalse(accepts(films, "vostfr", "tv"))


class NamingTest(unittest.TestCase):
    OVA = EpisodeInfo(series="Shakugan no Shana", season=1, episode=2, part="OAV 1", title="Shakugan no Shana S")
    FILM = EpisodeInfo(series="Shakugan no Shana", season=1, episode=1, part="Film 1",
                       title="Shakugan no Shana: The Movie", year=2007)

    def test_ova_in_series_folder_or_alone(self):
        cfg = config(SERIES_LIB)
        lib = cfg["libraries"][0]
        folder, file, kind = library_formats(cfg, lib, "ova")
        self.assertEqual(str(render_relative(folder, file, self.OVA, kind)),
                         "Shakugan no Shana/OAV 1/Shakugan no Shana - OAV 1 - 02.mp4")
        lib = dict(lib, ova_mode="series")
        folder, file, kind = library_formats(cfg, lib, "ova")
        self.assertEqual(str(render_relative(folder, file, self.OVA, kind)),
                         "Shakugan no Shana S/Season 01/Shakugan no Shana S - S01E02.mp4")

    def test_film(self):
        cfg = config(FILM_LIB)
        folder, file, kind = library_formats(cfg, cfg["libraries"][0], "film")
        self.assertEqual(str(render_relative(folder, file, self.FILM, kind)),
                         "Shakugan no Shana The Movie (2007)/Shakugan no Shana The Movie (2007).mp4")
        # Anime-Sama met plusieurs films dans un panneau « Films » : pas d'écrasement.
        second = EpisodeInfo(series="X", season=1, episode=2, part="Film 1", title="X Films", year=2010)
        self.assertTrue(str(render_relative(folder, file, second, kind)).endswith("X Films (2010) - 02.mp4"))
        with self.assertRaises(NamingError):
            validate_format("{title}", "file")                       # une série a toujours besoin de {episode}
        validate_format("{title}", "film_file")

    def test_tv_unchanged(self):
        cfg = config(SERIES_LIB)
        folder, file, kind = library_formats(cfg, cfg["libraries"][0], "tv")
        self.assertEqual((folder, file), (cfg["default_folder_format"], cfg["default_file_format"]))
        with tempfile.TemporaryDirectory() as root:
            path = build_path(Path(root), "anime", folder, file, EpisodeInfo(series="S", season=1, episode=3), kind)
            self.assertEqual(path.name, "S_s1_03.mp4")


try:
    from apps.client.core import actions
    from apps.client.core.db import open_client_db, save_config
    from apps.client.jobs.worker import JobQueue
    READY = True
except ImportError:
    READY = False


@unittest.skipUnless(READY, "dépendances absentes (lancer dans Docker)")
class ClientTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.db = open_client_db(self.root / "client.db")
        save_config(self.db, {"libraries": [SERIES_LIB, FILM_LIB]})

    def tearDown(self):
        self.tmp.cleanup()

    def test_library_for_kind(self):
        from apps.client.core.db import load_config
        _, cfg = load_config(self.db)
        self.assertEqual(actions.library_for(cfg, "vostfr", "", "tv"), "anime")
        self.assertEqual(actions.library_for(cfg, "vostfr", "anime", "film"), "films")   # pas de films dans « anime »
        with self.assertRaises(actions.ActionError):
            actions.library_for(cfg, "vf", "", "tv")                                     # aucune séries en VF

    def test_offer_routes_by_kind(self):
        # Franchise suivie en entier avec films et OAV (dans « anime ») : son film part dans « films ».
        self.db.execute("INSERT INTO watchlist (franchise_id, media_id, lang, library_folder, mode, title_cache, "
                        "include_films, include_ova, added_by, added_at) VALUES (1, NULL, 'vostfr', 'anime', 'auto', "
                        "'S', 1, 1, 1, ?)", (int(time.time()),))
        queue = JobQueue(self.db, self.root / "plex", self.root / "tmp", emit=lambda *a, **k: None)
        base = {"franchise_id": 1, "season_number": 1, "lang": "vostfr", "series_title": "Shana", "episode_title": "",
                "year": 2005, "season_title": "Shana Movie", "season_year": 2007}
        film = dict(base, id=10, media_id=5, episode_number=1, season_kind="film", season_label="Film 1")
        job_id = queue.offer(film, [{"id": 1, "url": "https://video.sibnet.ru/x", "host": "video.sibnet.ru"}])
        job = self.db.one("SELECT * FROM jobs WHERE id = ?", (job_id,))
        self.assertEqual(job["library_folder"], "films")
        from apps.client.core.db import load_config
        _, cfg = load_config(self.db)
        path = queue._final_path(job, film, cfg)
        self.assertEqual(path.relative_to((self.root / "plex").resolve()).as_posix(),
                         "films/Shana Movie (2007)/Shana Movie (2007).mp4")
        # OAV : « anime » accepte les OAV -> rangé dans le dossier de la série.
        ova = dict(base, id=11, media_id=6, episode_number=2, season_kind="ova", season_label="OAV 1",
                   season_title="Shana S")
        job = self.db.one("SELECT * FROM jobs WHERE id = ?", (queue.offer(ova, [{"id": 2, "url": "u", "host": "h"}]),))
        self.assertEqual(queue._final_path(job, ova, cfg).relative_to((self.root / "plex").resolve()).as_posix(),
                         "anime/Shana/OAV 1/Shana - OAV 1 - 02.mp4")
        # Un spécial en VF : aucune bibliothèque OAV en VF -> pas de job.
        self.assertIsNone(queue.offer(dict(ova, id=12, lang="vf"), [{"id": 3, "url": "u", "host": "h"}]))
        # Sans la case « films » : le film de la franchise n'est pas téléchargé.
        self.db.execute("UPDATE watchlist SET include_films = 0")
        self.assertIsNone(queue.offer(dict(film, id=13), [{"id": 4, "url": "u", "host": "h"}]))

    def test_episode_selection(self):
        """Popup « Ajouter » : une œuvre avec une sélection d'épisodes ne prend que ceux-là ; une
        nouvelle sélection s'ajoute à l'ancienne."""
        from apps.client.core.db import load_config
        _, cfg = load_config(self.db)
        item = actions._watchlist_item({"franchise_id": 1, "media_id": 7, "lang": "vostfr", "mode": "once",
                                        "episodes": [3, 1, 3], "title": "S"}, cfg)
        self.assertEqual(item["episodes"], "[1, 3]")
        actions._watchlist_put(self.db, item, 1)
        actions._watchlist_put(self.db, dict(item, episodes="[5]"), 1)
        self.assertEqual(self.db.one("SELECT episodes FROM watchlist")["episodes"], "[1, 3, 5]")
        for bad in ({"episodes": []}, {"episodes": ["1"]}, {"media_id": None}):
            with self.assertRaises(actions.ActionError):
                actions._watchlist_item({"franchise_id": 1, "media_id": 7, "lang": "vostfr", "episodes": [1],
                                         "title": "S", **bad}, cfg)
        queue = JobQueue(self.db, self.root / "plex", self.root / "tmp", emit=lambda *a, **k: None)
        base = {"franchise_id": 1, "media_id": 7, "season_number": 1, "lang": "vostfr", "series_title": "Shana",
                "episode_title": "", "year": 2005, "season_kind": "tv"}
        link = [{"id": 1, "url": "u", "host": "h"}]
        self.assertIsNotNone(queue.offer(dict(base, id=31, episode_number=3), link))
        self.assertIsNone(queue.offer(dict(base, id=32, episode_number=2), link))
        # La franchise suivie en entier prend le reste.
        self.db.execute("INSERT INTO watchlist (franchise_id, media_id, lang, library_folder, mode, title_cache, "
                        "added_by, added_at) VALUES (1, NULL, 'vostfr', 'anime', 'auto', 'S', 1, 0)")
        self.assertIsNotNone(queue.offer(dict(base, id=33, episode_number=2), link))


    def test_reason_and_progress_from_mp4mdl(self):
        """mp4mdl 0.2.0 : la raison de l'échec part au serveur (vote juste) ; l'avancement est envoyé."""
        self.db.execute("INSERT INTO watchlist (franchise_id, media_id, lang, library_folder, mode, title_cache, "
                        "added_by, added_at) VALUES (1, NULL, 'vostfr', 'anime', 'auto', 'S', 1, 0)")
        sent = []
        calls = []

        def downloader(download_path, final_path, url, logger, progress=None):
            calls.append(url)
            if "dead" in url:
                return False, "not_found"
            if "net" in url:
                return False, "network"
            progress({"stage": "download", "percent": 50.0})
            Path(final_path).write_bytes(b"x")
            return True, None

        queue = JobQueue(self.db, self.root / "plex", self.root / "tmp",
                         emit=lambda kind, **fields: sent.append((kind, fields)), downloader=downloader)
        episode = {"id": 20, "franchise_id": 1, "media_id": 9, "season_number": 1, "episode_number": 1,
                   "lang": "vostfr", "series_title": "Shana", "episode_title": "", "year": 2005, "season_kind": "tv"}
        links = [{"id": 1, "url": "https://x/dead", "host": "h"}, {"id": 2, "url": "https://x/net", "host": "h"},
                 {"id": 3, "url": "https://x/ok", "host": "h"}]
        job_id = queue.offer(episode, links)
        self.assertEqual(queue.run_job(self.db.one("SELECT * FROM jobs WHERE id = ?", (job_id,))), "done")
        results = [f for kind, f in sent if kind == "link_result"]
        self.assertEqual(results, [{"link_id": 1, "ok": False, "reason": "not_found"},
                                   {"link_id": 2, "ok": False, "reason": "network"}, {"link_id": 3, "ok": True}])
        self.assertIn(50.0, [f.get("percent") for kind, f in sent if kind == "job_status"])

    def test_fake_video_is_refused(self):
        """Un lecteur envoie un clip « temporairement indisponible » : refusé, lien noté no_video,
        le lien suivant est essayé."""
        self.db.execute("INSERT INTO watchlist (franchise_id, media_id, lang, library_folder, mode, title_cache, "
                        "added_by, added_at) VALUES (1, NULL, 'vostfr', 'anime', 'auto', 'S', 1, 0)")
        sent = []

        def downloader(download_path, final_path, url, logger, progress=None):
            Path(final_path).write_bytes(b"clip" if "sendvid" in url else b"episode")
            return True, None

        queue = JobQueue(self.db, self.root / "plex", self.root / "tmp",
                         emit=lambda kind, **fields: sent.append((kind, fields)), downloader=downloader,
                         verify=lambda path: "fausse vidéo" if path.read_bytes() == b"clip" else None)
        episode = {"id": 21, "franchise_id": 1, "media_id": 9, "season_number": 1, "episode_number": 2,
                   "lang": "vostfr", "series_title": "Shana", "episode_title": "", "year": 2005, "season_kind": "tv"}
        job_id = queue.offer(episode, [{"id": 1, "url": "https://sendvid.com/x", "host": "sendvid.com"},
                                       {"id": 2, "url": "https://video.sibnet.ru/y", "host": "video.sibnet.ru"}])
        self.assertEqual(queue.run_job(self.db.one("SELECT * FROM jobs WHERE id = ?", (job_id,))), "done")
        self.assertEqual([f for kind, f in sent if kind == "link_result"],
                         [{"link_id": 1, "ok": False, "reason": "no_video"}, {"link_id": 2, "ok": True}])
        final = self.db.one("SELECT final_path FROM downloads")["final_path"]
        self.assertEqual(Path(final).read_bytes(), b"episode")

    def test_video_problem(self):
        from apps.client.jobs import video_check
        clip = self.root / "clip.mp4"
        clip.write_bytes(b"clip")
        with mock.patch.dict(video_check.PLACEHOLDERS, {video_check._sha256(clip): "test"}),                 mock.patch.dict("sys.modules", {"mp4mdl": None}):
            self.assertIn("fausse vidéo", video_check.video_problem(clip))
        with mock.patch.object(video_check, "_duration", return_value=5.0), mock.patch.dict("sys.modules", {"mp4mdl": None}):
            self.assertIn("trop courte", video_check.video_problem(clip))
        with mock.patch.object(video_check, "_duration", return_value=1400.0), mock.patch.dict("sys.modules", {"mp4mdl": None}):
            self.assertIsNone(video_check.video_problem(clip))


if __name__ == "__main__":
    unittest.main()
