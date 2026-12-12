import io
import json
import os
import shlex
import signal
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kitty_tab_monitor import assistant_pane
from kitty_tab_monitor.assistant import (
    KEY_MISSING, Conversation, ReadOnlyKitty, build_messages, history_path,
    open_assistant, post_to_inbox, redact_secrets, split_interface, take_inbox,
)
from kitty_tab_monitor.assistant_pane import AssistantPane, _restore_layout
from kitty_tab_monitor.config import Config
from kitty_tab_monitor.earlier import EarlierContent, match_score, remote_host
from kitty_tab_monitor.kitty_rc import KittyRC
from kitty_tab_monitor.pane_terminal import KeyDecoder, LineEditor, WrappedWriter, layout_input

SOCKET = "unix:/tmp/kitty-test"


def shell_screen(command="git statsu", output="git: 'statsu' is not a git command.", status=" C:1"):
    return (f"# brent@truck in ~/Dev/app on git:main [7:36:11]\n\n$ {command}\n\n"
            f"{output}\n\n# brent@truck in ~/Dev/app on git:main [7:36:17]{status}\n\n$ \n")


AGENT_SCREEN = (
    "⏺ Running the test suite now.\n\n"
    "  Bash(pytest -q)\n  ⎿  12 passed\n\n"
    "────────────────────\n❯ \n────────────────────\n"
    "  ⏵⏵ auto mode on (shift+tab to cycle)\n"
)


