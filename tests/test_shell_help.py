import json
import threading
import unittest
from unittest.mock import Mock, patch

from kitty_tab_monitor.config import Config
from kitty_tab_monitor.kitty_rc import KittyRC
from kitty_tab_monitor.shell_context import shell_round
from kitty_tab_monitor.shell_help import (
    FailureHelp, ModelHelpError, _explain_window, _help_layout, _local_hint, _manual_round, explain,
)


def screen(command="tmux rename-panel claude", output="unknown command: rename-panel",
           status=" C:1", draft="", tmux='[work]0:shell* 1:agent  "shell" 07:36'):
    return (f"# brent@truck in ~/Dev/app on git:main [7:36:11]\n\n$ {command}\n\n"
            f"{output}\n\n# brent@truck in ~/Dev/app on git:main [7:36:17]{status}\n"
            f"\n$ {draft}\n\n{tmux}")


ATEM_HELP = """A terminal that connects builders, Agora platform, and AI agents.

Usage: atem [COMMAND]

Commands:
  token    Generate Agora RTC/RTM tokens
  status   Show account, pairing, verification and credential status (read-only, offline)
  cred     This device's keys: unlock with Touch ID on your Mac, lock

Options:
  -h, --help
          Print help (see a summary with '-h')"""


class ShellContextTests(unittest.TestCase):
    def test_manual_recognizes_tmux_command_at_viewport_top_without_its_header(self):
        window = {"foreground_processes": [{"cmdline": ["mosh-client"]}]}
        text = screen(command="atem --help", output=ATEM_HELP + "\n(base)", status="")
        text = text[text.index("$ atem --help"):]

        command = shell_round(window, text, full_output=True)

        self.assertEqual(command.command, "atem --help")
        self.assertEqual(command.output, ATEM_HELP + "\n(base)")
        self.assertIsNone(shell_round(window, text))
        self.assertIsNone(shell_round(window, "unrecognized output\n" + text, full_output=True))
        self.assertIsNone(shell_round(window, text.replace("\n$ ", "\n$ draft"), full_output=True))

    def test_help_output_accepts_environment_labels_around_an_idle_prompt(self):
        window = {"foreground_processes": [{"cmdline": ["mosh-client"]}]}
        for prompt in ("(base) $", "$     (base)", "$\n\n(base)", "(base)\n$"):
            with self.subTest(prompt=prompt):
                text = screen(command="atem --help", output=ATEM_HELP, status="").replace(
                    "\n$ \n\n", "\n" + prompt + "\n\n",
                )
                command = shell_round(window, text)
                self.assertEqual(command.command, "atem --help")
                self.assertEqual(command.output, ATEM_HELP)
                self.assertFalse(command.draft)
                self.assertFalse(command.failed)

    def test_environment_label_alone_needs_local_prompt_and_command_metadata(self):
        text = "$ atem --help\n" + ATEM_HELP + "\n(base)\n"
        window = {"foreground_processes": [{"cmdline": ["zsh"]}]}
        self.assertIsNone(shell_round(window, text))
        window.update(at_prompt=True, last_reported_cmdline="atem --help")
        command = shell_round(window, text)
        self.assertEqual(command.command, "atem --help")
        self.assertEqual(command.output, ATEM_HELP)
        self.assertIsNone(shell_round(dict(window, last_reported_cmdline="something else"), text))
        self.assertIsNone(shell_round(dict(window, foreground_processes=[{"cmdline": ["mosh"]}]), text))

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

    def test_help_centers_content_and_keeps_the_close_hint_at_the_bottom(self):
        hint = "\x1b[19;35H\x1b[2mEnter: close\x1b[22m"
        content = "Shell command help\n\ngit status"
        expected = "\x1b[2J\x1b[H" + "\r\n" * 6 + " " * 31 + "Shell command help"
        self.assertTrue(_help_layout(content, 80, 20).startswith(expected))
        for answer in (content, content + "\n\nShow the working tree status."):
            self.assertTrue(_help_layout(answer, 80, 20).endswith(hint))

    def test_help_keeps_long_content_in_scrollback_in_a_short_pane(self):
        content = "Shell command help\n\n" + "x" * 70
        rendered = _help_layout(content, 30, 5)
        self.assertIn("\r\n".join((" " + "x" * 28, " " + "x" * 28, " " + "x" * 14))
                      + "\r\n" * 4, rendered)
        self.assertIn("\x1b[4;10H\x1b[2mEnter: close\x1b[22m", rendered)

    def test_short_help_wraps_in_a_narrower_column_than_long_help(self):
        line = "alpha " * 11 + "omega"
        short = _help_layout("Shell command help\n\n" + line, 80, 20)
        long = _help_layout("Shell command help\n\n" + "\n".join([line] * 12), 80, 20)

        self.assertIn(" " * 16 + ("alpha " * 8).rstrip() + "\r\n", short)
        self.assertIn(" " * 4 + line + "\r\n", long)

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

    @patch("kitty_tab_monitor.shell_help._show", return_value=True)
    @patch("kitty_tab_monitor.shell_help._remember")
    @patch("kitty_tab_monitor.shell_help._remembered", return_value="")
    @patch("kitty_tab_monitor.shell_help.explain", return_value="Lists Atem's commands and options.")
    def test_manual_explains_a_help_command_scrolled_off_screen(self, model, _cached, _remember, show):
        output = ATEM_HELP + "\n" + "\n".join(f"output line {i}" for i in range(500))
        full_text = screen(command="atem --help", output=output, status="").replace(
            "\n$ \n\n", "\n(base) $\n\n",
        )
        visible = "\n".join(full_text.splitlines()[-25:])
        self.rc.get_text.side_effect = lambda wid, extent="screen": (
            "old output\n" + full_text if extent == "all" else visible
        )

        self.assertEqual(_explain_window(self.cfg, self.rc, 7), 0)
        command = model.call_args.args[1]
        self.assertEqual(command.command, "atem --help")
        self.assertEqual(command.output, output)
        self.assertFalse(model.call_args.kwargs["automatic"])
        _cached.assert_called_once_with(self.rc, 7, command.identity + "-detailed")
        show.assert_called_once_with(self.rc, 7, "Lists Atem's commands and options.")

    def test_manual_uses_kitty_command_output_at_a_local_prompt(self):
        self.window.update(foreground_processes=[{"cmdline": ["zsh"]}], at_prompt=True,
                           last_reported_cmdline="atem --help", last_cmd_exit_status=0)
        window = {
            **self.window, "window_id": 7, "session_type": "local",
        }
        output = ATEM_HELP + "\n\n$ example\nExample output"
        self.rc.get_text.side_effect = lambda wid, extent="screen": (
            output + "\n" if extent == "last_cmd_output" else "$ example\nExample output\n(base)\n"
        )

        command = _manual_round(self.rc, window)

        self.assertEqual(command.command, "atem --help")
        self.assertEqual(command.output, output)
        self.assertEqual(command.exit_code, 0)
        self.rc.get_text.assert_any_call(7, extent="last_cmd_output")

    def test_manual_checks_for_credentials_before_any_output_is_shortened(self):
        output = 'api_key="synthetic"\n' + "\n".join(f"output line {i}" for i in range(500))
        full_text = screen(command="atem --help", output=output, status="")
        visible = "\n".join(full_text.splitlines()[-25:])
        self.rc.get_text.side_effect = lambda wid, extent="screen": (
            full_text if extent == "all" else visible
        )
        self.assertIsNone(_manual_round(self.rc, {**self.window, "window_id": 7}))

    @patch("kitty_tab_monitor.shell_help._post_stream")
    def test_manual_sends_full_output_and_retries_on_context_limits(self, request):
        output = "first line\n" + "x" * 7000 + "\nlast line"
        text = screen(command="atem --help", output=output, status="")
        command = shell_round(self.window, text, full_output=True)
        self.assertNotEqual(command.identity, shell_round(self.window, text).identity)
        sent = []

        def provider(_cfg, body):
            sent.append(json.loads(body["messages"][-1]["content"]))
            if len(sent) == 1:
                return None, "HTTP 400: maximum context length exceeded"
            return "Atem's help output.", None

        request.side_effect = provider
        answer = explain(self.cfg, command, automatic=False)

        self.assertEqual(sent[0], {"command": "atem --help", "output": output})
        self.assertTrue(sent[1]["output"].startswith("first line\n"))
        self.assertTrue(sent[1]["output"].endswith("\nlast line"))
        self.assertIn("characters omitted", sent[1]["output"])
        self.assertIn("shortened output excerpt", answer)

    @patch("kitty_tab_monitor.shell_help._post_stream", return_value=("Git reported an error.", None))
    def test_manual_explanation_keeps_known_exit_statuses(self, request):
        command = shell_round(self.window, screen(command="git status", status=" C:1"))
        self.assertEqual(explain(self.cfg, command, automatic=False), "Git reported an error.")
        messages = request.call_args.args[1]["messages"]
        self.assertEqual(json.loads(messages[-1]["content"])["exit_status"], 1)
        self.assertIn("Omit commentary about missing status metadata", messages[0]["content"])

    @patch("kitty_tab_monitor.shell_help._post_stream")
    def test_explanation_depth_depends_on_output_and_trigger(self, request):
        request.return_value = ("x" * 3000, None)
        substantial = shell_round(
            self.window, screen(output="\n".join(f"Output line {i}" for i in range(12)), status=""),
        )
        straightforward = shell_round(self.window, screen())
        for command, automatic, detailed, length in (
            (substantial, False, True, 3000),
            (straightforward, False, False, 2400),
            (substantial, True, False, 2400),
        ):
            with self.subTest(automatic=automatic, detailed=detailed):
                self.assertEqual(len(explain(self.cfg, command, automatic)), length)
                prompt = request.call_args.args[1]["messages"][0]["content"]
                self.assertIn("give the corrected command or next action", prompt)
                self.assertEqual("Explain substantial output" in prompt, detailed)

    @patch("kitty_tab_monitor.shell_help._show", return_value=True)
    @patch("kitty_tab_monitor.shell_help.explain")
    def test_manual_ignores_scrollback_after_a_prompt_change(self, model, show):
        full_text = screen(command="atem --help", output=ATEM_HELP, status="")
        self.rc.get_text.side_effect = [full_text.split("\n", 5)[-1], screen(command="git status")]
        self.assertEqual(_explain_window(self.cfg, self.rc, 7), 0)
        model.assert_not_called()
        show.assert_called_once_with(self.rc, 7, "No completed shell command and output could be identified here.")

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
