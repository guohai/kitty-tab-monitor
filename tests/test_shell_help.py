import json
import threading
import unittest
from unittest.mock import Mock, patch

from kitty_tab_monitor.config import Config
from kitty_tab_monitor.kitty_rc import KittyRC
from kitty_tab_monitor.shell_context import shell_round
from kitty_tab_monitor.shell_help import (
    FailureHelp, ModelHelpError, _local_hint, _manual_round, explain, open_for_window,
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

    def test_narrowing_the_tmux_window_keeps_the_identity(self):
        # Opening the pane narrows the window; tmux then cuts its window list and drops spacing.
        window = {"foreground_processes": [{"cmdline": ["tmux"]}]}
        wide = shell_round(window, screen(tmux='[astation] 0:claude 1:zsh 2:codex- 3:zsh*  "Brents-Working-Truck" 00:50 12-Dec-26'))
        narrow = shell_round(window, screen(tmux='[astation]<:zsh  2:codex- 3:zsh*"Brents-Working-Truck" 00:53 12-Dec-26'))
        self.assertIsNotNone(narrow)
        self.assertEqual(wide.identity, narrow.identity)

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
        self.cfg = Config(api_key="monitor-gateway-key", base_url="https://gateway.example/v1",
                          assistant_api_key="synthetic")
        self.rc = Mock(spec=KittyRC)
        self.rc.socket = "unix:/tmp/kitty-test"
        self.window = {"id": 7, "title": "remote shell", "is_focused": True,
                       "foreground_processes": [{"pid": 17, "cmdline": ["mosh-client"]}]}
        self.rc.ls.return_value = [{"is_focused": True, "tabs": [
            {"id": 3, "is_active": True, "layout": "fat", "windows": [self.window]},
        ]}]
        self.rc.get_text.return_value = screen()
        self.log = Mock()
        no_pause = patch("kitty_tab_monitor.shell_help.RETRY_PAUSE_SECONDS", 0)
        no_pause.start()
        self.addCleanup(no_pause.stop)
        self.scan = FailureHelp(self.cfg, self.rc, self.log, lambda _: True, None)

    def run_scan_synchronously(self, clock, *times):
        with patch.object(threading, "Thread", side_effect=lambda target, args, daemon: Mock(
                start=lambda: target(*args))):
            for value in times:
                clock.return_value = value
                self.scan.tick()

    @patch("kitty_tab_monitor.shell_help.FailureHelp._deliver")
    @patch("kitty_tab_monitor.shell_help._remember")
    @patch("kitty_tab_monitor.shell_help.explain", return_value="tmux select-pane -T claude")
    @patch("kitty_tab_monitor.shell_help.time.monotonic")
    def test_automatic_waits_one_second_and_preserves_background_focus(self, clock, model, remember, deliver):
        self.window["is_focused"] = False
        self.run_scan_synchronously(clock, 10, 10.99)
        model.assert_not_called()
        self.run_scan_synchronously(clock, 11, 11)
        model.assert_called_once()
        remember.assert_called_once()
        deliver.assert_not_called()
        self.rc.send_key.assert_not_called()
        self.rc.send_text.assert_not_called()

    @patch("kitty_tab_monitor.shell_help.open_assistant", return_value=True)
    @patch("kitty_tab_monitor.shell_help.post_to_inbox")
    @patch("kitty_tab_monitor.shell_help._remember")
    @patch("kitty_tab_monitor.shell_help.explain", return_value="tmux select-pane -T claude")
    @patch("kitty_tab_monitor.shell_help.time.monotonic")
    def test_automatic_failure_opens_the_pane_without_taking_focus(self, clock, _model, _remember, inbox, opener):
        self.run_scan_synchronously(clock, 10, 11, 11)

        entry = inbox.call_args.args[2]
        self.assertEqual(inbox.call_args.args[:2], ("unix:/tmp/kitty-test", 7))
        self.assertEqual(entry["type"], "explanation")
        self.assertEqual(entry["answer"], "tmux select-pane -T claude")
        self.assertIn("$ tmux rename-panel claude", entry["context"])
        self.assertIn("unknown command: rename-panel", entry["context"])
        opener.assert_called_once_with(self.rc, self.cfg, 7, take_focus=False)
        self.rc.send_key.assert_not_called()
        self.rc.send_text.assert_not_called()
        self.rc.focus_window.assert_not_called()

    @patch("kitty_tab_monitor.shell_help.explain")
    @patch("kitty_tab_monitor.shell_help.time.monotonic")
    def test_failure_help_waits_for_the_assistant_key(self, clock, model):
        self.cfg.assistant_api_key = ""
        self.run_scan_synchronously(clock, 10, 11, 12)
        model.assert_not_called()
        self.rc.ls.assert_not_called()
        self.assertEqual(self.log.call_count, 1)
        self.assertIn("KTM_ASSISTANT_API_KEY", self.log.call_args.args[0])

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

    @patch("kitty_tab_monitor.shell_help.FailureHelp._deliver")
    @patch("kitty_tab_monitor.shell_help._remember")
    def test_pane_rechecks_input_after_model_returns(self, remember, deliver):
        command = shell_round(self.window, screen())
        self.scan.active = 1
        self.scan.results.put((7, command, "tmux select-pane -T claude", ""))
        self.rc.get_text.side_effect = [screen(), screen(draft="next command")]

        self.scan.tick()

        remember.assert_called_once()
        deliver.assert_not_called()

    @patch("kitty_tab_monitor.shell_help.FailureHelp._deliver")
    @patch("kitty_tab_monitor.shell_help._remember")
    @patch("kitty_tab_monitor.shell_help.explain", side_effect=ModelHelpError("The model request failed (HTTP 400)."))
    def test_provider_error_is_logged_without_opening_a_pane_or_caching(self, _model, remember, deliver):
        command = shell_round(self.window, screen())
        self.scan.active = 1
        self.scan._request(7, command)
        self.scan.tick()
        deliver.assert_not_called()
        remember.assert_not_called()
        self.assertIn("HTTP 400", self.log.call_args.args[0])

    @patch("kitty_tab_monitor.shell_help.open_assistant", return_value=True)
    @patch("kitty_tab_monitor.shell_help.post_to_inbox")
    def test_shortcut_opens_the_pane_with_focus_and_asks_for_an_explanation(self, inbox, opener):
        self.assertEqual(open_for_window(self.cfg, self.rc, 7), 0)
        inbox.assert_called_once_with("unix:/tmp/kitty-test", 7, {"type": "explain"})
        opener.assert_called_once_with(self.rc, self.cfg, 7, take_focus=True)

    @patch("kitty_tab_monitor.shell_help.open_assistant")
    @patch("kitty_tab_monitor.shell_help.post_to_inbox")
    def test_shortcut_inside_a_pane_returns_to_its_window(self, inbox, opener):
        self.window["user_vars"] = {"ktm_assistant_target": "4"}
        self.rc.focus_window.return_value = True
        self.assertEqual(open_for_window(self.cfg, self.rc, 7), 0)
        self.rc.focus_window.assert_called_once_with(4)
        inbox.assert_not_called()
        opener.assert_not_called()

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

        def provider(_endpoint, body, **_options):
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

    @patch("kitty_tab_monitor.shell_help._post_stream")
    def test_streamed_text_is_never_retried_or_hidden(self, request):
        command = shell_round(self.window, screen(command="atem --help", output="x" * 3000, status=""),
                              full_output=True)
        pieces = []

        def provider(_endpoint, _body, on_text=None, **_options):
            on_text("Partial answer")
            return None, "HTTP 400: maximum context length exceeded"

        request.side_effect = provider
        with self.assertRaises(ModelHelpError):
            explain(self.cfg, command, automatic=False, on_text=pieces.append)
        self.assertEqual(request.call_count, 1)
        self.assertEqual(pieces, ["Partial answer"])

        hinted = shell_round(self.window, screen(command="git statsu", status=" C:1",
                                                 output="git: 'statsu' is not a git command."))
        with self.assertRaises(ModelHelpError):  # no local hint after a partial answer
            explain(self.cfg, hinted, automatic=False, on_text=pieces.append)
        self.assertIn("Showing a local hint", explain(self.cfg, hinted, automatic=True))

    @patch("kitty_tab_monitor.shell_help._post_stream")
    def test_a_passing_gateway_failure_is_retried_once(self, request):
        command = shell_round(self.window, screen(command="git statsu", status=" C:1"))
        request.side_effect = [(None, "stream error: overloaded"), ("Did you mean status?", None)]
        self.assertEqual(explain(self.cfg, command, automatic=True), "Did you mean status?")
        request.side_effect = [("", None), ("", None), ("unused", None)]
        with self.assertRaises(ModelHelpError):
            explain(self.cfg, command, automatic=False)
        self.assertEqual(request.call_count, 4)
        request.side_effect = [(None, "HTTP 401: bad key"), ("unused", None)]
        with self.assertRaises(ModelHelpError):
            explain(self.cfg, command, automatic=False)
        self.assertEqual(request.call_count, 5)

    @patch("kitty_tab_monitor.shell_help._post_stream", return_value=("Git reported an error.", None))
    def test_an_assistant_key_uses_the_assistant_endpoint_never_the_monitor_gateway(self, request):
        self.cfg.assistant_model = "assistant-model"
        command = shell_round(self.window, screen(command="git status", status=" C:1"))
        explain(self.cfg, command, automatic=False, language="Always reply in German.")
        endpoint, body = request.call_args.args
        self.assertEqual(endpoint.base_url, "https://api.openai.com/v1")
        self.assertEqual(endpoint.api_key, "synthetic")
        self.assertEqual(body["model"], "assistant-model")
        self.assertTrue(body["messages"][0]["content"].endswith("Always reply in German."))

    def test_without_an_assistant_key_nothing_is_sent(self):
        self.cfg.assistant_api_key = ""
        command = shell_round(self.window, screen(command="git status", status=" C:1"))
        with patch("kitty_tab_monitor.shell_help._post_stream") as request:
            with self.assertRaises(ModelHelpError) as raised:
                explain(self.cfg, command, automatic=False)
        request.assert_not_called()
        self.assertIn("assistant key", str(raised.exception))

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
        for command, automatic, detailed in (
            (substantial, False, True),
            (straightforward, False, False),
            (substantial, True, False),
        ):
            with self.subTest(automatic=automatic, detailed=detailed):
                self.assertEqual(len(explain(self.cfg, command, automatic)), 3000)
                prompt = request.call_args.args[1]["messages"][0]["content"]
                self.assertIn("give the corrected command or next action", prompt)
                self.assertEqual("Explain substantial output" in prompt, detailed)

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
