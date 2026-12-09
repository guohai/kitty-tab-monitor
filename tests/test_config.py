import os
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

    def test_configured_prompt_uses_dynamic_auto_mode_policy(self):
        project_config = Path(__file__).resolve().parent.parent / "config.json"

        with patch.dict(os.environ, {}, clear=True):
            config = Config.load(str(project_config))

        self.assertFalse(config.auto_mode)
        self.assertIn("{auto_mode_policy}", config.system_prompt)
        self.assertIn('"always allow"/"don\'t ask again"', config.system_prompt)
        self.assertIn("choose the persistent approval", config.system_prompt)
        self.assertIn("does not make an unsafe current command safe", config.system_prompt)
        self.assertIn(
            "A prompt may be written in any language",
            config.system_prompt,
        )
        self.assertIn("Japanese, and Korean", config.system_prompt)
        self.assertIn("Apply identical safety rules regardless of language", config.system_prompt)
        self.assertIn("bottom-most Claude input line", config.system_prompt)
        self.assertIn("ghost suggestion", config.system_prompt)
        self.assertIn("cursor-confirmed Claude ghost suggestion", config.system_prompt)
        self.assertIn("from the user or anyone else", config.system_prompt)
        self.assertIn("Never invent a completion report", config.system_prompt)
        self.assertIn("all required prerequisites", config.system_prompt)
        self.assertIn("A failed tool call is not completion", config.system_prompt)
        self.assertIn("command begins above captured screen", config.system_prompt)
        self.assertIn("Never claim the full command is visible", config.system_prompt)
        self.assertIn("ordinary test artifacts under an OS temporary directory", config.system_prompt)
        self.assertIn("relative paths after `cd`", config.system_prompt)
        self.assertIn("`adb pull`", config.system_prompt)
        self.assertIn("does not upload data or mutate the device", config.system_prompt)
        self.assertIn("Any narrowly matched name-based kill", config.system_prompt)
        self.assertIn("`pkill -f adbproxy.py`", config.system_prompt)
        self.assertIn("only an example, not an allowlisted name", config.system_prompt)
        self.assertIn("cleanup of matching temporary artifacts", config.system_prompt)
        self.assertIn("Generic runtime names such as", config.system_prompt)
        self.assertIn("Restarting a user-scoped service", config.system_prompt)
        self.assertIn("system-wide service restart", config.system_prompt)


if __name__ == "__main__":
    unittest.main()
