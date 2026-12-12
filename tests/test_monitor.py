import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from kitty_tab_monitor import __build_date__, __version__
from kitty_tab_monitor.detector import WindowState, signature
from kitty_tab_monitor.monitor import Monitor


class FakeRC:
    def __init__(self, send_ok=True, send_error=None):
        self.send_ok = send_ok
        self.send_error = send_error
        self.sent = []
        self.screen_text = "prompt"

    def send_text(self, window_id, payload):
        self.sent.append((window_id, payload))
        if self.send_error:
            raise self.send_error
        return self.send_ok

    def get_text(self, _window_id, extent="screen"):
        return self.screen_text


def make_config(**overrides):
    values = {
        "kitty_socket": "",
        "kitty_rc_password": "",
        "stable_polls": 2,
        "capture_lines": 40,
        "auto_mode_fallback_seconds": 120.0,
        "keep_awake": False,
        "keep_awake_lease_seconds": 600.0,
        "send_denylist": [],
        "window_title_include": [],
        "window_title_exclude": [],
        "extra_decision_patterns": [],
        "extra_password_patterns": [],
        "extra_running_patterns": [],
        "extra_continuation_values": [],
        "max_send_len": 120,
        "max_actions_per_min": 6,
        "min_confidence": 0.55,
        "dry_run": False,
        "auto_mode": False,
        "model": "test-model",
        "poll_interval": 1.0,
        "action_cooldown": 8.0,
        "require_heuristic": True,
        "skip_password_prompts": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class MonitorActionTests(unittest.TestCase):
    decision = {
        "is_waiting": True,
        "action": "type",
        "text_to_send": "1",
        "press_enter": True,
        "confidence": 0.9,
        "reason": "Best routine choice",
    }

    def make_monitor(self, send_ok=True, send_error=None, logger=None):
        monitor = Monitor(make_config(), logger or (lambda _message: None))
        monitor.rc = FakeRC(send_ok=send_ok, send_error=send_error)
        return monitor

    @patch("kitty_tab_monitor.monitor.time.sleep")
    def test_retry_types_text_then_sends_native_enter(self, sleep):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        before = self.codex_capacity_placeholder_screen()
        after = before.replace("Ask Codex to do anything", "retry")
        monitor.rc.send_text.return_value = True
        monitor.rc.send_key.return_value = True
        monitor.rc.get_text.return_value = after
        monitor.rc.get_text_with_cursor.return_value = (after, (5, 8))
        transport = Mock()
        transport.attach_mock(monitor.rc.send_text, "text")
        transport.attach_mock(sleep, "settle")
        transport.attach_mock(monitor.rc.get_text_with_cursor, "cursor")
        transport.attach_mock(monitor.rc.get_text, "screen")
        transport.attach_mock(monitor.rc.send_key, "key")

        self.assertTrue(monitor._submit_retry(11, before))

        self.assertEqual(transport.mock_calls, [
            call.text(11, "retry"),
            call.settle(0.25),
            call.cursor(11, preserve_wrapped_lines=True),
            call.screen(11, extent="screen"),
            call.key(11, "enter"),
        ])
        monitor.rc.focus_tab.assert_not_called()
        monitor.rc.focus_window.assert_not_called()

    @patch("kitty_tab_monitor.monitor.time.sleep")
    def test_retry_submits_when_typing_hides_codex_shortcuts_hint(self, _sleep):
        before = self.codex_capacity_placeholder_screen()
        after = before.replace("Ask Codex to do anything", "retry").replace(
            "  ? for shortcuts · 2 warnings · f2 to view",
            "  \u26a0 2 warnings · f2 to view",
        )
        monitor = self.make_monitor()
        monitor.rc = Mock()
        monitor.rc.send_text.return_value = True
        monitor.rc.send_key.return_value = True
        monitor.rc.get_text.return_value = after
        monitor.rc.get_text_with_cursor.return_value = (after, (5, 8))

        self.assertTrue(monitor._submit_retry(11, before))

        monitor.rc.send_text.assert_called_once_with(11, "retry")
        monitor.rc.send_key.assert_called_once_with(11, "enter")
        monitor.rc.focus_tab.assert_not_called()
        monitor.rc.focus_window.assert_not_called()

    @patch("kitty_tab_monitor.monitor.time.sleep")
    def test_retry_submits_when_status_rows_change_but_task_does_not(self, _sleep):
        before = self.codex_capacity_placeholder_screen().replace(
            "\n\n› Ask", "\n1 background terminal running · /ps to view · /stop to close\n› Ask",
        )
        after = before.replace("Ask Codex to do anything", "retry").replace(
            "1 background terminal running", "2 background terminals running",
        ).replace("19:17", "19:18").replace(
            "  ? for shortcuts · 2 warnings · f2 to view", "",
        )
        monitor = self.make_monitor()
        monitor.rc = Mock()
        monitor.rc.send_text.return_value = True
        monitor.rc.send_key.return_value = True
        monitor.rc.get_text.return_value = after
        monitor.rc.get_text_with_cursor.return_value = (after, (5, 8))

        self.assertTrue(monitor._submit_retry(11, before))
        monitor.rc.send_key.assert_called_once_with(11, "enter")

    @patch("kitty_tab_monitor.monitor.time.sleep")
    def test_retry_waits_for_remote_draft_and_accepts_composer_redraw(self, sleep):
        before = (
            "Older transcript row\n"
            "Inspect the app\n"
            "● API Error: 500 Dedicated Claude account is unavailable (not_schedulable). "
            "This is a server-side issue, usually temporary.\n"
            "────────────\n"
            "❯ \n"
            "────────────\n"
            "auto mode on (shift+tab to cycle) · ← for agents\n"
            "[work] 0:claude* 1:zsh- 19:17"
        )
        after = before.split("\n", 1)[1].replace("❯ ", "❯ retry").replace(
            "auto mode on (shift+tab to cycle) · ← for agents", "auto mode on",
        ).replace("────────────", "──────────────").replace("19:17", "19:18")
        monitor = self.make_monitor()
        monitor.rc = Mock()
        monitor.rc.send_text.return_value = True
        monitor.rc.send_key.return_value = True
        monitor.rc.get_text_with_cursor.side_effect = [(before, (5, 3)), (after, (4, 8))]
        monitor.rc.get_text.return_value = after

        self.assertTrue(monitor._submit_retry(11, before))

        self.assertEqual(sleep.call_count, 2)
        monitor.rc.send_text.assert_called_once_with(11, "retry")
        monitor.rc.send_key.assert_called_once_with(11, "enter")
        monitor.rc.focus_window.assert_not_called()

    @patch("kitty_tab_monitor.monitor.time.sleep")
    def test_retry_still_checks_final_input_task_and_tmux_target(self, _sleep):
        before = self.codex_capacity_placeholder_screen()
        typed = before.replace("Ask Codex to do anything", "retry")
        cases = (
            typed.replace("retry", "retry my draft"),
            typed.replace("retry", "retry\n  another draft line"),
            typed.replace("Inspect the app", "Another task"),
            typed.replace("Selected model is at capacity", "Permission denied"),
            typed.replace("/workspace/app", "/workspace/other"),
            typed.replace("2:codex* 3:zsh", "2:codex- 3:zsh*"),
            typed.replace("› retry", "› 1. Yes"),
            typed + "\nPassword:",
            typed + "\n(END)",
            typed + "\n› another input",
            "",
        )
        for final in cases:
            with self.subTest(final=final):
                monitor = self.make_monitor()
                monitor.rc = Mock()
                monitor.rc.send_text.return_value = True
                monitor.rc.get_text_with_cursor.return_value = (typed, (5, 8))
                monitor.rc.get_text.return_value = final

                self.assertFalse(monitor._submit_retry(11, before))
                monitor.rc.send_key.assert_not_called()

    @patch("kitty_tab_monitor.monitor.time.sleep")
    def test_retry_submits_when_footer_hints_change_with_the_draft(self, _sleep):
        codex = self.codex_429_screen()
        claude = (
            "● API Error: 500 Dedicated Claude account is unavailable (not_schedulable). "
            "This is a server-side issue, usually temporary.\n"
            "────────────\n"
            "❯  \n"
            "────────────\n"
            "  ⏵⏵ auto mode on (shift+tab to cycle) · ↓ to manage"
            "          new task? /clear to save 966.5k tokens\n"
            '[work] 0:codex- 1:claude* 2:zsh  "✳ Release" 19:17 14-Oct-26'
        )
        codex_typed = codex.replace("› Ask Codex to do anything", "› retry")
        cases = (
            (codex, codex_typed.replace(self.CODEX_EMPTY_HINTS, ""), (8, 8)),
            (codex, codex_typed.replace(
                self.CODEX_EMPTY_HINTS,
                "                    Goal achieved (17m) · ⚠ 2 warnings · f2 to view",
            ), (8, 8)),
            (claude, claude.replace("❯  ", "❯ retry").replace(
                "(shift+tab to cycle) · ↓ to manage", "· 1 shell · ↓ to manage",
            ), (3, 8)),
        )
        for before, after, cursor in cases:
            with self.subTest(after=after):
                monitor = self.make_monitor()
                monitor.rc = Mock()
                monitor.rc.send_text.return_value = True
                monitor.rc.send_key.return_value = True
                monitor.rc.get_text.return_value = after
                monitor.rc.get_text_with_cursor.return_value = (after, cursor)

                self.assertTrue(monitor._submit_retry(11, before))
                monitor.rc.send_key.assert_called_once_with(11, "enter")

    @patch("kitty_tab_monitor.monitor.time.sleep")
    def test_retry_still_withholds_enter_when_footer_identity_changes(self, _sleep):
        before = self.codex_429_screen()
        typed = before.replace("› Ask Codex to do anything", "› retry")
        cases = (
            (typed.replace("~/Dev/app", "~/Dev/other"), "retry footer changed before Enter"),
            (typed.replace("GPT-6.2-Sol xhigh", "GPT-6.2-Sol low"), "retry footer changed before Enter"),
            (typed.replace(self.CODEX_EMPTY_HINTS, "  manual mode on"), "retry footer changed before Enter"),
            (typed.replace(self.CODEX_EMPTY_HINTS, "  Press enter to confirm or esc to cancel"),
             "retry context changed before Enter"),
            (typed.replace("request id: abc123", "request id: def456"), "retry transcript changed before Enter"),
        )
        for final, reason in cases:
            with self.subTest(final=final):
                messages = []
                monitor = self.make_monitor(logger=messages.append)
                monitor.rc = Mock()
                monitor.rc.send_text.return_value = True
                monitor.rc.get_text_with_cursor.return_value = (typed, (8, 8))
                monitor.rc.get_text.return_value = final

                self.assertFalse(monitor._submit_retry(11, before))
                monitor.rc.send_key.assert_not_called()
                details = json.loads(messages[-1].split(" :: ", 1)[1])
                self.assertEqual(details["reason"], reason)

    @patch("kitty_tab_monitor.monitor.decide")
    @patch("kitty_tab_monitor.monitor.time.sleep")
    @patch("kitty_tab_monitor.monitor.time.monotonic")
    def test_scheduled_429_retry_submits_when_codex_shows_goal_status(
            self, monotonic, _sleep, decide_mock):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        before = self.codex_429_screen()
        after = before.replace("› Ask Codex to do anything", "› retry").replace(
            self.CODEX_EMPTY_HINTS,
            "                    Goal achieved (17m) · ⚠ 2 warnings · f2 to view",
        )
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = before
        monitor.rc.get_text_with_cursor.return_value = (before, (8, 3))
        monitor.rc.send_key.return_value = True

        def type_retry(_wid, value):
            self.assertEqual(value, "retry")
            monitor.rc.get_text.return_value = after
            monitor.rc.get_text_with_cursor.return_value = (after, (8, 8))
            return True

        monitor.rc.send_text.side_effect = type_retry
        monotonic.return_value = 100.0
        monitor.tick()
        monitor.tick()
        monotonic.return_value = 400.0
        monitor.tick()

        monitor.rc.send_text.assert_called_once_with(11, "retry")
        monitor.rc.send_key.assert_called_once_with(11, "enter")
        self.assertTrue(monitor.transient_model_retries[11]["awaiting_result"])
        decide_mock.assert_not_called()

    @patch("kitty_tab_monitor.monitor.time.sleep")
    def test_retry_with_failed_text_send_never_presses_enter(self, sleep):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        monitor.rc.send_text.return_value = False

        self.assertFalse(monitor._submit_retry(11, self.codex_capacity_placeholder_screen()))

        monitor.rc.send_key.assert_not_called()
        monitor.rc.get_text_with_cursor.assert_not_called()
        sleep.assert_not_called()

    @patch("kitty_tab_monitor.monitor.time.sleep")
    def test_retry_does_not_submit_changed_input_or_cursor(self, _sleep):
        before = self.codex_capacity_placeholder_screen()
        after = before.replace("Ask Codex to do anything", "retry")
        cases = (
            (after, None),
            (after, (5, 3)),
            (after, (1, 8)),
            (after, (50, 8)),
            (after.replace("› retry", "› retryretry"), (5, 13)),
            (after.replace("› retry", "› retry my draft"), (5, 17)),
            (after.replace("› retry", "› retry\n  more text"), (6, 12)),
            (after + "\n› new input", (5, 8)),
        )
        for screen, cursor in cases:
            with self.subTest(cursor=cursor, screen=screen):
                monitor = self.make_monitor()
                monitor.rc = Mock()
                monitor.rc.send_text.return_value = True
                monitor.rc.get_text.return_value = screen
                monitor.rc.get_text_with_cursor.return_value = (screen, cursor)

                self.assertFalse(monitor._submit_retry(11, before))

                monitor.rc.send_text.assert_called_once_with(11, "retry")
                monitor.rc.send_key.assert_not_called()

    def test_retry_never_types_into_an_existing_draft(self):
        placeholder = self.codex_capacity_placeholder_screen()
        for screen in (
            placeholder.replace("Ask Codex to do anything", "My unsent draft"),
            placeholder.replace("Ask Codex to do anything\n ", "\n  More draft text"),
        ):
            with self.subTest(screen=screen):
                monitor = self.make_monitor()
                monitor.rc = Mock()
                monitor.rc.get_text.return_value = screen
                monitor.rc.get_text_with_cursor.return_value = (screen, (5, 3))

                self.assertFalse(monitor._transient_model_failure_text(11, screen, signature(screen, 40)))
                self.assertFalse(monitor._submit_retry(11, screen))
                monitor.rc.send_text.assert_not_called()
                monitor.rc.send_key.assert_not_called()

    @patch("kitty_tab_monitor.monitor.time.sleep")
    def test_retry_does_not_submit_when_context_changes(self, _sleep):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        before = self.codex_capacity_placeholder_screen()
        after = before.replace("Ask Codex to do anything", "retry")
        monitor.rc.send_text.return_value = True
        monitor.rc.get_text_with_cursor.return_value = (after, (5, 8))
        monitor.rc.get_text.return_value = after.replace("Inspect the app", "Another task")

        self.assertFalse(monitor._submit_retry(11, before))

        monitor.rc.send_key.assert_not_called()

    @patch("kitty_tab_monitor.monitor.time.sleep")
    def test_retry_does_not_submit_when_cursor_read_fails(self, _sleep):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        monitor.rc.send_text.return_value = True
        monitor.rc.get_text_with_cursor.side_effect = RuntimeError("no cursor")

        self.assertFalse(monitor._submit_retry(11, self.codex_capacity_placeholder_screen()))

        monitor.rc.send_key.assert_not_called()

    @patch("kitty_tab_monitor.monitor.time.sleep")
    def test_retry_does_not_submit_when_final_screen_read_fails(self, _sleep):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        before = self.codex_capacity_placeholder_screen()
        after = before.replace("Ask Codex to do anything", "retry")
        monitor.rc.send_text.return_value = True
        monitor.rc.get_text_with_cursor.return_value = (after, (5, 8))
        monitor.rc.get_text.side_effect = RuntimeError("window unavailable")

        self.assertFalse(monitor._submit_retry(11, before))
        monitor.rc.send_key.assert_not_called()

    @patch("kitty_tab_monitor.monitor.time.sleep")
    def test_retry_reports_failed_native_enter(self, _sleep):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        before = self.codex_capacity_placeholder_screen()
        after = before.replace("Ask Codex to do anything", "retry")
        monitor.rc.send_text.return_value = True
        monitor.rc.get_text.return_value = after
        monitor.rc.get_text_with_cursor.return_value = (after, (5, 8))
        monitor.rc.send_key.return_value = False

        self.assertFalse(monitor._submit_retry(11, before))

        monitor.rc.send_text.assert_called_once_with(11, "retry")
        monitor.rc.send_key.assert_called_once_with(11, "enter")

    @patch("kitty_tab_monitor.monitor.time.sleep")
    def test_retry_logs_why_enter_was_withheld(self, _sleep):
        messages = []
        monitor = self.make_monitor(logger=messages.append)
        monitor.rc = Mock()
        before = self.codex_capacity_placeholder_screen()
        after = before.replace("Ask Codex to do anything", "retryretry")
        monitor.rc.send_text.return_value = True
        monitor.rc.get_text_with_cursor.return_value = (after, (5, 13))

        self.assertFalse(monitor._submit_retry(11, before))

        details = json.loads(messages[-1].split(" :: ", 1)[1])
        self.assertEqual(details["action"], "retry (not submitted)")
        self.assertEqual(details["reason"], "retry input changed before Enter")
        monitor.rc.send_key.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide")
    @patch("kitty_tab_monitor.monitor.time.sleep")
    @patch("kitty_tab_monitor.monitor.time.monotonic")
    def test_failed_retry_submission_never_appends_duplicate_retry(self, monotonic, _sleep, decide_mock):
        messages = []
        monitor = self.make_monitor(logger=messages.append)
        monitor.rc = Mock()
        monitor.awake = Mock()
        before = self.codex_capacity_placeholder_screen()
        after = before.replace("Ask Codex to do anything", "retry")
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = before
        monitor.rc.get_text_with_cursor.return_value = (before, (5, 3))
        monitor.rc.send_key.return_value = False

        def type_retry(_wid, value):
            self.assertEqual(value, "retry")
            monitor.rc.get_text.return_value = after
            monitor.rc.get_text_with_cursor.return_value = (after, (5, 8))
            return True

        monitor.rc.send_text.side_effect = type_retry
        monotonic.return_value = 100.0
        monitor.tick()
        monitor.tick()
        monotonic.return_value = 400.0
        monitor.tick()

        retry = monitor.transient_model_retries[11]
        self.assertFalse(retry["awaiting_result"])
        self.assertEqual(retry["attempts"], 0)
        self.assertIn("SEND FAILED retry + Enter", messages[-1])
        monotonic.return_value = 1000.0
        monitor.tick()
        monitor.tick()
        monitor.tick()

        monitor.rc.send_text.assert_called_once_with(11, "retry")
        monitor.rc.send_key.assert_called_once_with(11, "enter")
        self.assertNotIn(11, monitor.transient_model_retries)
        monitor.awake.set_hold.assert_has_calls([call(True), call(False)])
        decide_mock.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide")
    @patch("kitty_tab_monitor.monitor.time.sleep")
    @patch("kitty_tab_monitor.monitor.time.monotonic")
    def test_scheduled_retry_submits_after_input_hides_shortcuts(self, monotonic, _sleep, decide_mock):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        before = self.codex_capacity_placeholder_screen()
        after = before.replace("Ask Codex to do anything", "retry").replace(
            "? for shortcuts · 2 warnings", "\u26a0 2 warnings",
        )
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = before
        monitor.rc.get_text_with_cursor.return_value = (before, (5, 3))
        monitor.rc.send_key.return_value = True

        def type_retry(_wid, value):
            self.assertEqual(value, "retry")
            monitor.rc.get_text.return_value = after
            monitor.rc.get_text_with_cursor.return_value = (after, (5, 8))
            return True

        monitor.rc.send_text.side_effect = type_retry
        monotonic.return_value = 100.0
        monitor.tick()
        monitor.tick()
        monotonic.return_value = 400.0
        monitor.tick()

        monitor.rc.send_text.assert_called_once_with(11, "retry")
        monitor.rc.send_key.assert_called_once_with(11, "enter")
        retry = monitor.transient_model_retries[11]
        self.assertEqual(retry["attempts"], 1)
        self.assertTrue(retry["awaiting_result"])
        decide_mock.assert_not_called()

    @staticmethod
    def window_listing():
        return [{
            "id": 1,
            "tabs": [{
                "id": 4,
                "title": "agent",
                "windows": [{
                    "id": 11,
                    "title": "shell",
                    "cwd": "/repo",
                }],
            }],
        }]

    @patch.object(Monitor, "tick", side_effect=KeyboardInterrupt)
    def test_startup_log_includes_version_and_build_date(self, _tick):
        messages = []
        monitor = self.make_monitor(logger=messages.append)

        with self.assertRaises(KeyboardInterrupt):
            monitor.run()

        self.assertEqual(
            messages[0],
            f"starting: version={__version__} build_date={__build_date__} model=test-model "
            "dry_run=False auto_mode=False poll=1.0s socket=(auto-discover) "
            "auto_fallback=120s "
            "keep_awake=disabled lease=600s",
        )

    @patch("kitty_tab_monitor.monitor.time.monotonic")
    def test_failed_auto_mode_switches_to_manual_once_after_fallback(
        self, monotonic
    ):
        monotonic.side_effect = [100.0, 219.9, 220.0, 300.0, 400.0]
        messages = []
        monitor = self.make_monitor(logger=messages.append)
        monitor.rc = Mock()
        monitor.rc.send_key.return_value = True
        monitor.awake = Mock()
        window = {"window_id": 11, "tab_id": 4}
        screen = (
            "Initializing\u2026\n"
            "Error: claude-opus-5 is temporarily unavailable (rate-limited), so "
            "auto mode cannot determine the safety of Agent right now."
        )
        monitor.rc.get_text.return_value = screen

        self.assertTrue(monitor._recover_from_auto_mode_failure(window, screen))
        self.assertTrue(monitor._recover_from_auto_mode_failure(window, screen))
        monitor.rc.send_key.assert_not_called()

        self.assertTrue(monitor._recover_from_auto_mode_failure(window, screen))
        self.assertTrue(monitor._recover_from_auto_mode_failure(window, screen))

        monitor.rc.focus_tab.assert_not_called()
        monitor.rc.send_key.assert_called_once_with(11, "shift+tab")
        monitor.awake.renew.assert_called_once_with()
        details = json.loads(messages[-1].split(" :: ", 1)[1])
        self.assertEqual(details["action"], "Shift+Tab")
        self.assertEqual(details["reason"], "auto mode unavailable for 120s")

        self.assertFalse(
            monitor._recover_from_auto_mode_failure(window, "manual mode")
        )
        self.assertTrue(monitor._recover_from_auto_mode_failure(window, screen))
        self.assertFalse(monitor.auto_mode_failures[11]["handled"])
        monitor.rc.send_key.assert_called_once()

    def test_new_prompt_is_not_blocked_by_stale_auto_mode_rate_limit(self):
        monitor = self.make_monitor()
        window = {"window_id": 11, "tab_id": 4}
        screen = (
            "Error: claude-opus-5 is temporarily unavailable (rate-limited), so "
            "auto mode cannot determine the safety of Agent right now.\n\n"
            "Agent(Documentation task)\n"
            "Do you want to proceed?\n"
            "1. Yes\n"
            "2. Yes, and don't ask again for Agent commands in /home/user/Dev/app\n"
            "3. No"
        )
        monitor.auto_mode_failures[11] = {"first_seen": 100.0, "handled": True}

        self.assertFalse(monitor._recover_from_auto_mode_failure(window, screen))
        self.assertNotIn(11, monitor.auto_mode_failures)

    @patch("kitty_tab_monitor.monitor.decide")
    def test_classifier_retry_offer_switches_manual_then_retries(self, decide_mock):
        messages = []
        monitor = self.make_monitor(logger=messages.append)
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        auto_screen = (
            "The classifier is blocking every execution again, including SSH.\n"
            'Or say "retry" when you would rather I run it.\n\n'
            "❯\n"
            "auto mode on (shift+tab to cycle) - for agents"
        )
        manual_screen = auto_screen.replace("auto mode on", "manual mode on")
        monitor.rc.get_text.return_value = auto_screen
        monitor.rc.send_key.return_value = True
        monitor.rc.send_text.return_value = True
        monitor._submit_retry = Mock(return_value=True)

        monitor.tick()
        monitor.tick()

        monitor.rc.send_key.assert_called_once_with(11, "shift+tab")
        monitor.rc.send_text.assert_not_called()
        decide_mock.assert_not_called()

        monitor.rc.get_text.return_value = manual_screen
        monitor.tick()
        monitor.tick()

        monitor._submit_retry.assert_called_once_with(11, manual_screen)
        monitor.rc.focus_tab.assert_not_called()
        monitor.rc.focus_window.assert_not_called()
        decide_mock.assert_not_called()
        self.assertIn("SENT Shift+Tab", messages[-2])
        self.assertIn("SENT retry + Enter", messages[-1])

    @patch("kitty_tab_monitor.monitor.decide")
    def test_classifier_blocked_another_retry_wording_switches_mode(
        self, decide_mock
    ):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = (
            "Still classifier-blocked on my side.\n"
            "The commit-and-push one-liner is ready whenever you are.\n"
            "Or another 'retry' in a bit.\n\n"
            "❯\n"
            "auto mode on (shift+tab to cycle) - for agents"
        )
        monitor.rc.send_key.return_value = True

        monitor.tick()
        monitor.tick()

        monitor.rc.send_key.assert_called_once_with(11, "shift+tab")
        monitor.rc.send_text.assert_not_called()
        decide_mock.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide")
    def test_classifier_retry_offer_requires_empty_input_and_auto_mode(
        self, decide_mock
    ):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = (
            "The classifier is blocking every execution again.\n"
            'Say "retry" when you want me to run it.\n\n'
            "❯ existing input\n"
            "manual mode on - for agents"
        )

        monitor.tick()
        monitor.tick()

        monitor.rc.send_key.assert_not_called()
        monitor.rc.send_text.assert_not_called()
        decide_mock.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide")
    @patch("kitty_tab_monitor.monitor.time.monotonic", return_value=100.0)
    def test_transient_model_failure_schedules_locally_without_llm(
        self, _monotonic, decide_mock
    ):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = (
            "● API Error: 500 No available Claude accounts support the requested "
            "model: claude-opus-5. This is a server-side issue, usually temporary "
            "— try again in a moment.\n"
            "✻ Brewed for 6m 31s · done\n\n"
            "❯\nmanual mode on"
        )

        monitor.tick()
        monitor.tick()

        decide_mock.assert_not_called()
        monitor.rc.send_text.assert_not_called()
        monitor.awake.set_hold.assert_called_once_with(True)
        self.assertEqual(
            monitor.transient_model_retries[11]["next_retry_at"],
            400.0,
        )

    @patch("kitty_tab_monitor.monitor.time.monotonic")
    def test_transient_model_failure_retries_at_5_10_30_then_stops(
        self, monotonic
    ):
        messages = []
        monitor = self.make_monitor(logger=messages.append)
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.send_text.return_value = True
        monitor._submit_retry = Mock(return_value=True)
        state = WindowState()
        window = {"window_id": 11, "tab_id": 4}

        def failure(turn):
            return (
                f"❯ retry-{turn}\n"
                "■ unexpected status 503: No available Codex accounts support "
                "the requested model gpt-5.6-sol. Please try again.\n"
                "✻ Worked for 2s · done\n\n"
                "›\naccept edits on"
            )

        def recover(screen, now):
            monotonic.return_value = now
            monitor.rc.get_text.return_value = screen
            return monitor._recover_transient_model_failure(
                window,
                state,
                signature(screen, monitor.cfg.capture_lines),
                screen,
                running_task=False,
                paused=True,
                remote_down=False,
            )

        first = failure(0)
        self.assertTrue(recover(first, 100.0))
        self.assertTrue(recover(first, 399.9))
        monitor.rc.send_text.assert_not_called()
        self.assertTrue(recover(first, 400.0))

        second = failure(1)
        self.assertTrue(recover(second, 401.0))
        self.assertTrue(recover(second, 1000.9))
        self.assertTrue(recover(second, 1001.0))

        third = failure(2)
        self.assertTrue(recover(third, 1002.0))
        self.assertTrue(recover(third, 2802.0))

        fourth = failure(3)
        self.assertTrue(recover(fourth, 2803.0))
        self.assertTrue(recover(fourth, 9999.0))

        self.assertEqual(
            monitor._submit_retry.call_args_list,
            [
                call(11, first),
                call(11, second),
                call(11, third),
            ],
        )
        self.assertTrue(monitor.transient_model_retries[11]["exhausted"])
        self.assertEqual(
            [item.args[0] for item in monitor.awake.set_hold.call_args_list],
            [True, False],
        )
        self.assertIn("retries exhausted", messages[-1])

    @patch("kitty_tab_monitor.monitor.decide")
    @patch("kitty_tab_monitor.monitor.time.monotonic")
    def test_selected_model_capacity_retries_in_exact_window_without_llm(
        self, monotonic, decide_mock
    ):
        messages = []
        monitor = self.make_monitor(logger=messages.append)
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = "■ Selected model is at capacity\n\n›"
        monitor.rc.send_text.return_value = True
        monitor._submit_retry = Mock(return_value=True)
        monotonic.return_value = 100.0

        monitor.tick()
        monitor.tick()
        self.assertEqual(monitor.transient_model_retries[11]["next_retry_at"], 400.0)
        monitor.rc.send_text.assert_not_called()
        monotonic.return_value = 399.9
        monitor.tick()
        monitor.rc.send_text.assert_not_called()
        monotonic.return_value = 400.0
        monitor.tick()
        monitor.tick()

        monitor._submit_retry.assert_called_once_with(11, monitor.rc.get_text.return_value)
        monitor.rc.focus_tab.assert_not_called()
        monitor.rc.focus_window.assert_not_called()
        decide_mock.assert_not_called()
        self.assertIn("retry scheduled", messages[0])
        self.assertEqual(json.loads(messages[-1].split(" :: ", 1)[1])["action"], "retry + Enter")

    @staticmethod
    def codex_capacity_placeholder_screen():
        return "\n".join([
            "› Inspect the app",
            "",
            "■ Selected model is at capacity. Please try a different model.",
            "",
            "› Ask Codex to do anything",
            " ",
            "  GPT-6.1-Sol xhigh · /workspace/app",
            "  ? for shortcuts · 2 warnings · f2 to view",
            '[app]0:codex- 1:zsh  2:codex* 3:zsh  "Astation" 19:17 14-Oct-26',
        ])

    CODEX_EMPTY_HINTS = (
        "  ← for agents · ? for shortcuts"
        "                                        ⚠ 2 warnings · f2 to view"
    )

    @classmethod
    def codex_429_screen(cls):
        return "\n".join([
            "    ▸ Ran git rm old_server.py && git status --short",
            " ",
            "■ exceeded retry limit, last status: 429 Too Many Requests, request id: abc123",
            " ",
            "  1 background terminal running · /ps to view · /stop to close",
            " ",
            "─" * 40,
            "› Ask Codex to do anything",
            "─" * 40,
            "  GPT-6.2-Sol xhigh · ~/Dev/app · clean up stale files",
            cls.CODEX_EMPTY_HINTS,
            '[app] 0:codex* 1:zsh-                    "clean up stale" 06:17 12-Dec-26',
        ])

    @patch("kitty_tab_monitor.monitor.decide")
    @patch("kitty_tab_monitor.monitor.time.monotonic")
    def test_capacity_retry_accepts_cursor_confirmed_codex_placeholder(self, monotonic, decide_mock):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        screen = self.codex_capacity_placeholder_screen()
        monitor.rc.get_text.return_value = screen
        monitor.rc.get_text_with_cursor.return_value = (screen, (5, 3))
        monitor.rc.send_text.return_value = True
        monitor._submit_retry = Mock(return_value=True)
        monotonic.return_value = 100.0

        monitor.tick()
        monitor.tick()
        self.assertEqual(monitor.transient_model_retries[11]["next_retry_at"], 400.0)
        monitor.awake.set_hold.assert_called_once_with(True)
        self.assertTrue(monitor.pending_work[11])
        monotonic.return_value = 400.0
        monitor.tick()
        monitor.tick()

        monitor._submit_retry.assert_called_once_with(11, screen)
        monitor.rc.focus_tab.assert_not_called()
        monitor.rc.focus_window.assert_not_called()
        decide_mock.assert_not_called()
        for captured in monitor.rc.get_text_with_cursor.call_args_list:
            self.assertEqual(captured, call(11, preserve_wrapped_lines=True))

    @patch("kitty_tab_monitor.monitor.decide")
    @patch("kitty_tab_monitor.monitor.time.monotonic", return_value=100.0)
    def test_capacity_placeholder_requires_cursor_confirmation(self, _monotonic, decide_mock):
        for cursor in (None, (5, 20), (1, 3), (50, 3)):
            with self.subTest(cursor=cursor):
                monitor = self.make_monitor()
                monitor.awake = Mock()
                monitor.rc = Mock()
                monitor.rc.ls.return_value = self.window_listing()
                screen = self.codex_capacity_placeholder_screen()
                monitor.rc.get_text.return_value = screen
                monitor.rc.get_text_with_cursor.return_value = (screen, cursor)
                monitor.tick()
                monitor.tick()
                self.assertNotIn(11, monitor.transient_model_retries)
                monitor.rc.send_text.assert_not_called()
                monitor.awake.set_hold.assert_not_called()
        decide_mock.assert_not_called()

    @patch("kitty_tab_monitor.monitor.time.monotonic", return_value=100.0)
    def test_capacity_placeholder_with_unavailable_cursor_never_schedules_retry(self, _monotonic):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        monitor.rc.get_text_with_cursor.side_effect = RuntimeError("cursor metadata unavailable")
        screen = self.codex_capacity_placeholder_screen()
        self.assertFalse(monitor._recover_transient_model_failure(
            {"window_id": 11, "tab_id": 4}, WindowState(), signature(screen, 40), screen,
            running_task=False, paused=True, remote_down=False,
        ))
        self.assertNotIn(11, monitor.transient_model_retries)
        monitor.rc.send_text.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide")
    @patch("kitty_tab_monitor.monitor.time.monotonic")
    def test_capacity_retry_rechecks_placeholder_cursor_before_send(self, monotonic, decide_mock):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        screen = self.codex_capacity_placeholder_screen()
        monitor.rc.get_text.return_value = screen
        monitor.rc.get_text_with_cursor.return_value = (screen, (5, 3))
        monotonic.return_value = 100.0
        monitor.tick()
        monitor.tick()
        self.assertIn(11, monitor.transient_model_retries)
        monotonic.return_value = 400.0
        monitor.rc.get_text_with_cursor.side_effect = [(screen, (5, 3)), (screen, (5, 20))]

        monitor.tick()

        monitor.rc.send_text.assert_not_called()
        monitor.rc.get_text_with_cursor.side_effect = None
        monitor.rc.get_text_with_cursor.return_value = (screen, (5, 20))
        monitor.tick()
        self.assertNotIn(11, monitor.transient_model_retries)
        self.assertEqual(monitor.awake.set_hold.call_args_list, [call(True), call(False)])
        decide_mock.assert_not_called()

    @patch("kitty_tab_monitor.monitor.time.monotonic", return_value=100.0)
    def test_capacity_placeholder_uses_physical_cursor_rows_after_soft_wraps(self, _monotonic):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        screen = self.codex_capacity_placeholder_screen()
        physical = screen.replace("Inspect the app", "Inspect the\napp")
        monitor.rc.get_text.return_value = screen
        monitor.rc.get_text_with_cursor.return_value = (physical, (6, 3))

        surface = monitor._transient_model_failure_text(11, screen, signature(screen, 40))

        self.assertIn("Selected model is at capacity", surface)
        self.assertNotIn("Ask Codex to do anything", surface)
        self.assertTrue(monitor._latest_input_is_empty(surface))

    @patch("kitty_tab_monitor.monitor.time.monotonic", return_value=100.0)
    def test_capacity_placeholder_rejects_changed_screen_before_scheduling(self, _monotonic):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        screen = self.codex_capacity_placeholder_screen()
        monitor.rc.get_text_with_cursor.return_value = (screen, (5, 3))
        monitor.rc.get_text.return_value = screen.replace("Ask Codex to do anything", "My unsent draft")
        self.assertEqual(monitor._transient_model_failure_text(11, screen, signature(screen, 40)), "")
        monitor.rc.send_text.assert_not_called()

    def test_old_capacity_error_is_not_recovered_behind_new_completed_turn(self):
        for completed in (
            "● Done successfully.\n✻ Worked for 2s · done",
            "• Done successfully.\n  Worked for 2s • 4:06 PM",
        ):
            with self.subTest(completed=completed):
                monitor = self.make_monitor()
                monitor.rc = Mock()
                screen = self.codex_capacity_placeholder_screen().replace(
                    "› Ask Codex to do anything",
                    "› retry\n" + completed + "\n› Ask Codex to do anything",
                )
                self.assertEqual(monitor._transient_model_failure_text(11, screen, signature(screen, 40)), "")
                monitor.rc.get_text_with_cursor.assert_not_called()

    def test_placeholder_cursor_does_not_override_active_menu_or_newer_input(self):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        screen = self.codex_capacity_placeholder_screen()
        menu = screen.replace("Ask Codex to do anything", "1. Retry")
        self.assertEqual(monitor._transient_model_failure_text(11, menu, signature(menu, 40)), "")
        newer_input = screen + "\n› My unsent draft"
        monitor.rc.get_text_with_cursor.return_value = (newer_input, (5, 3))
        self.assertEqual(monitor._transient_model_failure_text(11, newer_input, signature(newer_input, 40)), "")
        monitor.rc.send_text.assert_not_called()

    @patch("kitty_tab_monitor.monitor.time.monotonic")
    def test_identical_capacity_screen_completes_bounded_retry_sequence(self, monotonic):
        messages = []
        monitor = self.make_monitor(logger=messages.append)
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.send_text.return_value = True
        monitor._submit_retry = Mock(return_value=True)
        screen = "■ Selected model is at capacity\n\n›"
        monitor.rc.get_text.return_value = screen
        state = WindowState()
        window = {"window_id": 11, "tab_id": 4}

        def recover(now, running=False):
            monotonic.return_value = now
            return monitor._recover_transient_model_failure(
                window, state, signature(screen, monitor.cfg.capture_lines), screen,
                running_task=running, paused=True, remote_down=False,
            )

        self.assertTrue(recover(100.0))
        self.assertTrue(recover(400.0))
        self.assertTrue(recover(459.9))
        self.assertEqual(monitor._submit_retry.call_count, 1)
        self.assertTrue(recover(460.0, running=True))
        self.assertTrue(monitor.transient_model_retries[11]["awaiting_result"])
        self.assertTrue(recover(460.0))
        self.assertEqual(monitor.transient_model_retries[11]["next_retry_at"], 1060.0)
        self.assertTrue(recover(1059.9))
        self.assertEqual(monitor._submit_retry.call_count, 1)
        self.assertTrue(recover(1060.0))
        self.assertTrue(recover(1120.0))
        self.assertEqual(monitor.transient_model_retries[11]["next_retry_at"], 2920.0)
        self.assertTrue(recover(2920.0))
        self.assertTrue(recover(2980.0))
        self.assertTrue(recover(10000.0))

        self.assertEqual(monitor._submit_retry.call_args_list, [call(11, screen)] * 3)
        self.assertTrue(monitor.transient_model_retries[11]["exhausted"])
        self.assertEqual(monitor.awake.set_hold.call_args_list, [call(True), call(False)])
        self.assertIn("retries exhausted", messages[-1])

    @patch("kitty_tab_monitor.monitor.time.monotonic", return_value=100.0)
    def test_capacity_failure_while_running_does_not_start_retries(self, _monotonic):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        screen = "■ Selected model is at capacity\n\n›"
        self.assertTrue(monitor._recover_transient_model_failure(
            {"window_id": 11, "tab_id": 4}, WindowState(), signature(screen, 40), screen,
            running_task=True, paused=True, remote_down=False,
        ))
        self.assertNotIn(11, monitor.transient_model_retries)
        monitor.rc.send_text.assert_not_called()
        monitor.awake.set_hold.assert_not_called()

    @patch("kitty_tab_monitor.monitor.time.monotonic")
    def test_pending_capacity_retry_is_cancelled_for_password_or_pager(self, monotonic):
        for suffix in ("Enter password:", "(END)"):
            with self.subTest(suffix=suffix):
                monitor = self.make_monitor()
                monitor.awake = Mock()
                monitor.rc = Mock()
                state = WindowState()
                window = {"window_id": 11, "tab_id": 4}
                screen = "Selected model is at capacity\n\n›"
                monotonic.return_value = 100.0
                self.assertTrue(monitor._recover_transient_model_failure(
                    window, state, signature(screen, 40), screen,
                    running_task=False, paused=True, remote_down=False,
                ))
                screen += "\n" + suffix
                monotonic.return_value = 400.0
                self.assertFalse(monitor._recover_transient_model_failure(
                    window, state, signature(screen, 40), screen,
                    running_task=False, paused=True, remote_down=False,
                ))
                self.assertNotIn(11, monitor.transient_model_retries)
                monitor.rc.send_text.assert_not_called()
                self.assertEqual(monitor.awake.set_hold.call_args_list, [call(True), call(False)])

    @patch("kitty_tab_monitor.monitor.time.monotonic", return_value=100.0)
    def test_transient_model_retry_success_releases_bounded_hold(self, _monotonic):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.send_text.return_value = True
        monitor._submit_retry = Mock(return_value=True)
        state = WindowState()
        window = {"window_id": 11, "tab_id": 4}
        failure = (
            "API Error: 529 The requested model is temporarily unavailable at "
            "capacity. Please retry.\n✻ Worked for 2s · done\n❯\nmanual mode on"
        )
        failure_sig = signature(failure, monitor.cfg.capture_lines)

        monitor._recover_transient_model_failure(
            window,
            state,
            failure_sig,
            failure,
            running_task=False,
            paused=True,
            remote_down=False,
        )
        monitor.transient_model_retries[11]["next_retry_at"] = 100.0
        monitor.rc.get_text.return_value = failure
        monitor._recover_transient_model_failure(
            window,
            state,
            failure_sig,
            failure,
            running_task=False,
            paused=True,
            remote_down=False,
        )
        running = "● Working…\n❯\naccept edits on"
        monitor._recover_transient_model_failure(
            window,
            state,
            signature(running, monitor.cfg.capture_lines),
            running,
            running_task=True,
            paused=False,
            remote_down=False,
        )
        success = "● Done.\n✻ Worked for 3s · done\n❯\naccept edits on"
        monitor._recover_transient_model_failure(
            window,
            state,
            signature(success, monitor.cfg.capture_lines),
            success,
            running_task=False,
            paused=True,
            remote_down=False,
        )

        self.assertNotIn(11, monitor.transient_model_retries)
        self.assertEqual(
            [item.args[0] for item in monitor.awake.set_hold.call_args_list],
            [True, False],
        )

    @patch.object(Monitor, "_handle")
    def test_screen_changes_renew_one_shared_lease(self, _handle):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.side_effect = ["ready", "ready", "new output"]

        monitor.tick()
        monitor.tick()
        monitor.tick()

        self.assertEqual(monitor.awake.tick.call_count, 3)
        self.assertEqual(monitor.awake.renew.call_count, 1)

    @patch("kitty_tab_monitor.monitor.decide")
    def test_implicit_confirmation_reaches_llm_and_sends_answer(self, decide_mock):
        decide_mock.return_value = ({
            "is_waiting": True,
            "action": "type",
            "text_to_send": "yes",
            "press_enter": True,
            "confidence": 0.95,
            "reason": "approve proposed design",
        }, None)
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        prompt = (
            "That's the whole design. If it looks right, I'll write the spec, "
            "self-review, commit, and hand it to you before planning.\n\n"
            "Finished in 14s\n\n❯"
        )
        monitor.rc.get_text.return_value = prompt
        monitor.rc.send_text.return_value = True

        monitor.tick()
        monitor.tick()

        decide_mock.assert_called_once()
        monitor.rc.send_text.assert_called_once_with(11, "yes\r")
        monitor.rc.focus_tab.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide")
    def test_old_password_transcript_does_not_hide_new_decision(self, decide_mock):
        decide_mock.return_value = ({
            "is_waiting": True,
            "action": "none",
            "text_to_send": "",
            "press_enter": False,
            "confidence": 0.9,
            "reason": "user preference needed",
        }, None)
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = (
            "Enter your password to continue authentication.\n"
            + "\n".join(f"Completed step {index}." for index in range(8))
            + "\nDo you want to continue with the safe fallback?\n"
            "❯\n"
            "auto mode on · for agents"
        )

        monitor.tick()
        monitor.tick()

        decide_mock.assert_called_once()

    @patch("kitty_tab_monitor.monitor.decide")
    def test_lettered_product_choice_reaches_llm_without_trailing_tasks(
        self, decide_mock
    ):
        decide_mock.return_value = ({
            "is_waiting": True,
            "action": "none",
            "text_to_send": "",
            "press_enter": False,
            "confidence": 0.95,
            "reason": "product decision requires user",
        }, None)
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = (
            "Next question - payment rails:\n"
            "- A. Apple IAP only at launch, with receipt verification\n"
            "  and the backend flipping the user tier\n"
            "- B. IAP and Stripe, with webhooks and a customer portal\n"
            "  plus two entitlement sources to reconcile\n"
            "- C. Defer the processor while building quotas now\n"
            "  and wire IAP in a fast-follow slice\n"
            "My lean: C, because entitlements are the dependency.\n"
            "✻ Brewed for 20s · done\n"
            "5 tasks (0 done, 1 in progress, 4 open)\n"
            "◼ Lingo brainstorm: clarifying questions\n"
            "◻ Lingo brainstorm: propose approaches\n"
            "◻ Lingo brainstorm: present design sections\n"
            "◻ Lingo: write and review spec\n"
            "◻ Lingo: invoke writing-plans\n"
            "100% context used\n"
            "----------------------------------------\n"
            "❯\n"
            "----------------------------------------\n"
            "auto mode on · for agents"
        )

        monitor.tick()
        monitor.tick()

        decide_mock.assert_called_once()
        sent_surface = decide_mock.call_args.args[2]
        self.assertIn("- A. Apple IAP only", sent_surface)
        self.assertIn("My lean: C", sent_surface)
        self.assertNotIn("5 tasks", sent_surface)

    @patch("kitty_tab_monitor.monitor.decide")
    def test_numbered_approaches_reach_llm_without_trailing_tasks(
        self, decide_mock
    ):
        decide_mock.return_value = ({
            "is_waiting": True,
            "action": "none",
            "text_to_send": "",
            "press_enter": False,
            "confidence": 0.95,
            "reason": "product decision requires user",
        }, None)
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = (
            "The remaining decisions cluster into three architectures:\n"
            "Approach 1 - Generate everything with the LLM.\n"
            "Approach 2 - Curated core plus personalization (recommended).\n"
            "Approach 3 - Add a dedicated provider for every function.\n"
            "Why 2: it provides stable entities while providers remain swappable.\n"
            "Go with 2? (Or push back on any piece.)\n"
            "✻ Worked for 44s · done\n"
            "5 tasks (1 done, 1 in progress, 3 open)\n"
            "◼ Propose approaches\n"
            "◻ Present design sections\n"
            "❯\n"
            "auto mode on · for agents"
        )

        monitor.tick()
        monitor.tick()

        decide_mock.assert_called_once()
        sent_surface = decide_mock.call_args.args[2]
        self.assertIn("Approach 1", sent_surface)
        self.assertIn("Go with 2?", sent_surface)
        self.assertNotIn("5 tasks", sent_surface)

    @patch("kitty_tab_monitor.monitor.decide")
    def test_shell_prompt_supersedes_agent_question_in_scrollback(
        self, decide_mock
    ):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = (
            "Approach 1 - First architecture.\n"
            "Approach 2 - Recommended architecture.\n"
            "Approach 3 - Third architecture.\n"
            "Go with 2? (Or push back.)\n"
            "✻ Worked for 44s · done\n"
            "# user@host in ~/Dev/project [6:21:21]\n"
            "$"
        )

        monitor.tick()
        monitor.tick()

        decide_mock.assert_not_called()
        monitor.rc.send_text.assert_not_called()
        monitor.rc.send_key.assert_not_called()

    @patch.object(Monitor, "_handle")
    def test_initial_idle_screen_does_not_start_lease(self, _handle):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = "idle prompt"

        monitor.tick()

        monitor.awake.renew.assert_not_called()

    @patch.object(Monitor, "_handle")
    def test_unchanged_known_running_task_starts_only_one_lease(self, _handle):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        listing = self.window_listing()
        listing[0]["tabs"][0]["windows"][0]["foreground_processes"] = [
            {"cmdline": ["/usr/bin/python3", "quiet-job.py"]}
        ]
        monitor.rc.ls.return_value = listing
        monitor.rc.get_text.return_value = "quiet task"

        monitor.tick()
        monitor.tick()

        monitor.awake.renew.assert_called_once_with()

    @patch.object(Monitor, "_handle")
    def test_new_running_task_starts_lease_without_screen_output(self, _handle):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        idle = self.window_listing()
        running = self.window_listing()
        running[0]["tabs"][0]["windows"][0]["foreground_processes"] = [
            {"cmdline": ["/usr/bin/python3", "quiet-job.py"]}
        ]
        monitor.rc.ls.side_effect = [idle, running, running]
        monitor.rc.get_text.return_value = "unchanged output"

        monitor.tick()
        monitor.tick()
        monitor.tick()

        monitor.awake.renew.assert_called_once_with()

    @patch.object(Monitor, "_handle")
    def test_completed_running_task_does_not_renew_lease(self, _handle):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.side_effect = [
            "Running…\nauto mode on · esc to interrupt",
            "Task complete\n❯\nauto mode on · for agents",
        ]

        monitor.tick()
        monitor.tick()

        self.assertEqual(monitor.awake.renew.call_count, 2)

    @patch.object(Monitor, "_handle")
    def test_unchanged_unresolved_decision_starts_only_one_lease(self, _handle):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = (
            "Bash command\n"
            "echo safe\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No"
        )

        monitor.tick()
        monitor.tick()

        monitor.awake.renew.assert_called_once_with()

    @patch.object(Monitor, "_handle")
    def test_closed_active_window_does_not_renew_lease(self, _handle):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.side_effect = [self.window_listing(), []]
        monitor.rc.get_text.return_value = "Running…\nauto mode on · esc to interrupt"

        monitor.tick()
        monitor.tick()

        monitor.awake.renew.assert_called_once_with()

    @patch.object(Monitor, "_handle")
    def test_work_moving_between_windows_renews_shared_lease(self, _handle):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        listing = self.window_listing()
        listing[0]["tabs"][0]["windows"].append({
            "id": 12,
            "title": "second shell",
            "cwd": "/repo",
        })
        monitor.rc.ls.return_value = listing
        idle = "Task complete\n❯\nauto mode on · for agents"
        running = "Running…\nauto mode on · esc to interrupt"
        monitor.rc.get_text.side_effect = [
            running,
            idle,
            idle,
            running,
            idle,
            idle,
        ]

        monitor.tick()
        monitor.tick()
        monitor.tick()

        self.assertEqual(monitor.awake.renew.call_count, 4)

    @patch("kitty_tab_monitor.monitor.decide")
    def test_visible_running_task_does_not_call_llm(self, decide_mock):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = (
            "Error: claude-opus-5 is temporarily unavailable (rate-limited), so "
            "auto mode cannot determine the safety of Bash right now. Wait and "
            "continue with other tasks.\n"
            "Bash(sleep 540; echo done-waiting)\n"
            "Running\u2026 (8m 58s)\n"
            "auto mode on \u00b7 esc to interrupt"
        )

        monitor.tick()
        monitor.tick()

        decide_mock.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide")
    def test_pager_with_decision_like_content_never_calls_llm(self, decide_mock):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = (
            "diff --git a/notes.txt b/notes.txt\n"
            "+Do you want to proceed?\n"
            "+1. Yes\n"
            "+2. No\n"
            "(END)"
        )

        monitor.tick()
        monitor.tick()

        decide_mock.assert_not_called()
        monitor.rc.send_text.assert_not_called()
        monitor.rc.send_key.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide")
    def test_completed_numbered_status_never_calls_llm(self, decide_mock):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        monitor.rc.get_text.return_value = (
            "Where everything stands\n"
            "1. Phone in hand -> run the on-device checklist.\n"
            "2. gh auth login -> push branches and open PRs.\n"
            "3. The independent review stays queued.\n\n"
            "Crunched for 2m 54s - done\n\n"
            "❯\n"
            "auto mode on - for agents\n"
            '[project] 0:claude* 1:zsh- "task" 16:50 06-Sep-26'
        )

        monitor.tick()
        monitor.tick()

        decide_mock.assert_not_called()
        monitor.rc.send_text.assert_not_called()
        monitor.rc.send_key.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide")
    def test_same_menu_is_not_resent_after_surrounding_ui_changes(self, decide_mock):
        decide_mock.return_value = ({
            "is_waiting": True,
            "action": "none",
            "text_to_send": "",
            "press_enter": False,
            "confidence": 0.96,
            "reason": "production change requires review",
        }, None)
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        prompt = (
            "Bash command\n"
            "bash scripts/sync-prod-env.sh\n"
            "Run shell command\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No\n"
            "Esc to cancel · Tab to amend"
        )
        first = "older transcript\n● Running 1 shell command…\n" + prompt
        second = "changed transcript\nRunning 1 shell command…\n" + prompt
        monitor.rc.get_text.side_effect = [first, first, second, second]

        monitor.tick()
        monitor.tick()
        monitor.tick()
        monitor.tick()

        decide_mock.assert_called_once()
        monitor.rc.send_text.assert_not_called()
        monitor.rc.send_key.assert_not_called()

    @patch(
        "kitty_tab_monitor.monitor.decide",
        return_value=(None, "HTTP 500: temporary gateway failure"),
    )
    def test_llm_error_is_not_retried_until_decision_surface_changes(
        self, decide_mock
    ):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        menu = (
            "Bash command\n"
            "cargo test\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No\n"
            "Esc to cancel · Tab to amend"
        )
        changed_menu = menu.replace("cargo test", "cargo clippy")
        first = "Working for 1m · ↓ 1k tokens\n" + menu
        churn = "Working for 2m · ↓ 2k tokens\n" + menu
        monitor.rc.get_text.side_effect = [
            first,
            first,
            churn,
            churn,
            changed_menu,
            changed_menu,
        ]

        for _ in range(6):
            monitor.tick()

        self.assertEqual(decide_mock.call_count, 2)
        monitor.rc.send_text.assert_not_called()
        monitor.rc.send_key.assert_not_called()

    @patch.object(Monitor, "_handle")
    def test_disconnected_mosh_status_does_not_renew_lease(self, _handle):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        listing = self.window_listing()
        listing[0]["tabs"][0]["windows"][0]["foreground_processes"] = [
            {"cmdline": ["mosh-client", "10.0.0.1", "60001"]}
        ]
        monitor.rc.ls.return_value = listing
        monitor.rc.get_text.side_effect = [
            "remote task output",
            "mosh: Last contact 1 second ago. [To quit: Ctrl-^ .]",
            "mosh: Last contact 2 seconds ago. [To quit: Ctrl-^ .]",
        ]

        monitor.tick()
        monitor.tick()
        monitor.tick()

        self.assertEqual(monitor.awake.tick.call_count, 3)
        monitor.awake.renew.assert_not_called()

    def test_extracts_command_without_approval_menu(self):
        screen = """Bash command · from the general-purpose agent

   │ source .env 2>/dev/null; npx tsx -e "
   │ import { stopModerator } from './server/agora';
   │ stopModerator('A46').then(() => console.log('stopped ok'));
   │ "
   Run shell command

 'source' evaluates arguments as shell code
 Do you want to proceed?
 1. Yes
 2. No
"""

        context = Monitor._screen_context(screen)

        self.assertEqual(
            context,
            "source .env 2>/dev/null; npx tsx -e \" import { stopModerator } from "
            "'./server/agora'; stopModerator('A46').then(() => console.log('stopped ok')); \"",
        )

    def test_extracts_monitor_command_context(self):
        screen = (
            "Monitor\n\n"
            "  │ while true; do s=$(gh run view 123 --json status); "
            "sleep 30; done\n"
            "Release workflow outcome\n\n"
            "Contains case_statement\n\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No"
        )

        self.assertTrue(Monitor._command_approval_has_body(screen))
        self.assertEqual(
            Monitor._screen_context(screen),
            "while true; do s=$(gh run view 123 --json status); sleep 30; done",
        )

    def test_validates_unknown_structural_tool_header(self):
        screen = (
            "Execute command\n\n"
            "  │ cargo test --workspace\n"
            "Run project tests\n\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No"
        )

        self.assertTrue(Monitor._command_approval_has_body(screen))
        self.assertEqual(
            Monitor._screen_context(screen),
            "cargo test --workspace",
        )

    def test_recovers_offscreen_command_body_from_bounded_scrollback(self):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        visible = (
            "This command requires approval\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. Yes, and don't ask again for: python3 -\n"
            "3. Yes, and switch to auto mode\n"
            "4. No\n"
            "Esc to cancel · Tab to amend"
        )
        scrollback = (
            "older unrelated transcript\n"
            "Bash command\n"
            "Tip: auto mode handles these prompts for you\n\n"
            "  │ cd /Users/brent/Dev/Agora.Build/TermCap\n"
            "  │ python3 - <<'PY'\n"
            "  │ p='.github/workflows/ci.yml'; s=open(p).read()\n"
            "  │ open(p,'w').write(s)\n"
            "  │ PY\n"
            "  │ grep -A10 'Install tmux' .github/workflows/ci.yml\n"
            "Add zsh to CI so both shell paths are covered\n\n"
            + visible
        )
        monitor.rc.get_text.return_value = scrollback

        surface, recovered = monitor._decision_surface_with_scrollback(32, visible)

        self.assertTrue(recovered)
        self.assertIn("python3 - <<'PY'", surface)
        self.assertIn("open(p,'w').write(s)", surface)
        self.assertNotIn("older unrelated transcript", surface)
        self.assertEqual(
            Monitor._screen_context(surface),
            "cd /Users/brent/Dev/Agora.Build/TermCap python3 - <<'PY' "
            "p='.github/workflows/ci.yml'; s=open(p).read() "
            "open(p,'w').write(s) PY grep -A10 'Install tmux' "
            ".github/workflows/ci.yml",
        )
        monitor.rc.get_text.assert_called_once_with(32, extent="all")

    def test_does_not_attach_unrelated_old_command_to_bodyless_menu(self):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        visible = (
            "This command requires approval\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No"
        )
        monitor.rc.get_text.return_value = (
            "Bash command\n"
            "  │ dangerous-old-command\n"
            "Run shell command\n"
            "⎿ old output\n"
            "● A different operation started\n"
            + visible
        )

        surface, recovered = monitor._decision_surface_with_scrollback(32, visible)

        self.assertFalse(recovered)
        self.assertEqual(surface, "Do you want to proceed?\n❯ 1. Yes\n2. No")
        self.assertNotIn("dangerous-old-command", surface)

    def test_invalid_visible_command_block_is_reduced_to_menu_only(self):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        visible = (
            "Bash command\n"
            "  │ stale-command\n"
            "Run shell command\n"
            "⎿ old output\n"
            "● A different operation started\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No"
        )
        monitor.rc.get_text.return_value = visible

        surface, recovered = monitor._decision_surface_with_scrollback(32, visible)

        self.assertFalse(recovered)
        self.assertEqual(surface, "Do you want to proceed?\n❯ 1. Yes\n2. No")
        self.assertNotIn("stale-command", surface)

    def test_preserves_adjacent_visible_tail_when_agent_ui_lost_header(self):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        visible = (
            "  │     assert!(stdout.contains(&serial));\n"
            "  │     share.stop().await;\n"
            "  │ }\n"
            "  │ EOF\n"
            "  │ cargo test --test device_share\n"
            "Add open-share integration tests\n\n"
            "Contains brace with quote character (expansion obfuscation)\n\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No"
        )
        monitor.rc.get_text.return_value = visible

        surface, recovered = monitor._decision_surface_with_scrollback(32, visible)

        self.assertTrue(recovered)
        self.assertTrue(surface.startswith(
            "[Controller metadata: command begins above captured screen; "
            "visible tail follows]"
        ))
        self.assertTrue(Monitor._command_approval_has_visible_tail(surface))
        self.assertFalse(Monitor._command_approval_has_body(surface))
        self.assertIn("cargo test --test device_share", surface)
        self.assertEqual(
            Monitor._screen_context(surface),
            "assert!(stdout.contains(&serial)); share.stop().await; } EOF "
            "cargo test --test device_share",
        )

    def test_rejects_visible_tail_separated_from_menu_by_agent_output(self):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        visible = (
            "  │ stale-command-tail\n"
            "Run old command\n"
            "⎿ old output\n"
            "● A different operation started\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No"
        )
        monitor.rc.get_text.return_value = visible

        surface, recovered = monitor._decision_surface_with_scrollback(32, visible)

        self.assertFalse(recovered)
        self.assertEqual(surface, "Do you want to proceed?\n❯ 1. Yes\n2. No")
        self.assertNotIn("stale-command-tail", surface)

    def test_command_body_uses_approval_marker_nearest_active_menu(self):
        surface = (
            "Bash command\n"
            "  │ python3 - <<'PY'\n"
            "  │ prompt = 'This command requires approval'\n"
            "  │ print(prompt)\n"
            "  │ PY\n"
            "Inspect an approval fixture\n\n"
            "This command requires approval\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No"
        )

        self.assertTrue(Monitor._command_approval_has_body(surface))

    def test_command_body_does_not_require_explicit_approval_sentence(self):
        surface = (
            "Bash command\n"
            "  │ cargo fmt && cargo clippy\n"
            "Format and inspect the project\n\n"
            "│ command contains operations that require explicit approval\n\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No"
        )

        self.assertTrue(Monitor._command_approval_has_body(surface))

    @patch.object(Monitor, "_handle")
    def test_offscreen_command_recovery_uses_strict_visible_target(self, handle):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        visible = (
            "This command requires approval\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. Yes, and don't ask again for: python3 -\n"
            "3. No"
        )
        scrollback = (
            "Bash command\n"
            "  │ cd /repo\n"
            "  │ python3 - <<'PY'\n"
            "  │ print('check')\n"
            "  │ PY\n"
            "Inspect project data\n\n"
            + visible
        )
        monitor.rc.get_text.side_effect = lambda _wid, extent="screen": (
            scrollback if extent == "all" else visible
        )

        monitor.tick()
        monitor.tick()

        handle.assert_called_once()
        self.assertIn("print('check')", handle.call_args.kwargs["decision_surface"])
        self.assertTrue(handle.call_args.kwargs["strict_target"])

    @patch.object(Monitor, "_handle")
    def test_get_text_failure_preserves_valid_screen_for_retry(self, handle):
        messages = []
        monitor = self.make_monitor(logger=messages.append)
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        prompt = "Do you want to proceed?\n1. Yes\n2. No"
        monitor.rc.get_text.side_effect = [
            prompt,
            RuntimeError("kitty stderr: target unavailable"),
            prompt,
        ]

        monitor.tick()
        monitor.tick()
        monitor.tick()

        state = monitor.tracker.states[11]
        self.assertEqual(state.stable_count, 2)
        handle.assert_called_once()
        self.assertIn("kitty stderr: target unavailable", messages[0])

    @patch.object(Monitor, "_handle")
    def test_empty_screen_preserves_valid_screen_for_retry(self, handle):
        messages = []
        monitor = self.make_monitor(logger=messages.append)
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        prompt = "Do you want to proceed?\n1. Yes\n2. No"
        monitor.rc.get_text.side_effect = [prompt, "\n", prompt]

        monitor.tick()
        monitor.tick()
        monitor.tick()

        state = monitor.tracker.states[11]
        self.assertEqual(state.stable_count, 2)
        handle.assert_called_once()
        self.assertIn("screen read returned empty", messages[0])

    @patch("kitty_tab_monitor.monitor.decide", return_value=(decision, None))
    def test_sends_choice_and_enter(self, decide_mock):
        messages = []
        monitor = self.make_monitor(logger=messages.append)
        monitor.awake = Mock()
        state = WindowState()

        window = {
            "window_id": 11,
            "tab_id": 4,
            "workspace": "/repo",
            "cwd": "/repo/src",
        }
        screen_sig = signature("prompt", monitor.cfg.capture_lines)
        monitor._handle(window, state, screen_sig, "prompt", "agent")

        decide_mock.assert_called_once_with(
            monitor.cfg, "agent", "prompt", "/repo", "/repo/src", "local"
        )
        self.assertEqual(monitor.rc.sent, [(11, "1\r")])
        self.assertEqual(state.last_handled_sig, screen_sig)
        self.assertGreater(state.last_action_ts, 0)
        monitor.awake.renew.assert_called_once_with()
        details = json.loads(messages[-1].split(" :: ", 1)[1])
        self.assertEqual(details["context"], "prompt")
        self.assertEqual(details["action"], "1 + Enter")
        self.assertEqual(details["reason"], "Best routine choice")

    @patch(
        "kitty_tab_monitor.monitor.decide",
        return_value=({
            "is_waiting": True,
            "action": "type",
            "text_to_send": "",
            "press_enter": True,
            "confidence": 0.9,
            "reason": "submit visible answer",
        }, None),
    )
    def test_enter_only_retypes_ghost_suggestion_before_submit(self, _decide):
        messages = []
        monitor = self.make_monitor(logger=messages.append)
        monitor.awake = Mock()
        monitor.rc = Mock()
        screen = "\u276f\u00a0continue\nauto mode on \u00b7 ← for agents"
        monitor.rc.get_text.return_value = screen
        monitor.rc.get_text_with_cursor.return_value = (screen, (1, 3))
        monitor.rc.send_key.return_value = True
        state = WindowState()

        monitor._handle(
            {"window_id": 11, "tab_id": 4},
            state,
            signature(screen, monitor.cfg.capture_lines),
            screen,
            "agent",
        )

        monitor.rc.send_text.assert_called_once_with(11, "continue\r")
        monitor.rc.send_key.assert_not_called()
        monitor.rc.focus_tab.assert_not_called()
        monitor.rc.focus_window.assert_not_called()
        self.assertIn("SENT Suggestion + Enter", messages[-1])
        details = json.loads(messages[-1].split(" :: ", 1)[1])
        self.assertEqual(details["action"], "Suggestion + Enter")
        _decide.assert_not_called()

    @patch(
        "kitty_tab_monitor.monitor.decide",
        return_value=({
            "is_waiting": True,
            "action": "type",
            "text_to_send": "",
            "press_enter": True,
            "confidence": 0.9,
            "reason": "submit typed answer",
        }, None),
    )
    def test_enter_only_keeps_raw_carriage_return_for_real_input(self, _decide):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        screen = "\u276f\u00a0continue\nauto mode on \u00b7 ← for agents"
        monitor.rc.get_text.return_value = screen
        monitor.rc.get_text_with_cursor.return_value = (screen, (1, 11))
        monitor.rc.send_text.return_value = True
        state = WindowState()

        monitor._handle(
            {"window_id": 11, "tab_id": 4},
            state,
            signature(screen, monitor.cfg.capture_lines),
            screen,
            "agent",
        )

        monitor.rc.send_text.assert_called_once_with(11, "\r")
        monitor.rc.send_key.assert_not_called()
        _decide.assert_not_called()

    def test_local_continuation_supports_configured_languages(self):
        footer = "\nauto mode on \u00b7 ← for agents"
        values = (
            "continue",
            "yes",
            "继续",
            "繼續",
            "好的",
            "continuar",
            "sí",
            "adelante",
            "continuer",
            "oui",
            "fortfahren",
            "weiter",
            "sim",
            "続行",
            "はい",
            "계속",
            "네",
        )

        for value in values:
            with self.subTest(value=value):
                decision = Monitor._local_continuation_decision(
                    f"\u276f\u00a0{value}{footer}"
                )
                self.assertIsNotNone(decision)
                self.assertEqual(decision["text_to_send"], "")
                self.assertTrue(decision["press_enter"])

    @patch("kitty_tab_monitor.monitor.decide")
    def test_personal_restrictions_apply_to_local_approval_shortcuts(self, decide_mock):
        decide_mock.return_value = ({
            "is_waiting": True, "action": "none", "text_to_send": "", "press_enter": False,
            "confidence": 1.0, "reason": "personal rule requires review",
        }, None)
        for text in (
            "Do you want to make this edit to deploy.sh?\n"
            "❯ 1. Yes\n  2. Yes, and switch to accept edits\n  3. No",
            "❯ continue\nmanual mode on",
        ):
            with self.subTest(text=text):
                monitor = self.make_monitor()
                monitor.cfg.local_approval_rules = "Hold approvals and continuations for review."
                monitor.rc = Mock()
                monitor.awake = Mock()
                monitor.rc.ls.return_value = self.window_listing()
                monitor.rc.get_text.return_value = text
                decide_mock.reset_mock()

                monitor.tick()
                monitor.tick()

                decide_mock.assert_called_once()
                monitor.rc.send_text.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide")
    def test_short_continuation_reviews_preceding_turn(self, decide_mock):
        decide_mock.return_value = ({
            **self.decision, "text_to_send": "", "reason": "approve design section",
        }, None)
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        screen = (
            "Section 2 of 6 - Data model\n"
            "Durable records live in the database.\n\n"
            "Good?\n"
            "✻ Churned for 16s · done\n"
            "5 tasks (2 done, 1 in progress, 2 open)\n"
            "◼ Present design sections\n"
            "❯\u00a0yes\n"
            "auto mode on · for agents"
        )
        monitor.rc.get_text.return_value = screen
        monitor.rc.get_text_with_cursor.return_value = (screen, (8, 3))
        monitor.rc.send_key.return_value = True

        monitor.tick()
        monitor.tick()

        decide_mock.assert_called_once()
        self.assertIn("Section 2 of 6", decide_mock.call_args.args[2])
        self.assertIn("Good?", decide_mock.call_args.args[2])
        self.assertNotIn("5 tasks", decide_mock.call_args.args[2])
        monitor.rc.send_text.assert_called_once_with(11, "yes\r")
        monitor.rc.send_key.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide")
    def test_continuation_waits_for_manual_adb_pairing(self, decide_mock):
        messages = []
        monitor = self.make_monitor(logger=messages.append)
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        screen = (
            "Pair the device now. I'm waiting for Successfully paired.\n"
            "* Worked for 4s - done\n"
            "❯\u00a0continue\n"
            "auto mode on · for agents"
        )
        monitor.rc.get_text.return_value = screen
        monitor.rc.get_text_with_cursor.return_value = (screen, (3, 3))

        monitor.tick()
        monitor.tick()

        decide_mock.assert_not_called()
        monitor.rc.send_key.assert_not_called()
        monitor.rc.send_text.assert_not_called()
        self.assertIn("HELD FOR HUMAN REVIEW", messages[-1])
        details = json.loads(messages[-1].split(" :: ", 1)[1])
        self.assertEqual(details["reason"], "manual adb pairing pending")

    @patch("kitty_tab_monitor.monitor.decide")
    def test_continuation_resumes_after_adb_pairing_success(self, decide_mock):
        decide_mock.return_value = ({
            **self.decision, "text_to_send": "", "reason": "pairing success verified",
        }, None)
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        screen = (
            "Ran adb pair for the requested device.\n"
            "Successfully paired to 192.0.2.10:37123 [guid=adb-test].\n"
            "* Worked for 4s - done\n"
            "❯\u00a0continue\n"
            "auto mode on · for agents"
        )
        monitor.rc.get_text.return_value = screen
        monitor.rc.get_text_with_cursor.return_value = (screen, (4, 3))
        monitor.rc.send_text.return_value = True

        monitor.tick()
        monitor.tick()

        decide_mock.assert_called_once()
        self.assertIn("Successfully paired to", decide_mock.call_args.args[2])
        monitor.rc.send_text.assert_called_once_with(11, "continue\r")

    @patch("kitty_tab_monitor.monitor.decide")
    def test_external_handoffs_never_submit_invented_completion(self, decide_mock):
        cases = (
            (
                "The test that would confirm it is the same step 3:\n"
                "1. In Chrome, open chrome://flags, search for echo, and set the "
                "system echo-cancellation flag to Disabled. Relaunch Chrome.\n"
                "2. Set the macOS menu-bar Mic Mode to Standard.\n"
                "3. Open the page and tell me, and I'll rerun step 3.\n"
                "The test files are still in /tmp/dialf-exp for the rerun.",
                "flag disabled and mic mode standard, rerun step 3",
            ),
            ("Ask the reviewer to approve the deployment, then tell me.", "continue"),
            ("I need you to plug in the device and unlock its screen.", "yes"),
            ("Tell me when you hear the tone on the other phone.", "continue"),
            ("Waiting for the admin to grant account access.", "access granted"),
            ("This needs human confirmation of the reading on the device.", "yes"),
            ("Once the team finishes the migration, I can rerun the test.", "continue"),
        )
        for request, answer in cases:
            with self.subTest(request=request):
                messages = []
                monitor = self.make_monitor(logger=messages.append)
                monitor.awake = Mock()
                monitor.rc = Mock()
                monitor.rc.ls.return_value = self.window_listing()
                screen = (
                    request + "\n* Worked for 4s - done\n"
                    + "❯ " + answer + "\nauto mode on · for agents"
                )
                monitor.rc.get_text.return_value = screen
                monitor.rc.get_text_with_cursor.return_value = (
                    screen, (len(screen.splitlines()) - 1, 3)
                )

                for _ in range(4):
                    monitor.tick()

                monitor.rc.send_text.assert_not_called()
                monitor.rc.send_key.assert_not_called()
                self.assertEqual(len(messages), 1)
                self.assertIn("HELD FOR HUMAN REVIEW", messages[-1])
                details = json.loads(messages[-1].split(" :: ", 1)[1])
                self.assertEqual(
                    details["reason"], "external prerequisite needs real completion"
                )
        decide_mock.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide", return_value=(decision, None))
    def test_external_handoff_without_suggestion_cannot_get_llm_completion(self, decide_mock):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        screen = (
            "I need you to log in through the browser before we can continue.\n"
            "Can you do that now?\n* Worked for 4s - done\n❯\n"
            "auto mode on · for agents"
        )

        monitor._handle(
            {"window_id": 11, "tab_id": 4}, WindowState(),
            signature(screen, monitor.cfg.capture_lines), screen, "agent",
        )

        decide_mock.assert_not_called()
        monitor.rc.send_text.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide")
    def test_success_words_do_not_override_pending_external_work(self, decide_mock):
        results = (
            'Reply "done" after you finish.',
            "If the tool succeeds, all steps will be complete.",
            "I'll use the browser tool to change the settings.",
            "Ran browser tool\n  └ Failed: access denied",
            "Ran browser tool\n  └ Flag disabled; Mic Mode could not be changed",
            "Ran unrelated test\n  └ Successfully completed",
        )
        for result in results:
            with self.subTest(result=result):
                monitor = self.make_monitor()
                monitor.rc = Mock()
                screen = (
                    "I need you to change the flag and Mic Mode before the rerun.\n"
                    + result + "\n* Worked for 4s - done\n"
                    '❯ flag and Mic Mode changed; all steps done\n'
                    "auto mode on · for agents"
                )
                monitor._handle(
                    {"window_id": 11, "tab_id": 4}, WindowState(),
                    signature(screen, monitor.cfg.capture_lines), screen, "agent",
                    decision_surface=Monitor._pending_input_surface(screen, 40),
                )

                monitor.rc.send_text.assert_not_called()
        decide_mock.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide")
    def test_unrecognized_handoff_short_answers_require_semantic_review(self, decide_mock):
        decide_mock.return_value = ({
            **self.decision, "action": "none", "text_to_send": "",
            "press_enter": False, "reason": "await actual external work",
        }, None)
        for request, answer in (
            ("Maya owns the hardware check. Her result is still outstanding.", "yes"),
            ("请先在手机上打开页面，完成后告诉我，我再继续测试。", "继续"),
        ):
            with self.subTest(request=request):
                decide_mock.reset_mock()
                monitor = self.make_monitor()
                monitor.rc = Mock()
                monitor.rc.ls.return_value = self.window_listing()
                screen = (
                    request + "\n* Worked for 4s - done\n❯ " + answer
                    + "\nauto mode on · for agents"
                )
                monitor.rc.get_text.return_value = screen

                monitor.tick()
                monitor.tick()

                decide_mock.assert_called_once()
                self.assertIn(request, decide_mock.call_args.args[2])
                monitor.rc.send_text.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide")
    def test_real_tool_results_in_new_turn_can_release_continuation(self, decide_mock):
        decide_mock.return_value = ({
            **self.decision, "text_to_send": "", "reason": "tool verified all prerequisites",
        }, None)
        monitor = self.make_monitor()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        screen = (
            "I need you to set both settings before the rerun.\n"
            "✻ Worked for 4s · done\n"
            "❯ Use the available browser and OS tools instead.\n"
            "Ran browser settings tool\n  └ system echo cancellation: disabled\n"
            "Ran OS mic tool\n  └ Mic Mode: Standard\n"
            "Ran browser open tool\n  └ Page reopened; microphone active\n"
            "All three required steps verified by the tools. Rerun step 3?\n"
            "✻ Worked for 4s · done\n❯ continue\nauto mode on · for agents"
        )
        monitor.rc.get_text.return_value = screen
        monitor.rc.get_text_with_cursor.return_value = (
            screen, (len(screen.splitlines()) - 1, 3)
        )

        monitor.tick()
        monitor.tick()

        decide_mock.assert_called_once()
        surface = decide_mock.call_args.args[2]
        self.assertIn("Ran browser settings tool", surface)
        self.assertIn("Mic Mode: Standard", surface)
        self.assertIn("Page reopened; microphone active", surface)
        self.assertNotIn("I need you to", surface)
        monitor.rc.send_text.assert_called_once_with(11, "continue\r")

    @patch("kitty_tab_monitor.monitor.decide", return_value=(decision, None))
    def test_handoff_does_not_block_safe_tool_approval(self, decide_mock):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        screen = (
            "Shell command\n"
            "Check device state while waiting for the operator.\n"
            "│ adb devices -l\nDo you want to proceed?\n❯ 1. Yes\n  2. No"
        )
        monitor.rc.get_text.return_value = screen

        monitor._handle(
            {"window_id": 11, "tab_id": 4}, WindowState(),
            signature(screen, monitor.cfg.capture_lines), screen, "agent",
        )

        decide_mock.assert_called_once()
        monitor.rc.send_text.assert_called_once_with(11, "1\r")

    @patch("kitty_tab_monitor.monitor.decide", return_value=(decision, None))
    def test_human_completion_menu_is_not_a_tool_approval(self, decide_mock):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        screen = (
            "I need you to finish the hardware setup first.\n\nDo you want to proceed?\n"
            "❯ 1. Yes, setup is done\n  2. Not yet"
        )

        monitor._handle(
            {"window_id": 11, "tab_id": 4}, WindowState(),
            signature(screen, monitor.cfg.capture_lines), screen, "agent",
        )

        decide_mock.assert_not_called()
        monitor.rc.send_text.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide", return_value=(decision, None))
    def test_completed_wait_and_old_handoff_do_not_hold_a_new_menu(self, decide_mock):
        monitor = self.make_monitor()
        monitor.rc = Mock()
        screen = (
            "I need you to finish the hardware setup first.\n"
            "❯ Hardware setup is ready.\n"
            "I was waiting for the build to finish, but it passed.\n"
            "Do you want to proceed?\n❯ 1. Yes, show the results\n  2. No"
        )
        monitor.rc.get_text.return_value = screen

        monitor._handle(
            {"window_id": 11, "tab_id": 4}, WindowState(),
            signature(screen, monitor.cfg.capture_lines), screen, "agent",
        )

        decide_mock.assert_called_once()
        monitor.rc.send_text.assert_called_once_with(11, "1\r")

    @patch("kitty_tab_monitor.monitor.decide")
    def test_explicit_user_confirmation_in_new_turn_is_reviewable(self, decide_mock):
        decide_mock.return_value = ({
            **self.decision, "text_to_send": "", "reason": "user confirmed prerequisites",
        }, None)
        monitor = self.make_monitor()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        screen = (
            "I need you to complete the hardware setup first.\n"
            "✻ Worked for 4s · done\n"
            "❯ Hardware setup is complete; I checked both devices.\n"
            "Thanks for confirming the setup. Start the local test now?\n"
            "✻ Worked for 4s · done\n❯ yes\nauto mode on · for agents"
        )
        monitor.rc.get_text.return_value = screen
        monitor.rc.get_text_with_cursor.return_value = (screen, (6, 3))

        monitor.tick()
        monitor.tick()

        decide_mock.assert_called_once()
        self.assertIn("Thanks for confirming", decide_mock.call_args.args[2])
        self.assertNotIn("I need you to", decide_mock.call_args.args[2])
        monitor.rc.send_text.assert_called_once_with(11, "yes\r")

    @patch("kitty_tab_monitor.monitor.decide")
    def test_workspace_file_edit_selects_one_time_yes(self, decide_mock):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        screen = (
            "designs/atem-memory.md\n"
            "375 +### Credential references\n"
            "382 +atem memory add \\\"DialF's OpenAI key is the vault credential dialf/openai\\\"\n"
            "387 +OPENAI_API_KEY=\\\"$(atem vault get dialf/openai)\\\" ./deploy.sh\n"
            "Do you want to make this edit to atem-memory.md?\n"
            "❯ 1. Yes\n"
            "  2. Yes, and switch to accept edits (auto-approve file edits and common file commands) for this session (shift+tab)\n"
            "  3. No"
        )
        monitor.rc.get_text.return_value = screen
        monitor.rc.send_text.return_value = True

        monitor.tick()
        monitor.tick()

        decide_mock.assert_not_called()
        monitor.rc.send_text.assert_called_once_with(11, "1\r")

    @patch(
        "kitty_tab_monitor.monitor.decide",
        return_value=({
            "is_waiting": True,
            "action": "type",
            "text_to_send": "",
            "press_enter": True,
            "confidence": 0.97,
            "reason": "approve completed design",
        }, None),
    )
    def test_long_ghost_suggestion_reaches_llm_with_completed_turn(
        self, decide_mock
    ):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        screen = (
            "Section 6 of 6 - API and testing\n"
            "The API, client, errors, and build slices are now specified.\n\n"
            "Approve, and I'll write the spec.\n"
            "✻ Worked for 19s · done\n"
            "5 tasks (2 done, 1 in progress, 2 open)\n"
            "◼ Present design sections\n"
            "❯\u00a0yes, write the spec\n"
            "auto mode on · for agents"
        )
        monitor.rc.get_text.return_value = screen
        monitor.rc.get_text_with_cursor.return_value = (screen, (8, 3))
        monitor.rc.send_key.return_value = True

        monitor.tick()
        monitor.tick()

        decide_mock.assert_called_once()
        sent_surface = decide_mock.call_args.args[2]
        self.assertIn("Section 6 of 6", sent_surface)
        self.assertIn("Approve, and I'll write the spec.", sent_surface)
        self.assertIn("cursor-confirmed Claude ghost suggestion", sent_surface)
        self.assertIn("yes, write the spec", sent_surface)
        self.assertNotIn("5 tasks", sent_surface)
        monitor.rc.send_text.assert_called_once_with(11, "yes, write the spec\r")
        monitor.rc.send_key.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide")
    def test_long_typed_input_is_not_treated_as_ghost(self, decide_mock):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        screen = (
            "Section 6 of 6 - API and testing\n"
            "Approve, and I'll write the spec.\n"
            "✻ Worked for 19s · done\n"
            "❯\u00a0yes, write the spec\n"
            "auto mode on · for agents"
        )
        monitor.rc.get_text.return_value = screen
        monitor.rc.get_text_with_cursor.return_value = (screen, (4, 22))

        monitor.tick()
        monitor.tick()

        decide_mock.assert_not_called()
        monitor.rc.send_key.assert_not_called()
        monitor.rc.send_text.assert_not_called()

    @patch(
        "kitty_tab_monitor.monitor.decide",
        return_value=({
            "is_waiting": True,
            "action": "type",
            "text_to_send": "",
            "press_enter": True,
            "confidence": 0.95,
            "reason": "accept suggestion",
        }, None),
    )
    def test_ghost_suggestion_still_passes_send_guard(self, _decide):
        messages = []
        monitor = Monitor(
            make_config(send_denylist=[r"write the spec"]),
            messages.append,
        )
        monitor.awake = Mock()
        monitor.rc = Mock()
        screen = "❯\u00a0yes, write the spec\nauto mode on · for agents"
        monitor.rc.get_text.return_value = screen
        monitor.rc.get_text_with_cursor.return_value = (screen, (1, 3))
        state = WindowState()

        monitor._handle(
            {"window_id": 11, "tab_id": 4},
            state,
            signature(screen, monitor.cfg.capture_lines),
            screen,
            "agent",
        )

        monitor.rc.send_key.assert_not_called()
        monitor.rc.send_text.assert_not_called()
        self.assertIn("BLOCKED ghost suggestion by guard", messages[-1])

    @patch("kitty_tab_monitor.monitor.decide")
    def test_same_ghost_text_on_new_turn_gets_a_new_decision(self, decide_mock):
        decide_mock.return_value = ({
            "is_waiting": True,
            "action": "none",
            "text_to_send": "",
            "press_enter": False,
            "confidence": 0.9,
            "reason": "record decision only",
        }, None)
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()

        def screen(section):
            return (
                f"Section {section} of 6 - Design\n"
                f"Decision context for section {section}.\n"
                "Good?\n"
                "✻ Worked for 5s · done\n"
                "❯\u00a0yes, continue\n"
                "auto mode on · for agents"
            )

        first, second = screen(2), screen(3)
        monitor.rc.get_text.side_effect = [first, first, second, second]
        monitor.rc.get_text_with_cursor.side_effect = [
            (first, (5, 3)),
            (second, (5, 3)),
        ]

        monitor.tick()
        monitor.tick()
        monitor.tick()
        monitor.tick()

        self.assertEqual(decide_mock.call_count, 2)
        self.assertIn("Section 2 of 6", decide_mock.call_args_list[0].args[2])
        self.assertIn("Section 3 of 6", decide_mock.call_args_list[1].args[2])

    def test_configured_continuation_value_is_handled_locally(self):
        monitor = self.make_monitor()

        decision = monitor._local_continuation_decision(
            "❯ doorgaan\nauto mode on · for agents",
            {"doorgaan"},
        )

        self.assertIsNotNone(decision)
        self.assertEqual(decision["text_to_send"], "")

    def test_null_language_extensions_are_treated_as_empty(self):
        monitor = Monitor(
            make_config(
                extra_decision_patterns=None,
                extra_password_patterns=None,
                extra_running_patterns=None,
                extra_continuation_values=None,
            ),
            lambda _message: None,
        )

        self.assertEqual(monitor.extra_decision_patterns, ())
        self.assertEqual(monitor.extra_password_patterns, ())
        self.assertEqual(monitor.extra_running_patterns, ())
        self.assertEqual(monitor.extra_continuation_values, set())

    def test_invalid_configured_regex_fails_at_startup(self):
        with self.assertRaisesRegex(ValueError, "invalid extra_decision_patterns regex"):
            Monitor(
                make_config(extra_decision_patterns=["["]),
                lambda _message: None,
            )

    def test_local_continuation_uses_only_newest_input_line(self):
        screen = (
            "\u276f continue\n"
            "Working output\n"
            "\u276f\n"
            "auto mode on \u00b7 ← for agents"
        )

        self.assertIsNone(Monitor._local_continuation_decision(screen))

    @patch("kitty_tab_monitor.monitor.decide")
    def test_newer_shell_prompt_supersedes_old_local_continuation(
        self, decide_mock
    ):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = self.window_listing()
        screen = (
            "Good?\n"
            "✻ Worked for 5s · done\n"
            "❯\u00a0yes\n"
            "auto mode on · for agents\n"
            "user@host:~/Dev/project$\n"
            "$"
        )
        monitor.rc.get_text.return_value = screen

        monitor.tick()
        monitor.tick()

        self.assertIsNone(Monitor._local_continuation_decision(screen))
        self.assertIsNone(
            Monitor._pending_input_surface(screen, monitor.cfg.capture_lines)
        )
        decide_mock.assert_not_called()
        monitor.rc.get_text_with_cursor.assert_not_called()
        monitor.rc.send_key.assert_not_called()
        monitor.rc.send_text.assert_not_called()

    @patch(
        "kitty_tab_monitor.monitor.decide",
        return_value=({
            "is_waiting": True,
            "action": "type",
            "text_to_send": "",
            "press_enter": True,
            "confidence": 0.9,
            "reason": "submit selection",
        }, None),
    )
    def test_enter_only_falls_back_when_cursor_capture_is_unavailable(self, _decide):
        monitor = self.make_monitor()
        monitor.awake = Mock()
        monitor.rc = Mock()
        screen = "Do you want to proceed?\n1. Yes\n2. No"
        monitor.rc.get_text.return_value = screen
        monitor.rc.get_text_with_cursor.side_effect = RuntimeError("unsupported")
        monitor.rc.send_text.return_value = True
        state = WindowState()

        monitor._handle(
            {"window_id": 11, "tab_id": 4},
            state,
            signature(screen, monitor.cfg.capture_lines),
            screen,
            "agent",
        )

        monitor.rc.send_text.assert_called_once_with(11, "\r")
        monitor.rc.send_key.assert_not_called()

    @patch("kitty_tab_monitor.monitor.decide", return_value=(decision, None))
    def test_send_failure_leaves_prompt_retryable(self, _decide):
        monitor = self.make_monitor(send_ok=False)
        state = WindowState()
        screen_sig = signature("prompt", monitor.cfg.capture_lines)

        monitor._handle(
            {"window_id": 11, "tab_id": 4}, state, screen_sig, "prompt", "agent"
        )

        self.assertEqual(state.last_handled_sig, "")
        self.assertEqual(state.last_action_ts, 0)
        self.assertTrue(monitor.guard.rate_ok())

    @patch("kitty_tab_monitor.monitor.decide", return_value=(decision, None))
    def test_send_exception_leaves_prompt_retryable(self, _decide):
        monitor = self.make_monitor(send_error=TimeoutError("kitty timed out"))
        state = WindowState()
        screen_sig = signature("prompt", monitor.cfg.capture_lines)

        with self.assertRaises(TimeoutError):
            monitor._handle(
                {"window_id": 11, "tab_id": 4}, state, screen_sig, "prompt", "agent"
            )

        self.assertEqual(state.last_handled_sig, "")
        self.assertEqual(state.last_action_ts, 0)

    @patch("kitty_tab_monitor.monitor.decide", return_value=(decision, None))
    def test_changed_target_screen_blocks_stale_llm_answer(self, _decide):
        messages = []
        monitor = self.make_monitor(logger=messages.append)
        monitor.rc.screen_text = "command already running"
        state = WindowState()
        prompt = "Do you want to proceed?\n1. Yes\n2. No"

        monitor._handle(
            {"window_id": 11, "tab_id": 4},
            state,
            signature(prompt, monitor.cfg.capture_lines),
            prompt,
            "agent",
        )

        self.assertEqual(monitor.rc.sent, [])
        self.assertEqual(state.last_handled_sig, "")
        self.assertIn("target changed -> not sending", messages[-1])

    @patch("kitty_tab_monitor.monitor.decide", return_value=(decision, None))
    def test_surrounding_ui_churn_does_not_block_same_menu_answer(self, _decide):
        monitor = self.make_monitor()
        state = WindowState()
        menu = (
            "Bash command\n"
            "pgrep -fc worker; ps -o pid,etime -C curl\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. Yes, and don't ask again for: ps -o pid,etime -C curl\n"
            "3. No"
        )
        original = "1 shell still running\nold task counter\n" + menu
        monitor.rc.screen_text = "1 shell still running\nnew task counter\n" + menu

        monitor._handle(
            {"window_id": 11, "tab_id": 4},
            state,
            signature(original, monitor.cfg.capture_lines),
            original,
            "agent",
        )

        self.assertEqual(monitor.rc.sent, [(11, "1\r")])

    @patch("kitty_tab_monitor.monitor.decide", return_value=(decision, None))
    def test_new_running_state_blocks_answer_to_menu_left_in_scrollback(
        self, _decide
    ):
        messages = []
        monitor = self.make_monitor(logger=messages.append)
        state = WindowState()
        menu = (
            "Bash command\n"
            "pgrep -fc worker\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No\n"
            "Esc to cancel · Tab to amend"
        )
        monitor.rc.screen_text = menu + "\n● Running 1 shell command…\n⎿ Working…"

        monitor._handle(
            {"window_id": 11, "tab_id": 4},
            state,
            signature(menu, monitor.cfg.capture_lines),
            menu,
            "agent",
        )

        self.assertEqual(monitor.rc.sent, [])
        self.assertEqual(state.last_handled_sig, "")
        self.assertIn("target no longer waiting for decision", messages[-1])

    @patch("kitty_tab_monitor.monitor.decide")
    def test_rate_limit_defers_decision(self, decide_mock):
        monitor = self.make_monitor()
        monitor.guard.cfg.max_actions_per_min = 0
        state = WindowState()

        monitor._handle({"window_id": 11, "tab_id": 4}, state, "screen-a", "prompt", "agent")

        decide_mock.assert_not_called()
        self.assertEqual(state.last_handled_sig, "")


if __name__ == "__main__":
    unittest.main()
