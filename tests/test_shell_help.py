import json
import threading
import unittest
from unittest.mock import Mock, patch

from kitty_tab_monitor.config import Config
from kitty_tab_monitor.kitty_rc import KittyRC
from kitty_tab_monitor.shell_context import shell_round
from kitty_tab_monitor.shell_help import FailureHelp, ModelHelpError, _explain_window, _local_hint, explain


def screen(command="tmux rename-panel claude", output="unknown command: rename-panel",
           status=" C:1", draft="", tmux='[work]0:shell* 1:agent  "shell" 07:36'):
    return (f"# brent@truck in ~/Dev/app on git:main [7:36:11]\n\n$ {command}\n\n"
            f"{output}\n\n# brent@truck in ~/Dev/app on git:main [7:36:17]{status}\n"
            f"\n$ {draft}\n\n{tmux}")


class ShellContextTests(unittest.TestCase):
    def test_latest_command_in_remote_tmux(self):
        older = "brent@truck:~$ old\nfatal: stale error\n"
        for program in ("tmux", "ssh", "mosh-client"):
            window = {"foreground_processes": [{"cmdline": [program]}]}
            with self.subTest(program=program):
                result = shell_round(window, older + screen())
                self.assertEqual(result.command, "tmux rename-panel claude")
                self.assertEqual(result.output, "unknown command: rename-panel")
                self.assertEqual(result.exit_code, 1)
                self.assertTrue(result.failed)
                self.assertTrue(shell_round(window, screen(status="")).failed)

    def test_success_cancellations_and_routine_exit_codes_stay_quiet(self):
        window = {"foreground_processes": [{"cmdline": ["zsh"]}]}
        for text in (
            screen(command="tmux rename-window claude", output="", status=""),
            screen(status=" C:0"),
            screen(output="^C", status=" C:130"),
            screen(command="grep app settings.txt", output=""),
            screen(command="diff old new", output="1,2c1,2"),
        ):
            with self.subTest(text=text):
                self.assertFalse(shell_round(window, text).failed)

    def test_unknown_input_agents_and_credentials_are_excluded(self):
        window = {"foreground_processes": [{"cmdline": ["ssh", "genie"]}]}
        for text in (
            screen(command="codex"),
            screen(command="cd /tmp && claude"),
            screen(output="\u203a Ask Codex to do anything"),
            screen(output="mosh: Last contact 20 seconds ago"),
            screen(output="| table \u2502 ambiguous pane"),
            screen(command="curl --token synthetic"),
            screen(output='{"api_key":"synthetic"}'),
            screen(command="printenv", output="VALUE=synthetic"),
            "$ unknown\nerror: failure\n$",
        ):
            with self.subTest(text=text):
                self.assertIsNone(shell_round(window, text))
        self.assertIsNone(shell_round({"foreground_processes": [{"cmdline": ["codex"]}]}, screen()))

    def test_background_status_churn_preserves_identity_but_window_switch_does_not(self):
        window = {"foreground_processes": [{"cmdline": ["tmux"]}]}
        base = shell_round(window, screen())
        self.assertEqual(base.identity, shell_round(window, screen(draft="next", tmux=(
            '[work]0:shell* 1:agent  "working" 07:37'))).identity)
        self.assertNotEqual(base.identity, shell_round(window, screen(tmux=(
            '[work]0:shell 1:agent*  "working" 07:37'))).identity)

    def test_local_hints_match_the_command_and_visible_error_without_exit_status(self):
        window = {"foreground_processes": [{"cmdline": ["zsh"]}]}
        cases = (
            ("git status", "fatal: not a git repository (or any parent directory): .git", "pwd"),
            ("git statsu", "git: 'statsu' is not a git command. See 'git --help'.", "git status"),
            ("cd src", "cd: no such file or directory: src", "pwd\nls -a"),
            ("npm run build", 'npm error Missing script: "build"', "npm run"),
            ("python3 main.py", "ModuleNotFoundError: No module named 'yaml'", "python3 -m pip list"),
            ("missing-tool arg", "zsh: command not found: missing-tool", "command -v missing-tool"),
            ("missing-tool arg", "bash: line 1: missing-tool: command not found", "command -v missing-tool"),
        )
        for command, output, hint in cases:
            with self.subTest(command=command, output=output):
                result = shell_round(window, screen(command, output, status=""))
                self.assertTrue(result.failed)
                self.assertTrue(_local_hint(result).startswith(hint + "\n"))

    def test_local_hints_skip_ambiguous_commands_and_successes(self):
        window = {"foreground_processes": [{"cmdline": ["zsh"]}]}
        for command, output, status in (
            ("git statsu", "git: 'statsu' is not a git command.", " C:0"),
            ("git statsu --unknown", "git: 'statsu' is not a git command.", " C:1"),
            ("git pish", "git: 'pish' is not a git command.", " C:1"),
            ("ls", "zsh: command not found: other-tool", " C:1"),
            ("tmux rename-pane hello", "permission denied", " C:1"),
        ):
            with self.subTest(command=command, status=status):
                self.assertEqual(_local_hint(shell_round(window, screen(command, output, status))), "")


class ShellHelpTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Config(openai_api_key="synthetic")
        self.rc = Mock(spec=KittyRC)
        self.rc.socket = "unix:/tmp/kitty-test"
        self.window = {"id": 7, "title": "remote shell", "is_focused": True,
                       "foreground_processes": [{"pid": 17, "cmdline": ["mosh-client"]}]}
        self.rc.ls.return_value = [{"is_focused": True, "tabs": [
            {"is_active": True, "windows": [self.window]},
        ]}]
        self.rc.get_text.return_value = screen()
        self.scan = FailureHelp(self.cfg, self.rc, Mock(), lambda _: True, None)

    @patch("kitty_tab_monitor.shell_help._show")
    @patch("kitty_tab_monitor.shell_help._remember")
    @patch("kitty_tab_monitor.shell_help.explain", return_value="tmux select-pane -T claude")
    @patch("kitty_tab_monitor.shell_help.time.monotonic")
    def test_automatic_waits_one_second_and_preserves_background_focus(self, clock, model, remember, show):
        self.window["is_focused"] = False
        with patch.object(threading, "Thread", side_effect=lambda target, args, daemon: Mock(
                start=lambda: target(*args))):
            for value in (10, 10.99):
                clock.return_value = value
                self.scan.tick()
                model.assert_not_called()
            clock.return_value = 11
            self.scan.tick()
            self.scan.tick()
        model.assert_called_once()
        remember.assert_called_once()
        show.assert_not_called()
        self.rc.send_key.assert_not_called()
        self.rc.send_text.assert_not_called()

    @patch("kitty_tab_monitor.shell_help.threading.Thread")
    @patch("kitty_tab_monitor.shell_help.time.monotonic")
    def test_draft_and_new_command_cancel_a_pending_failure(self, clock, worker):
        clock.return_value = 10
        self.scan.tick()
        self.rc.get_text.return_value = screen(draft="ls")
        clock.return_value = 11
        self.scan.tick()
        self.rc.get_text.return_value = screen(command="tmux rename-window claude", output="", status="")
        clock.return_value = 12
        self.scan.tick()
        self.assertFalse(self.scan.pending)
        worker.assert_not_called()

    @patch("kitty_tab_monitor.shell_help._show")
    @patch("kitty_tab_monitor.shell_help._remember")
    def test_overlay_rechecks_input_after_model_returns(self, remember, show):
        command = shell_round(self.window, screen())
        self.scan.active = 1
        self.scan.results.put((7, command.identity, "tmux select-pane -T claude", ""))
        self.rc.get_text.side_effect = [screen(), screen(draft="next command")]

        self.scan.tick()

        remember.assert_called_once()
        show.assert_not_called()

    @patch("kitty_tab_monitor.shell_help._show", return_value=True)
    @patch("kitty_tab_monitor.shell_help._remembered", return_value="tmux select-pane -T claude")
    @patch("kitty_tab_monitor.shell_help.explain")
    def test_manual_shortcut_opens_saved_suggestion_without_request(self, model, _cached, show):
        self.assertEqual(_explain_window(self.cfg, self.rc, 7), 0)
        model.assert_not_called()
        show.assert_called_once_with(self.rc, 7, "tmux select-pane -T claude")

    @patch("kitty_tab_monitor.shell_help._show", return_value=True)
    @patch("kitty_tab_monitor.shell_help._remember")
    @patch("kitty_tab_monitor.shell_help._remembered", return_value="")
    @patch("kitty_tab_monitor.shell_help.explain", return_value="Renamed the tmux window.")
    def test_manual_explains_success(self, model, _cached, _remember, show):
        self.rc.get_text.return_value = screen(command="tmux rename-window claude", output="", status="")
        self.assertEqual(_explain_window(self.cfg, self.rc, 7), 0)
        self.assertFalse(model.call_args.args[1].failed)
        self.assertFalse(model.call_args.kwargs["automatic"])
        show.assert_called_once_with(self.rc, 7, "Renamed the tmux window.")

    @patch("kitty_tab_monitor.shell_help._post_stream", return_value=("tmux rename-window claude\x1b\x07", None))
    def test_model_receives_only_the_command_and_bounded_output(self, request):
        command = shell_round(self.window, screen(output="large output\n" + "x" * 5000))
        self.assertEqual(explain(self.cfg, command, True), "tmux rename-window claude")
        message = json.loads(request.call_args.args[1]["messages"][-1]["content"])
        self.assertEqual(set(message), {"command", "exit_status", "output_tail"})
        self.assertLessEqual(len(message["output_tail"]), 4000)

    @patch("kitty_tab_monitor.shell_help._post_stream", return_value=(None, "HTTP 400: untrusted response body"))
    def test_provider_error_falls_back_to_local_tmux_hint(self, _request):
        command = shell_round(self.window, screen(command="tmux rename-pannel hello",
                                                  output="unknown command: rename-pannel"))
        answer = explain(self.cfg, command, True)
        self.assertTrue(answer.startswith("tmux select-pane -T hello\n"))
        self.assertIn("tmux rename-window hello", answer)
        self.assertIn("HTTP 400", answer)
        self.assertNotIn("untrusted response body", answer)

    @patch("kitty_tab_monitor.shell_help._show")
    @patch("kitty_tab_monitor.shell_help._remember")
    @patch("kitty_tab_monitor.shell_help.explain", side_effect=ModelHelpError("The model request failed (HTTP 400)."))
    def test_unhandled_provider_error_is_visible_and_not_cached(self, _model, remember, show):
        command = shell_round(self.window, screen())
        self.scan.active = 1
        self.scan._request(7, command)
        self.scan.tick()
        show.assert_called_once_with(self.rc, 7, "The model request failed (HTTP 400).")
        remember.assert_not_called()

    def test_overlay_requires_the_focused_source_window(self):
        rc = KittyRC()
        rc.ls = self.rc.ls
        rc._run = Mock(return_value=Mock(returncode=0))
        self.assertTrue(rc.launch_focused_overlay(7, ["python3", "/script", "--display=answer"]))
        args = rc._run.call_args.args[0]
        self.assertEqual(args[args.index("--match") + 1], "window_id:7 and state:focused")
        self.assertEqual(args[args.index("--source-window") + 1], "id:7 and state:focused")
        self.window["is_focused"] = False
        rc._run.reset_mock()
        self.assertFalse(rc.launch_focused_overlay(7, ["python3", "/script", "--display=answer"]))
        rc._run.assert_not_called()
