import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kitty_tab_monitor.config import Config, monitor_key_problem


class ConfigTests(unittest.TestCase):
    def test_keep_awake_is_disabled_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            config = Config.load()

        self.assertFalse(config.keep_awake)
        self.assertFalse(config.auto_mode)
        self.assertEqual(config.auto_mode_fallback_seconds, 120.0)

    def test_environment_can_enable_keep_awake(self):
        with patch.dict(os.environ, {"KTM_KEEP_AWAKE": "1"}, clear=True):
            config = Config.load()

        self.assertTrue(config.keep_awake)

    def test_environment_can_override_auto_mode_fallback(self):
        with patch.dict(
            os.environ, {"KTM_AUTO_MODE_FALLBACK_SECONDS": "75"}, clear=True
        ):
            config = Config.load()

        self.assertEqual(config.auto_mode_fallback_seconds, 75.0)

    def test_environment_can_enable_auto_mode_preference(self):
        with patch.dict(os.environ, {"KTM_AUTO_MODE": "true"}, clear=True):
            config = Config.load()

        self.assertTrue(config.auto_mode)

    def test_language_extensions_default_to_empty(self):
        with patch.dict(os.environ, {}, clear=True):
            config = Config.load()

        self.assertEqual(config.extra_decision_patterns, [])
        self.assertEqual(config.extra_password_patterns, [])
        self.assertEqual(config.extra_running_patterns, [])
        self.assertEqual(config.extra_continuation_values, [])

    def test_local_approval_rules_follow_the_selected_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "custom.json"
            path.write_text('{"system_prompt": ["Custom policy.", "Another line."]}')
            (root / "approval-rules.local.md").write_text("- Review deployment approvals manually.")

            config = Config.load(str(path))

        self.assertEqual(config.system_prompt, "Custom policy.\nAnother line.")
        self.assertEqual(config.local_approval_rules, "- Review deployment approvals manually.")

    def test_local_approval_rules_are_optional(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Config.load(str(Path(directory) / "config.json"))

        self.assertEqual(config.system_prompt, "")
        self.assertEqual(config.local_approval_rules, "")

    def load_with_env(self, dotenv, environ=None):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text("{}")
            (Path(directory) / ".env").write_text(dotenv)
            with patch.dict(os.environ, environ or {}, clear=True):
                return Config.load(str(path))

    def test_monitor_endpoint_uses_ktm_names(self):
        config = self.load_with_env("KTM_API_KEY=k\nKTM_BASE_URL=https://gw.example/v1\nKTM_MODEL=m\n")
        self.assertEqual((config.api_key, config.base_url, config.model),
                         ("k", "https://gw.example/v1", "m"))
        self.assertEqual(monitor_key_problem(config, {}), "")

    def test_monitor_and_assistant_share_one_default_model(self):
        config = self.load_with_env("")
        self.assertEqual((config.model, config.assistant_model), ("gpt-6.2-sol", "gpt-6.2-sol"))

    def test_old_names_left_in_dotenv_stop_the_monitor(self):
        # Renaming only the key would send it to the default address.
        config = self.load_with_env("KTM_API_KEY=k\nOPENAI_BASE_URL=https://gw.example/v1\n")
        self.assertEqual(config.base_url, "https://api.openai.com/v1")
        self.assertEqual(monitor_key_problem(config, {}),
                         "rename OPENAI_BASE_URL to KTM_BASE_URL in .env; the old names are no longer read")
        config = self.load_with_env("OPENAI_API_KEY=k\nOPENAI_BASE_URL=https://gw.example/v1\n")
        self.assertEqual(config.api_key, "")
        self.assertIn("OPENAI_API_KEY to KTM_API_KEY, OPENAI_BASE_URL to KTM_BASE_URL",
                      monitor_key_problem(config, {}))
        both = self.load_with_env("OPENAI_API_KEY=old\nKTM_API_KEY=k\nKTM_BASE_URL=https://gw.example/v1\n"
                                  "OPENAI_BASE_URL=https://old.example/v1\n")
        self.assertEqual(monitor_key_problem(both, {}), "")
        self.assertEqual(both.api_key, "k")

    def test_old_field_names_in_config_json_stop_the_monitor(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "custom.json"
            path.write_text('{"openai_base_url": "https://gw.example/v1"}')
            (Path(directory) / ".env").write_text("KTM_API_KEY=k\n")
            with patch.dict(os.environ, {}, clear=True):
                config = Config.load(str(path))
        self.assertEqual(config.base_url, "https://api.openai.com/v1")
        self.assertEqual(monitor_key_problem(config, {}),
                         "rename openai_base_url to base_url in custom.json; the old names are no longer read")

    def test_other_tools_openai_variables_are_ignored(self):
        environ = {"OPENAI_API_KEY": "someone-else", "OPENAI_BASE_URL": "https://other.example/v1"}
        config = self.load_with_env("", environ)
        self.assertEqual((config.api_key, config.base_url), ("", "https://api.openai.com/v1"))
        self.assertEqual(monitor_key_problem(config, environ),
                         "KTM_API_KEY not set (.env, env, or config); OPENAI_API_KEY is no longer read")


if __name__ == "__main__":
    unittest.main()
