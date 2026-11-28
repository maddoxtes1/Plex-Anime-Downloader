import tempfile
import unittest
from pathlib import Path

from apps.shared.naming import (
    DEFAULT_FILE_FORMAT, DEFAULT_FOLDER_FORMAT, PRESETS, EpisodeInfo, NamingError,
    build_path, preview, render_relative, validate_format, validate_library_folder,
)

INFO = EpisodeInfo(series="Fool Night", season=1, episode=2, lang="vf")


class ValidateFormatTest(unittest.TestCase):
    def test_defaults_and_presets_are_valid(self):
        validate_format(DEFAULT_FOLDER_FORMAT, "folder")
        validate_format(DEFAULT_FILE_FORMAT, "file")
        for folder, file in PRESETS.values():
            validate_format(folder, "folder")
            validate_format(file, "file")

    def test_rejections(self):
        cases = [
            ("{series}/../x", "folder", "naming.bad_segment"),
            ("/abs/{series}", "folder", "naming.absolute"),
            ("{series}\\x", "folder", "naming.backslash"),
            ("{series}/{episode}", "file", "naming.slash_in_file"),
            ("{nope}", "folder", "naming.unknown_variable"),
            ("{series:02}", "folder", "naming.padding_on_text"),
            ("{series", "folder", "naming.bad_brace"),
            ("{series}?", "folder", "naming.forbidden_char"),
            ("{series}", "file", "naming.file_needs_episode"),
            ("", "file", "naming.empty"),
            ("a/b/c/d/e/f", "folder", "naming.too_deep"),
        ]
        for fmt, kind, key in cases:
            with self.subTest(fmt=fmt):
                with self.assertRaises(NamingError) as ctx:
                    validate_format(fmt, kind)
                self.assertEqual(ctx.exception.key, key)


class RenderTest(unittest.TestCase):
    def test_default_layout(self):
        path = render_relative(DEFAULT_FOLDER_FORMAT, DEFAULT_FILE_FORMAT, INFO)
        self.assertEqual(str(path), "Fool Night/Season 1/Fool Night_s1_02.mp4")

    def test_user_example(self):
        info = EpisodeInfo(series="Fool Night", season=1, episode=1, episode_title="Titre")
        path = render_relative("{series} S{season}", "{series}_{episode_title}_season_{season}_ep{episode:02}", info)
        self.assertEqual(str(path), "Fool Night S1/Fool Night_Titre_season_1_ep01.mp4")

    def test_empty_variable_removes_its_separator(self):
        path = render_relative("{series}", "{series}_{episode_title}_ep{episode:02}", INFO)
        self.assertEqual(path.name, "Fool Night_ep02.mp4")

    def test_title_with_slash_cannot_create_folder(self):
        info = EpisodeInfo(series="Fate/Zero", season=1, episode=1)
        path = render_relative(DEFAULT_FOLDER_FORMAT, DEFAULT_FILE_FORMAT, info)
        self.assertEqual(path.parts[0], "Fate Zero")

    def test_traversal_in_title_is_neutralised(self):
        info = EpisodeInfo(series="..", season=1, episode=1)
        with self.assertRaises(NamingError):
            render_relative(DEFAULT_FOLDER_FORMAT, DEFAULT_FILE_FORMAT, info)

    def test_windows_reserved_name(self):
        info = EpisodeInfo(series="CON", season=1, episode=1)
        self.assertEqual(render_relative("{series}", "{series}_{episode}", info).parts[0], "CON_")

    def test_preview(self):
        self.assertEqual(preview(DEFAULT_FOLDER_FORMAT, DEFAULT_FILE_FORMAT),
                         "anime_vf/Fool Night/Season 1/Fool Night_s1_05.mp4")


class BuildPathTest(unittest.TestCase):
    def test_stays_under_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            final = build_path(root, "anime_vf", DEFAULT_FOLDER_FORMAT, DEFAULT_FILE_FORMAT, INFO)
            self.assertIn(root.resolve(), final.parents)
            self.assertEqual(final.name, "Fool Night_s1_02.mp4")

    def test_library_folder_must_be_one_segment(self):
        for bad in ("../x", "a/b", "a\\b", "", "  "):
            with self.subTest(bad=bad):
                with self.assertRaises(NamingError):
                    validate_library_folder(bad)


if __name__ == "__main__":
    unittest.main()