class TemporaryStorage(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        lock = Path(self.directory.name) / "monitor-test.lock"
        for target in ("kitty_tab_monitor.assistant.monitor_lock_path",
                       "kitty_tab_monitor.shell_help.monitor_lock_path"):
            patcher = patch(target, return_value=lock)
            patcher.start()
            self.addCleanup(patcher.stop)


class KeyDecoderTests(unittest.TestCase):
    def test_kitty_protocol_keys(self):
        decoder = KeyDecoder()
        self.assertEqual(decoder.feed(b"\x1b[27u"), [("key", "escape")])
        self.assertEqual(decoder.feed(b"\x1b[13;2u"), [("key", "shift+enter")])
        self.assertEqual(decoder.feed(b"\x1b[99;5u"), [("key", "ctrl+c")])
        self.assertEqual(decoder.feed(b"\r"), [("key", "enter")])
        self.assertEqual(decoder.feed(b"\x1b[D\x1b[1;5C"), [("key", "left"), ("key", "ctrl+right")])

    def test_text_paste_and_split_sequences(self):
        decoder = KeyDecoder()
        self.assertEqual(decoder.feed("你".encode()[:2]), [])
        self.assertEqual(decoder.feed("你".encode()[2:] + b"ok"), [("text", "你ok")])
        self.assertEqual(decoder.feed(b"\x1b[200~line one\rline two"), [])
        self.assertEqual(decoder.feed(b"\x1b[201~"), [("paste", "line one\rline two")])
        self.assertEqual(decoder.feed(b"\x1b["), [])
        self.assertEqual(decoder.feed(b"A"), [("key", "up")])

    def test_lone_escape_needs_a_quiet_moment(self):
        decoder = KeyDecoder()
        self.assertEqual(decoder.feed(b"\x1b"), [])
        self.assertEqual(decoder.flush(), [("key", "escape")])


class LineEditorTests(unittest.TestCase):
    def test_enter_submits_only_text_and_escape_closes(self):
        editor = LineEditor()
        self.assertIsNone(editor.handle(("key", "enter")))
        editor.handle(("text", "why did it fail"))
        self.assertEqual(editor.handle(("key", "enter")), "submit")
        self.assertEqual(editor.submit(), "why did it fail")
        self.assertEqual(editor.handle(("key", "escape")), "close")

    def test_multiline_editing_and_history(self):
        editor = LineEditor(["first question"])
        editor.handle(("text", "line"))
        editor.handle(("key", "shift+enter"))
        editor.handle(("paste", "pasted\r\nmore"))
        self.assertEqual(editor.text, "line\npasted\nmore")
        editor.handle(("key", "ctrl+w"))
        editor.handle(("key", "backspace"))
        self.assertEqual(editor.text, "line\npasted")
        editor.clear()
        editor.handle(("key", "up"))
        self.assertEqual(editor.text, "first question")
        editor.handle(("key", "down"))
        self.assertEqual(editor.text, "")
        self.assertEqual(editor.handle(("key", "ctrl+c")), "interrupt")

    def test_layout_wraps_wide_characters_and_tracks_the_cursor(self):
        rows, row, column = layout_input("› ", "你好你好", 4, 8)
        self.assertEqual(rows, ["› 你好你", "  好"])
        self.assertEqual((row, column), (1, 4))
        rows, row, column = layout_input("› ", "abcdef", 6, 8)
        self.assertEqual(rows, ["› abcdef", "  "])
        self.assertEqual((row, column), (1, 2))
        rows, _, _ = layout_input("› ", "a\nb", 1, 20)
        self.assertEqual(rows, ["› a", "  b"])


class WrappedWriterTests(unittest.TestCase):
    def test_wraps_words_breaks_wide_text_and_strips_controls(self):
        written = []
        writer = WrappedWriter(written.append, lambda: 10)
        writer.write("alpha beta gamma\x1b]52;c;evil\x07 你好世界你好")
        writer.finish()
        text = "".join(written)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\x07", text)
        for line in text.splitlines():
            self.assertLessEqual(sum(2 if "一" <= c <= "鿿" else 1 for c in line), 10)
        self.assertTrue(text.startswith("alpha beta\ngamma"))

    def test_continuation_rows_are_indented(self):
        written = []
        writer = WrappedWriter(written.append, lambda: 12, indent=2)
        writer.write("one two three four\nfive")
        writer.finish()
        self.assertEqual("".join(written), "one two\n  three four\n  five\n")


class RedactionTests(unittest.TestCase):
    def test_masks_secrets_and_keeps_prose(self):
        text = redact_secrets(
            'export ANTHROPIC_AUTH_TOKEN="ko_1234567890abcdef1234"\n'
            "password: hunter2\n"
            "Authorization: Bearer abcdefghijklmnop123\n"
            "git clone https://user:s3cretpass@example.com/repo.git\n"
            "key sk-abcdefghijklmnop1234 and ghp_abcdefghijklmnopqrstuvwxyz12\n"
            "966.5k tokens used; tokens: 5000; auth: required\n"
        )
        for secret in ("ko_1234567890", "hunter2", "abcdefghijklmnop123", "s3cretpass",
                       "sk-abcdefghijklmnop1234", "ghp_abcdefghijklmnopqrstuvwxyz12"):
            self.assertNotIn(secret, text)
        self.assertIn("966.5k tokens used; tokens: 5000; auth: required", text)
        self.assertIn("https://user:[redacted]@example.com", text)


class ConversationStorageTests(TemporaryStorage):
    def test_history_and_inbox_round_trip_per_window(self):
        conversation = Conversation.load(history_path(SOCKET, 7))
        conversation.add("user", "question", "为什么失败了？")
        conversation.language = "German"
        conversation.save()
        loaded = Conversation.load(history_path(SOCKET, 7))
        self.assertEqual(loaded.messages[0]["content"], "为什么失败了？")
        self.assertEqual(loaded.language, "German")
        self.assertEqual(Conversation.load(history_path(SOCKET, 8)).messages, [])

        post_to_inbox(SOCKET, 7, {"type": "explain"})
        post_to_inbox(SOCKET, 7, {"type": "explanation", "answer": "x"})
        self.assertEqual([e["type"] for e in take_inbox(SOCKET, 7)], ["explain", "explanation"])
        self.assertEqual(take_inbox(SOCKET, 7), [])
        self.assertEqual(os.stat(history_path(SOCKET, 7)).st_mode & 0o077, 0)

    def test_an_inbox_written_first_still_creates_a_private_directory(self):
        post_to_inbox(SOCKET, 9, {"type": "explain"})
        storage = history_path(SOCKET, 9).parent
        self.assertEqual(os.stat(storage).st_mode & 0o077, 0)


class PromptTests(unittest.TestCase):
    def test_only_the_newest_screen_is_sent_with_trimmed_history(self):
        conversation = Conversation(Path("/unused"))
        conversation.add("user", "question", "old question " + "x" * 70_000)
        conversation.add("assistant", "answer", "old answer")
        conversation.add("user", "question", "¿qué pasó?")
        conversation.add("assistant", "answer", "respuesta")
        window = {"window_title": "codex", "cwd": "/repo", "session_type": "remote"}
        messages = build_messages(conversation, question="y ahora?", window=window,
                                  screen="token: abcdefgh12345678\nscreen text", earlier="older output")

        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("«¿qué pasó?»", messages[0]["content"])
        self.assertIn("cannot type into it", messages[0]["content"])
        self.assertNotIn("old question", json.dumps(messages))
        self.assertEqual([m["content"] for m in messages[1:3]], ["¿qué pasó?", "respuesta"])
        final = messages[-1]["content"]
        self.assertIn("older output", final)
        self.assertIn("screen text", final)
        self.assertNotIn("abcdefgh12345678", final)
        self.assertTrue(final.endswith("y ahora?"))

    def test_interface_lines_are_set_apart_from_the_content(self):
        screen = ("⏺ Deployed to station-dev; all checks passed.\n\n❯ \n"
                  "  ⏵⏵ auto mode on (shift+tab to cycle) · ↓ to manage\n"
                  "  ◯ general-purpose  Checking the release notes  2m 10s\n"
                  "  ? for shortcuts                       ⚠ 1 warning\n"
                  '[astation]<:zsh  2:codex- 3:zsh*"Brents-Working-Truck" 00:53 12-Dec-26\n')
        final = build_messages(Conversation(Path("/unused")), question="what happened?",
                               window=None, screen=screen)[-1]["content"]
        content, interface = final.split("Interface status", 1)
        self.assertIn("Deployed to station-dev", content)
        self.assertIn("Checking the release notes", content)  # a task row is content, not chrome
        for chrome in ("auto mode on", "for shortcuts", "[astation]"):
            self.assertNotIn(chrome, content)
            self.assertIn(chrome, interface)
        self.assertIn("only when the question is about it", interface)
        self.assertIn("Do not describe interface details", build_messages(
            Conversation(Path("/unused")), question="q", window=None, screen=None)[0]["content"])

    def test_the_agent_input_box_is_left_out(self):
        rule = "─" * 40
        claude = (f"⏺ Manager pairing works on both devices.\n{rule}\n"
                  f"❯ Mac says Manager added, phone says now a manager\n  and the list refreshed\n{rule}\n"
                  "  ⏵⏵ auto mode on (shift+tab to cycle)\n")
        codex = ("• Pushed the branch.\n  Worked for 1m 5s • 7:28 PM\n\n› Ask Codex to do anything\n\n"
                 "  GPT-6.2-Sol xhigh · ~/Dev/bench · load the latest code\n"
                 "  ← for agents · ? for shortcuts            ⚠ 1 warn\n")
        self.assertEqual(split_interface(claude), ("⏺ Manager pairing works on both devices.",
                                                   ["⏵⏵ auto mode on (shift+tab to cycle)"]))
        content, interface = split_interface(codex)
        self.assertEqual(content, "• Pushed the branch.\n  Worked for 1m 5s • 7:28 PM\n")
        self.assertEqual(interface[0], "GPT-6.2-Sol xhigh · ~/Dev/bench · load the latest code")
        self.assertIn("? for shortcuts", interface[1])
        for screen, typed in ((claude, "Mac says"), (codex, "Ask Codex")):
            request = build_messages(Conversation(Path("/unused")), question="what happened?",
                                     window=None, screen=screen)
            self.assertNotIn(typed, json.dumps(request, ensure_ascii=False))

    def test_menus_and_transcript_lines_stay_content(self):
        menus = ("Bash command\n  rm -rf build\nDo you want to proceed?\n❯ 1. Yes\n  2. No\n\nEsc to cancel\n",
                 "› run the tests\n\n• Ran pytest\n  └ 12 passed\n\n› 1. Yes, proceed (y)\n  2. No (esc)\n\n"
                 "  Press enter to confirm or esc to cancel\n",
                 "› run the tests\n\n• Working (3s • esc to interrupt)\n",
                 "Pick a model\n› 1. gpt-6.2-sol\n  2. gpt-6.1-sol\n")
        self.assertEqual(split_interface(menus[-1] + "  ? for shortcuts\n"),
                         (menus[-1].rstrip("\n"), ["? for shortcuts"]))
        for screen in menus:
            with self.subTest(screen=screen[:20]):
                self.assertEqual(split_interface(screen), (screen.rstrip("\n"), []))

    def test_answer_length_follows_what_matters(self):
        prompt = build_messages(Conversation(Path("/unused")), question="q", window=None, screen=None)[0]["content"]
        self.assertIn("Match the length to how much matters", prompt)
        self.assertIn("Leave out minor details until the user asks", prompt)

    def test_language_setting_and_default(self):
        conversation = Conversation(Path("/unused"))
        self.assertIn("use English", build_messages(conversation, question="q", window=None, screen=None)[0]["content"])
        conversation.language = "Japanese"
        self.assertIn("Always reply in Japanese.",
                      build_messages(conversation, question="q", window=None, screen=None)[0]["content"])


def kitty_listing(layout="fat", extra_windows=()):
    return [{"id": 1, "is_focused": True, "tabs": [{
        "id": 3, "is_active": True, "layout": layout,
        "windows": [{"id": 7, "title": "codex", "is_focused": True}, *extra_windows],
    }]}]


class OpenAssistantTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Config(assistant_api_key="synthetic")
        self.rc = Mock(spec=KittyRC)
        self.rc.socket = SOCKET
        self.rc.kitty = "/Applications/kitty.app/Contents/MacOS/kitty"
        self.rc.launch_beside.return_value = 9
        self.rc.goto_layout.return_value = True

    def test_fat_tab_switches_to_splits_and_remembers_the_layout(self):
        self.rc.ls.return_value = kitty_listing("fat")
        self.assertTrue(open_assistant(self.rc, self.cfg, 7, take_focus=False, python="python3"))
        self.rc.goto_layout.assert_called_once_with(3, "splits")
        args, options = self.rc.launch_beside.call_args
        self.assertEqual(args[0], 7)
        command = args[1]
        self.assertEqual(command[command.index("--restore-layout") + 1], "fat")
        self.assertEqual(command[command.index("--target") + 1], "7")
        self.assertEqual(options["title"], "tab-monitor assistant")
        self.assertEqual(options["user_vars"], {"ktm_assistant_target": 7})
        self.assertFalse(options["take_focus"])
        self.rc.send_text.assert_not_called()
        self.rc.send_key.assert_not_called()

    def test_existing_pane_is_reused_and_focused_only_on_request(self):
        pane = {"id": 9, "title": "tab-monitor assistant", "user_vars": {"ktm_assistant_target": "7"}}
        self.rc.ls.return_value = kitty_listing("splits", [pane])
        self.assertTrue(open_assistant(self.rc, self.cfg, 7, take_focus=False))
        self.rc.focus_window.assert_not_called()
        self.rc.focus_window.return_value = True
        self.assertTrue(open_assistant(self.rc, self.cfg, 7, take_focus=True))
        self.rc.focus_window.assert_called_once_with(9)
        self.rc.launch_beside.assert_not_called()
        self.rc.goto_layout.assert_not_called()

    def test_failed_launch_restores_the_layout(self):
        self.rc.ls.return_value = kitty_listing("fat")
        self.rc.launch_beside.return_value = None
        self.assertFalse(open_assistant(self.rc, self.cfg, 7, take_focus=True))
        self.assertEqual(self.rc.goto_layout.call_args_list[-1].args, (3, "fat"))

    def test_launch_beside_builds_a_split_next_to_the_target(self):
        rc = KittyRC(SOCKET)
        rc._run = Mock(return_value=SimpleNamespace(returncode=0, stdout=b"12\n"))
        self.assertEqual(rc.launch_beside(7, ["python3", "pane"], title="t", percent=40, take_focus=False,
                                          user_vars={"ktm_assistant_target": 7}), 12)
        args = rc._run.call_args.args[0]
        for expected in ("--type=window", "--location=vsplit", "--bias=40", "--keep-focus",
                         "--var=ktm_assistant_target=7"):
            self.assertIn(expected, args)
        self.assertEqual(args[args.index("--next-to") + 1], "id:7")
        self.assertEqual(args[args.index("--match") + 1], "window_id:7")
        self.assertEqual(args[-3:], ["--", "python3", "pane"])


class RestoreLayoutTests(unittest.TestCase):
    @patch("kitty_tab_monitor.assistant_pane.subprocess.Popen")
    def test_restores_after_close_only_when_no_other_pane_needs_the_split(self, popen):
        rc = Mock(spec=KittyRC)
        rc.password = ""
        rc._cmd.side_effect = lambda args: ["kitty", "@", *args]
        rc.ls.return_value = kitty_listing("splits")
        _restore_layout(rc, 9, 3, "fat")
        command = popen.call_args.args[0]
        self.assertEqual(command[-5:], ["@", "goto-layout", "--match", "id:3", "fat"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

        popen.reset_mock()
        other = {"id": 11, "user_vars": {"ktm_assistant_target": "5"}}
        rc.ls.return_value = kitty_listing("splits", [other])
        _restore_layout(rc, 9, 3, "fat")
        popen.assert_not_called()
        rc.ls.return_value = kitty_listing("tall")
        _restore_layout(rc, 9, 3, "fat")
        popen.assert_not_called()


class RecordingKitty:
    """A kitty socket stand-in that records every remote-control command."""

    def __init__(self, screen, scrollback=""):
        self.screen = screen
        self.scrollback = scrollback
        self.commands = []
        self.socket = SOCKET
        self.kitty = "kitty"
        self.password = ""

    def _discover_socket(self):
        return SOCKET

    def ls(self):
        self.commands.append("ls")
        return [{"id": 1, "is_focused": True, "tabs": [{"id": 3, "is_active": True, "layout": "splits",
                 "windows": [{"id": 7, "title": "work", "is_focused": True,
                              "foreground_processes": [{"pid": 2, "cmdline": ["mosh-client"]}]}]}]}]

    def get_text(self, window_id, extent="screen", wrap_markers=False):
        self.commands.append(f"get-text {extent}")
        return self.scrollback + self.screen if extent == "all" else self.screen


class AssistantPaneTests(TemporaryStorage):
    def setUp(self):
        super().setUp()
        self.cfg = Config(assistant_api_key="synthetic")
        self.out = io.StringIO()
        no_pause = patch("kitty_tab_monitor.assistant.RETRY_PAUSE_SECONDS", 0)
        no_pause.start()
        self.addCleanup(no_pause.stop)
        sync = patch.object(assistant_pane.threading, "Thread",
                            side_effect=lambda target, daemon: Mock(start=target))
        sync.start()
        self.addCleanup(sync.stop)

    def make_pane(self, screen, earlier=None):
        self.kitty = RecordingKitty(screen)
        pane = AssistantPane(self.cfg, ReadOnlyKitty(self.kitty), 7, out=self.out, earlier=earlier)
        return pane

    def finish(self, pane):
        pane.drain_events()
        self.assertIsNone(pane.busy)

    def test_shortcut_on_a_shell_streams_an_explanation_and_remembers_it(self):
        pane = self.make_pane(shell_screen())
        post_to_inbox(SOCKET, 7, {"type": "explain"})

        def model(_cfg, command, automatic, language, on_text):
            self.assertFalse(automatic)
            self.assertIn("English", language)
            on_text("Use git status.")
            return "Use git status."

        with patch.object(assistant_pane, "explain", side_effect=model) as explain:
            pane.start()
            self.finish(pane)
            pane.check_inbox()
            post_to_inbox(SOCKET, 7, {"type": "explain"})
            pane.check_inbox()
        explain.assert_called_once()
        self.assertIn("$ git statsu", self.out.getvalue())
        self.assertIn("Use git status.", self.out.getvalue())
        saved = Conversation.load(history_path(SOCKET, 7))
        self.assertEqual([m["kind"] for m in saved.messages], ["context", "answer"])
        self.assertIn("is not a git command", saved.messages[0]["content"])

    def test_shortcut_on_an_agent_reads_the_screen_and_summarizes(self):
        pane = self.make_pane(AGENT_SCREEN)
        post_to_inbox(SOCKET, 7, {"type": "explain"})
        with patch.object(assistant_pane, "ask_model", return_value=("Tests passed.", None)) as model:
            pane.start()
            self.finish(pane)
        messages = model.call_args.args[1]
        self.assertIn("12 passed", messages[-1]["content"])
        self.assertIn("Tests passed.", self.out.getvalue())
        kinds = [m["kind"] for m in Conversation.load(history_path(SOCKET, 7)).messages]
        self.assertEqual(kinds, ["request", "answer"])

    def test_automatic_explanation_arrives_once_and_follow_ups_keep_its_context(self):
        pane = self.make_pane(shell_screen())
        entry = {"type": "explanation", "identity": "abc", "answer": "Did you mean status?",
                 "context": "[Shell command in the window]\n$ git statsu\nOutput:\nnot a git command"}
        post_to_inbox(SOCKET, 7, entry)
        post_to_inbox(SOCKET, 7, entry)
        pane.start()
        self.assertEqual(self.out.getvalue().count("Did you mean status?"), 1)
        with patch.object(assistant_pane, "ask_model", return_value=("Run git status.", None)) as model:
            pane.submit("how do I fix it?")
            self.finish(pane)
        messages = model.call_args.args[1]
        self.assertIn("not a git command", messages[1]["content"])
        self.assertEqual(messages[2]["content"], "Did you mean status?")
        self.assertTrue(messages[-1]["content"].endswith("how do I fix it?"))

    def test_without_a_key_the_pane_says_how_to_set_it_and_sends_nothing(self):
        self.cfg.assistant_api_key = ""
        pane = self.make_pane(AGENT_SCREEN)
        with patch.object(assistant_pane, "ask_model") as model, \
                patch.object(assistant_pane, "explain") as explain:
            pane.start()
            pane.submit("what is happening?")
        model.assert_not_called()
        explain.assert_not_called()
        self.assertIn("KTM_ASSISTANT_API_KEY", self.out.getvalue())
        self.assertIn(KEY_MISSING.splitlines()[0], self.out.getvalue())

    def test_commands_set_language_clear_and_add_earlier_output(self):
        earlier = Mock()
        earlier.fetch.return_value = ("line 1\nline 2", "tmux on Genie")
        pane = self.make_pane(AGENT_SCREEN, earlier=earlier)
        pane.submit("/lang 中文")
        self.assertEqual(Conversation.load(history_path(SOCKET, 7)).language, "中文")
        with patch.object(assistant_pane, "ask_model", return_value=("答案", None)) as model:
            pane.submit("/more what failed earlier?")
            self.finish(pane)
        self.assertEqual(earlier.fetch.call_args.args[2], 200)
        final = model.call_args.args[1][-1]["content"]
        self.assertIn("line 1\nline 2", final)
        self.assertTrue(final.endswith("what failed earlier?"))
        self.assertIn("Always reply in 中文.", model.call_args.args[1][0]["content"])

        earlier.fetch.return_value = ("", "tmux on Genie has no earlier lines for this pane")
        pane.submit("/more")
        self.assertIn("No earlier output added", self.out.getvalue())
        pane.submit("/clear")
        self.assertEqual(Conversation.load(history_path(SOCKET, 7)).messages, [])

    def test_notes_and_questions_wrap_between_words(self):
        pane = self.make_pane(AGENT_SCREEN)
        with patch.object(pane, "_width", return_value=24):
            pane.note("Enter sends · Shift+Enter adds a line · Esc closes")
            pane.show_question("why did the deploy fail on station-dev?")
        rows = [row.replace(assistant_pane.DIM, "").replace(assistant_pane.NORMAL, "")
                   .replace(assistant_pane.BOLD, "") for row in self.out.getvalue().split("\n")]
        self.assertIn("Esc closes", "\n".join(rows))
        self.assertTrue(all(len(row) <= 24 for row in rows), rows)
        question = [row for row in rows if row.startswith("› ") or row.startswith("  ")]
        self.assertEqual(question, ["› why did the deploy", "  fail on station-dev?"])

    def test_ctrl_c_stops_an_answer_and_escape_closes(self):
        pane = self.make_pane(AGENT_SCREEN)
        release = threading.Event()

        def slow_model(_cfg, _messages, on_text):
            on_text("partial")
            return "partial answer", None

        with patch.object(assistant_pane, "ask_model", side_effect=slow_model):
            with patch.object(assistant_pane.threading, "Thread",
                              side_effect=lambda target, daemon: Mock(start=lambda: release.set())):
                pane.submit("explain")
        self.assertIsNotNone(pane.busy)
        pane.handle(("key", "ctrl+c"))
        self.assertIsNone(pane.busy)
        self.assertIn("Stopped.", self.out.getvalue())
        pane.handle(("key", "escape"))
        self.assertTrue(pane.closed)
        self.assertEqual(Conversation.load(history_path(SOCKET, 7)).messages, [])

    def test_a_passing_gateway_failure_is_retried_once_then_reported(self):
        empty_twice = [("", None), ("", None)]
        with patch("kitty_tab_monitor.assistant._post_stream", side_effect=empty_twice) as post:
            pane = self.make_pane(AGENT_SCREEN)
            pane.submit("what failed?")
            self.finish(pane)
        self.assertEqual(post.call_count, 2)
        self.assertIn("empty answer", self.out.getvalue())
        self.assertEqual(Conversation.load(history_path(SOCKET, 7)).messages, [])

        replies = iter([(None, "stream error: Our servers are currently overloaded."), ("Answer.", None)])

        def empty_then_streamed(_endpoint, _body, on_text, timeout):
            text, error = next(replies)
            if text:
                on_text(text)
            return text, error

        with patch("kitty_tab_monitor.assistant._post_stream", side_effect=empty_then_streamed) as post:
            pane.submit("what failed?")
            self.finish(pane)
        self.assertEqual(post.call_count, 2)
        kinds = [m["kind"] for m in Conversation.load(history_path(SOCKET, 7)).messages]
        self.assertEqual(kinds, ["question", "answer"])

        with patch("kitty_tab_monitor.assistant._post_stream",
                   side_effect=[(None, "HTTP 401: bad key"), ("unused", None)]) as post:
            pane.submit("what failed?")
            self.finish(pane)
        post.assert_called_once()
        self.assertIn("The assistant key was rejected. Check KTM_ASSISTANT_API_KEY", self.out.getvalue())
        self.cfg.assistant_shared = True
        with patch("kitty_tab_monitor.assistant._post_stream", return_value=(None, "HTTP 401: bad key")):
            pane.submit("what failed?")
            self.finish(pane)
        self.assertIn("The assistant key was rejected. Check KTM_API_KEY in .env.", self.out.getvalue())

    def test_text_already_shown_is_never_retried(self):
        def partial(_endpoint, _body, on_text, timeout):
            on_text("Half an answer")
            return None, "request failed: connection reset"

        with patch("kitty_tab_monitor.assistant._post_stream", side_effect=partial) as post:
            pane = self.make_pane(AGENT_SCREEN)
            pane.submit("what failed?")
            self.finish(pane)
        post.assert_called_once()
        self.assertIn("Half an answer", self.out.getvalue())
        self.assertIn("The model request failed: connection reset", self.out.getvalue())

    def test_a_whole_session_only_reads_from_kitty(self):
        pane = self.make_pane(shell_screen())
        post_to_inbox(SOCKET, 7, {"type": "explain"})
        with patch.object(assistant_pane, "explain", return_value="Explained."), \
                patch.object(assistant_pane, "ask_model", return_value=("Answer.", None)):
            pane.start()
            self.finish(pane)
            for text in ("follow up", "/lang English", "/help"):
                pane.submit(text)
                self.finish(pane)
        self.assertTrue(self.kitty.commands)
        self.assertTrue(all(c == "ls" or c.startswith("get-text") for c in self.kitty.commands),
                        self.kitty.commands)
        self.assertFalse(hasattr(pane.kitty, "send_text"))
        self.assertFalse(hasattr(pane.kitty, "send_key"))


TMUX_SCREEN_ROWS = [
    "⏺ Build finished with 2 warnings in crates/core and crates/cli",
    "  ⎿  warning: unused variable `count` in src/lib.rs:42",
    "❯ ",
    "  ⏵⏵ auto mode on (shift+tab to cycle)",
]


class ShutdownTests(TemporaryStorage):
    def test_a_hangup_during_shutdown_cannot_cut_the_save_short(self):
        def leave(*_):
            raise SystemExit(0)

        for number in (signal.SIGHUP, signal.SIGTERM, signal.SIGWINCH):
            self.addCleanup(signal.signal, number, signal.getsignal(number))
        signal.signal(signal.SIGHUP, leave)
        master, slave = os.openpty()
        self.addCleanup(os.close, slave)
        pane = AssistantPane(Config(), ReadOnlyKitty(RecordingKitty(AGENT_SCREEN)), 7, out=io.StringIO())
        pane.editor.history.append("typed before the close")
        real_save = pane.conversation.save

        def save_as_kitty_hangs_up():
            os.kill(os.getpid(), signal.SIGHUP)  # kitty's hangup lands mid-save
            real_save()

        pane.conversation.save = save_as_kitty_hangs_up
        os.close(master)  # the window closed: the next read fails
        try:
            assistant_pane.run(pane, slave)
        except OSError:
            pass
        saved = Conversation.load(history_path(SOCKET, 7))
        self.assertEqual(saved.inputs, ["typed before the close"])


class EarlierContentTests(unittest.TestCase):
    def test_remote_host_from_mosh_and_ssh(self):
        mosh = {"foreground_processes": [{"cmdline": ["/opt/mosh-client", "-# Genie |", "1.2.3.4", "60001"]}]}
        ssh = {"foreground_processes": [{"cmdline": ["ssh", "-p", "2222", "-t", "dev@build-box", "tmux", "a"]}]}
        self.assertEqual(remote_host(mosh), "Genie")
        self.assertEqual(remote_host(ssh), "dev@build-box")
        self.assertEqual(remote_host({"foreground_processes": [{"cmdline": ["zsh"]}]}), "")

    def test_match_tolerates_a_redrawn_row_but_not_a_shared_footer(self):
        live = list(TMUX_SCREEN_ROWS)
        live[0] = "⏺ Build finished with 2 warnings in crates/core and crates/cli (3s)"
        pane = "\n".join(TMUX_SCREEN_ROWS[:1] + ["  ⎿  warning: unused variable `count` in src/lib.rs:42",
                                                  "❯", "  ⏵⏵ auto mode on (shift+tab to cycle)"])
        self.assertGreaterEqual(match_score(pane, live), 0.85)
        idle = "❯\n  ⏵⏵ auto mode on (shift+tab to cycle)\n─────────────────"
        self.assertEqual(match_score(idle, live), 0.0)

    @staticmethod
    def kitty(screen):
        kitty = Mock()
        kitty.get_text.return_value = screen
        return kitty

    def tmux_run(self, listing, history="earlier line 1\nearlier line 2\n"):
        calls = []

        def run(command, **_options):
            calls.append(command)
            output = listing if "list-panes" in command[-1] else history
            return SimpleNamespace(returncode=0, stdout=output)

        return run, calls

    def test_remote_tmux_history_after_matching_the_visible_pane(self):
        screen = "\n".join(TMUX_SCREEN_ROWS) + '\n[work] 0:claude* 1:zsh-   "agent" 06:20 12-Dec-26\n'
        listing = ("\x1e%3 1 @1\n" + "\n".join(TMUX_SCREEN_ROWS) + "\n"
                   "\x1e%9 1 @4\nsomething else entirely on another session pane\nmore rows\nand more\n")
        run, calls = self.tmux_run(listing)
        window = {"window_id": 7, "foreground_processes": [{"cmdline": ["mosh-client", "-# Genie |"]}]}
        text, source = EarlierContent(self.kitty(screen), run=run).fetch(window, screen, 200)
        self.assertEqual((text, source), ("earlier line 1\nearlier line 2", "tmux on Genie"))
        for command in calls:
            self.assertEqual(command[:5], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"])
            self.assertEqual(command[5], "Genie")
            self.assertTrue(command[6].startswith("sh -c "))
            self.assertNotIn("send-keys", command[6])
        self.assertIn("capture-pane -p -J -S -200 -E -1 -t %3", calls[-1][6])

    def test_ambiguous_or_unmatched_panes_are_refused(self):
        screen = "\n".join(TMUX_SCREEN_ROWS) + '\n[work] 0:claude*   "agent" 06:20 12-Dec-26\n'
        twice = "".join(f"\x1e%{n} 1 @{n}\n" + "\n".join(TMUX_SCREEN_ROWS) + "\n" for n in (3, 4))
        for listing in (twice, "\x1e%3 1 @1\nunrelated\nrows\nhere\n"):
            run, calls = self.tmux_run(listing)
            window = {"window_id": 7, "foreground_processes": [{"cmdline": ["ssh", "Genie"]}]}
            text, source = EarlierContent(self.kitty(screen), run=run).fetch(window, screen, 200)
            self.assertEqual(text, "")
            self.assertIn("could not match", source)
            self.assertEqual(len(calls), 1)

    def test_local_tmux_is_found_with_the_minimal_path_kitty_gives_its_windows(self):
        with tempfile.TemporaryDirectory() as directory:
            screen_file = Path(directory) / "screen.txt"
            screen_file.write_text("\n".join(TMUX_SCREEN_ROWS) + "\n")
            tmux = Path(directory) / "tmux"
            tmux.write_text(
                "#!/bin/sh\n"
                'case "$1" in\n'
                "  list-panes) echo '%3 1 @1' ;;\n"
                '  capture-pane) case "$*" in *" -S "*) printf "earlier 1\\nearlier 2\\n" ;;\n'
                f'    *) cat {shlex.quote(str(screen_file))} ;; esac ;;\n'
                "esac\n")
            tmux.chmod(0o755)
            screen = "\n".join(TMUX_SCREEN_ROWS) + '\n[astation] 0:claude*   "agent" 06:20 12-Dec-26\n'
            window = {"window_id": 20, "foreground_processes": [{"cmdline": ["tmux", "new", "-s", "astation"]}]}
            with patch.dict(os.environ, {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}), \
                    patch("kitty_tab_monitor.earlier._TOOL_DIRS", (directory,)):
                text, source = EarlierContent(self.kitty(screen)).fetch(window, screen, 200)
        self.assertEqual((text, source), ("earlier 1\nearlier 2", "local tmux"))

    def test_a_tmux_status_line_cut_by_a_narrow_pane_still_reads_tmux(self):
        listing = "\x1e%3 1 @1\n" + "\n".join(TMUX_SCREEN_ROWS) + "\n"
        run, calls = self.tmux_run(listing)
        screen = "\n".join(TMUX_SCREEN_ROWS) + '\n[astation]<:zsh  2:codex- 3:zsh*"Brents-Working-Truck" 00:53 12-Dec-26\n'
        window = {"window_id": 20, "foreground_processes": [{"cmdline": ["tmux", "new", "-s", "astation"]}]}
        text, source = EarlierContent(self.kitty(screen), run=run).fetch(window, screen, 200)
        self.assertEqual((text, source), ("earlier line 1\nearlier line 2", "local tmux"))
        self.assertEqual(calls[0][:2], ["sh", "-c"])

    def test_lines_kitty_joined_after_wrapping_still_match_tmux_rows(self):
        # Narrowed by the pane, long output wraps; tmux lists physical rows, get-text joins them.
        status = '[astation]<:zsh  2:codex- 3:zsh*"Brents-Working-Truck" 00:53 12-Dec-26'
        physical = ["$ atem --version",
                    "atem 0.9.0 (build 0.9.0+1796416351.000000000-29121608) · protocol r9 ·",
                    " device-list verifier v2 (16 actions)",
                    "runtime    0.9.0 (build 0.9.0+1796416351.000000000-29121608, pid 54346",
                    ")  [same as CLI]",
                    "$ tmux rename-panel claude",
                    "unknown command: rename-panel",
                    "$"]
        joined = [physical[0], physical[1] + physical[2], physical[3] + physical[4], *physical[5:]]
        screen = "\n".join(joined + [status]) + "\n"
        wrapped = "\r\n".join([physical[0], physical[1] + "\r" + physical[2], physical[3] + "\r" + physical[4],
                                *physical[5:], status]) + "\r\n"
        kitty = Mock()
        kitty.get_text.side_effect = lambda _id, wrap_markers=False, **_: wrapped if wrap_markers else screen
        run, _calls = self.tmux_run("\x1e%3 1 @3\n" + "\n".join(physical) + "\n")
        window = {"window_id": 20, "foreground_processes": [{"cmdline": ["tmux", "new", "-s", "astation"]}]}
        text, source = EarlierContent(kitty, run=run).fetch(window, screen, 200)
        self.assertEqual(source, "local tmux")

    def test_a_missing_tmux_is_reported_as_missing(self):
        calls = []

        def run(command, **options):
            calls.append(options)
            return SimpleNamespace(returncode=127, stdout="")

        screen = "\n".join(TMUX_SCREEN_ROWS) + '\n[astation] 0:claude*   "agent" 06:20 12-Dec-26\n'
        window = {"window_id": 20, "foreground_processes": [{"cmdline": ["tmux"]}]}
        text, source = EarlierContent(self.kitty(screen), run=run).fetch(window, screen, 200)
        self.assertEqual((text, source), ("", "could not find the tmux command for local tmux"))
        self.assertIn("/opt/homebrew/bin", calls[0]["env"]["PATH"].split(os.pathsep))

    def test_kitty_scrollback_and_sessions_without_history(self):
        kitty = Mock()
        kitty.get_text.return_value = "old 1\nold 2\nscreen 1\nscreen 2\n"
        local = {"window_id": 7, "foreground_processes": [{"cmdline": ["zsh"]}]}
        self.assertEqual(EarlierContent(kitty).fetch(local, "screen 1\nscreen 2\n", 1), ("old 2", "kitty scrollback"))
        kitty.get_text.return_value = "screen 1\nscreen 2\n"
        mosh = {"window_id": 7, "foreground_processes": [{"cmdline": ["mosh-client", "-# Genie |"]}]}
        text, reason = EarlierContent(kitty).fetch(mosh, "screen 1\nscreen 2\n", 50)
        self.assertEqual(text, "")
        self.assertIn("keeps no history", reason)


class ConfigTests(unittest.TestCase):
    def assistant(self, dotenv):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text("{}")
            (Path(directory) / ".env").write_text(dotenv)
            with patch.dict(os.environ, {}, clear=True):
                cfg = Config.load(str(config))
        self.shared = cfg.assistant_shared
        return cfg.assistant_api_key, cfg.assistant_base_url, cfg.assistant_model

    def test_assistant_shares_the_monitor_endpoint_only_as_a_key_and_url_pair(self):
        monitor = "KTM_API_KEY=gateway\nKTM_BASE_URL=https://gw/v1\nKTM_MODEL=gw-model\n"
        self.assertEqual(self.assistant(monitor), ("gateway", "https://gw/v1", "gw-model"))
        self.assertTrue(self.shared)
        self.assertEqual(self.assistant(monitor + "KTM_ASSISTANT_BASE_URL=https://gw/v1/\n"),
                         ("gateway", "https://gw/v1", "gw-model"))
        self.assertEqual(self.assistant(monitor + "KTM_ASSISTANT_MODEL=big\n"),
                         ("gateway", "https://gw/v1", "big"))
        self.assertEqual(
            self.assistant(monitor + "KTM_ASSISTANT_API_KEY=k\nKTM_ASSISTANT_BASE_URL=https://alt/v1\n"
                           "KTM_ASSISTANT_MODEL=m\n"),
            ("k", "https://alt/v1", "m"))
        # Its own key goes to its own address (default OpenAI) with its own default model.
        self.assertEqual(self.assistant(monitor + "KTM_ASSISTANT_API_KEY=k\n"),
                         ("k", "https://api.openai.com/v1", "gpt-6.2-sol"))
        self.assertFalse(self.shared)
        # The monitor's key never goes to a different assistant address.
        self.assertEqual(self.assistant(monitor + "KTM_ASSISTANT_BASE_URL=https://alt/v1\n"),
                         ("", "https://alt/v1", "gpt-6.2-sol"))
        self.assertEqual(self.assistant(""), ("", "https://api.openai.com/v1", "gpt-6.2-sol"))

if __name__ == "__main__":
    unittest.main()
