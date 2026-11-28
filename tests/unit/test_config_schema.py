import unittest

from apps.shared.config_schema import ConfigError, default_config, validate_config


class ConfigTest(unittest.TestCase):
    def test_empty_gives_defaults(self):
        config, warnings = validate_config({})
        self.assertEqual(config, default_config())
        self.assertEqual(warnings, [])

    def test_unknown_key_is_a_warning(self):
        _, warnings = validate_config({"speed_limit": 3})
        self.assertEqual(warnings, ["config.unknown_key:speed_limit"])

    def test_library(self):
        config, _ = validate_config({"libraries": [
            {"name": "Anime VF", "folder": "anime_vf", "langs": ["vf"]},
            {"name": "Mix", "folder": "anime_mix", "langs": ["vf", "vostfr"],
             "file_format": "{series} E{episode:02}"},
        ]})
        self.assertEqual(config["libraries"][1]["file_format"], "{series} E{episode:02}")
        self.assertIsNone(config["libraries"][0]["folder_format"])

    def test_rejections(self):
        bad = [
            {"max_parallel_downloads": 0},
            {"max_parallel_downloads": True},
            {"schedule": {"enabled": True, "start": "25:00", "end": "07:00"}},
            {"libraries": [{"name": "x", "folder": "../etc", "langs": ["vf"]}]},
            {"libraries": [{"name": "x", "folder": "a", "langs": ["klingon"]}]},
            {"libraries": [{"name": "x", "folder": "a", "langs": ["vf"], "folder_format": "../x"}]},
            {"libraries": [{"name": "x", "folder": "a", "langs": ["vf"]},
                           {"name": "y", "folder": "A", "langs": ["vf"]}]},
            {"default_file_format": "{series}"},
        ]
        for raw in bad:
            with self.subTest(raw=raw):
                with self.assertRaises(ConfigError):
                    validate_config(raw)


if __name__ == "__main__":
    unittest.main()
