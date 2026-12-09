import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kitty_tab_monitor.__main__ import build_parser, main, make_logger
from kitty_tab_monitor.config import Config
from kitty_tab_monitor.locking import FileLock


class CliTests(unittest.TestCase):
    def setUp(self):
        self.parser = build_parser("config.json")

    def test_keep_awake_defaults_to_config(self):
        args = self.parser.parse_args([])

        self.assertIsNone(args.keep_awake)
        self.assertIsNone(args.keep_awake_lease_seconds)
        self.assertIsNone(args.auto_mode_fallback_seconds)
        self.assertIsNone(args.auto_mode)

    def test_auto_mode_fallback_override(self):
        args = self.parser.parse_args(["--auto-mode-fallback-seconds", "90"])

        self.assertEqual(args.auto_mode_fallback_seconds, 90.0)

    def test_auto_mode_command_line_overrides(self):
        self.assertTrue(self.parser.parse_args(["--auto-mode"]).auto_mode)
        self.assertFalse(self.parser.parse_args(["--no-auto-mode"]).auto_mode)

    def test_keep_awake_command_line_overrides(self):
        args = self.parser.parse_args(
            ["--keep-awake", "--keep-awake-lease-seconds", "120"]
        )

        self.assertTrue(args.keep_awake)
        self.assertEqual(args.keep_awake_lease_seconds, 120.0)

    def test_no_keep_awake_override(self):
        args = self.parser.parse_args(["--no-keep-awake"])

        self.assertFalse(args.keep_awake)

    def test_lease_must_be_positive(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.parser.parse_args(["--keep-awake-lease-seconds", "0"])

    def test_positive_seconds_rejects_non_number(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.parser.parse_args(["--keep-awake-lease-seconds", "ten"])


class MonitorOwnershipTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "monitor.lock"
        self.config = Config(openai_api_key="test-value")
        self.mon = Mock()
        self.mon.rc.socket = "unix:/tmp/kitty-test"
        self.log = Mock()
        patches = (
            patch.object(sys, "argv", ["kitty-tab-monitor", "--once"]),
            patch("kitty_tab_monitor.__main__.Config.load", return_value=self.config),
            patch("kitty_tab_monitor.__main__.Monitor", return_value=self.mon),
            patch("kitty_tab_monitor.__main__.make_logger", return_value=self.log),
            patch("kitty_tab_monitor.__main__.monitor_lock_path", return_value=self.path),
        )
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def assert_lock_available(self):
        replacement = FileLock(str(self.path))
        try:
            self.assertTrue(replacement.acquire())
        finally:
            replacement.release()

    def test_duplicate_monitor_exits_before_any_tick_or_action(self):
        owner = FileLock(str(self.path))
        self.assertTrue(owner.acquire())
        try:
            main()
            self.mon.tick.assert_not_called()
            self.mon.run.assert_not_called()
            self.assertIn("already running", self.log.call_args.args[0])
            self.assertIn("without sending any keys", self.log.call_args.args[0])
        finally:
            owner.release()

    def test_once_holds_lock_during_tick_and_releases_afterwards(self):
        def tick():
            contender = FileLock(str(self.path))
            self.assertFalse(contender.acquire())
        self.mon.tick.side_effect = tick

        main()

        self.mon.tick.assert_called_once_with()
        self.assert_lock_available()

    def test_polling_loop_holds_lock_until_interrupt(self):
        def run():
            contender = FileLock(str(self.path))
            self.assertFalse(contender.acquire())
            raise KeyboardInterrupt
        self.mon.run.side_effect = run
        with patch.object(sys, "argv", ["kitty-tab-monitor"]):
            main()
        self.log.assert_called_with("stopped")
        self.mon.awake.close.assert_called_once_with()
        self.assert_lock_available()

    def test_tick_exception_releases_lock(self):
        self.mon.tick.side_effect = RuntimeError("test failure")
        with self.assertRaisesRegex(RuntimeError, "test failure"):
            main()
        self.mon.awake.close.assert_called_once_with()
        self.assert_lock_available()

    def test_socket_discovery_happens_before_locking(self):
        self.mon.rc.socket = ""
        self.mon.rc._discover_socket.return_value = "unix:/tmp/kitty-auto"

        main()

        self.mon.rc._discover_socket.assert_called_once_with()
        self.assertEqual(self.mon.rc.socket, "unix:/tmp/kitty-auto")
        self.assertEqual(self.config.kitty_socket, "unix:/tmp/kitty-auto")

    def test_dry_run_can_inspect_without_claiming_action_ownership(self):
        self.config.dry_run = True
        with patch("kitty_tab_monitor.__main__.FileLock") as lock:
            main()
        lock.assert_not_called()
        self.mon.tick.assert_called_once_with()


class LoggerTests(unittest.TestCase):
    @patch("kitty_tab_monitor.__main__.time.strftime", return_value="2026-09-01 12:00:00")
    def test_console_has_blank_line_but_file_does_not(self, _strftime):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "monitor.log"
            config = SimpleNamespace(log_path=lambda: path)
            output = io.StringIO()

            with contextlib.redirect_stdout(output):
                make_logger(config)("example")

            expected = "2026-09-01 12:00:00 example"
            self.assertEqual(output.getvalue(), expected + "\n\n")
            self.assertEqual(path.read_text(), expected + "\n")


if __name__ == "__main__":
    unittest.main()
