import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kitty_tab_monitor.config import Config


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


if __name__ == "__main__":
    unittest.main()
