import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from youtube_cli.config import (
    clear_lastfm_api_key,
    config_path,
    load_config,
)
from youtube_cli.recommendations import ListenBrainzRecommendationProvider, build_recommendation_providers


class ConfigTests(unittest.TestCase):
    def test_config_path_uses_xdg_config_home(self) -> None:
        path = config_path({"XDG_CONFIG_HOME": "/tmp/example-config"})

        self.assertEqual(path, Path("/tmp/example-config/youtube-cli/config.ini"))

    def test_config_path_allows_explicit_override(self) -> None:
        path = config_path(
            {
                "XDG_CONFIG_HOME": "/tmp/ignored",
                "YOUTUBE_CLI_CONFIG_FILE": "/tmp/custom.ini",
            }
        )

        self.assertEqual(path, Path("/tmp/custom.ini"))

    def test_legacy_key_can_be_cleared_without_removing_other_settings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.ini"
            path.write_text("[lastfm]\napi_key = saved-key\n\n[other]\nexample = 100%\n")

            self.assertTrue(clear_lastfm_api_key(path))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            config = load_config(path)
            self.assertFalse(config.has_section("lastfm"))
            self.assertEqual(config.get("other", "example"), "100%")
            self.assertFalse(clear_lastfm_api_key(path))

    def test_listenbrainz_is_default_and_replaces_legacy_setting(self) -> None:
        for env in ({}, {"YOUTUBE_CLI_RECOMMENDER": "lastfm,youtube", "LASTFM_API_KEY": "obsolete"}):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                providers = build_recommendation_providers(verbose=False)
                self.assertEqual(len(providers), 1)
                self.assertIsInstance(providers[0], ListenBrainzRecommendationProvider)

    def test_youtube_only_setting_disables_listenbrainz(self) -> None:
        with patch.dict(os.environ, {"YOUTUBE_CLI_RECOMMENDER": "youtube"}, clear=True):
            self.assertEqual(build_recommendation_providers(verbose=False), [])


if __name__ == "__main__":
    unittest.main()
