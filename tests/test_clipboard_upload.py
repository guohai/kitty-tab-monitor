import importlib.util
import base64
import copy
import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote
from unittest.mock import Mock, patch

from kitty_tab_monitor.clipboard_upload import (
    Destination, PartialUploadError, REMOTE_ROOT, _ssh_destination, build_parser,
    capture_png, claude_input_box, clipboard_files, input_identity, remote_upload_command,
    resolve_destination, upload_file, upload_png, upload_to_window,
)
from kitty_tab_monitor.kitty_rc import KittyRC


def remote_window(*command):
    return {"foreground_processes": [{"pid": 1200, "cmdline": list(command)}]}


class DestinationTests(unittest.TestCase):
    def test_current_mosh_labels_resolve_without_using_udp_port(self):
        for host in ("Genie", "Ezra", "Mokchy", "Volumetric"):
            with self.subTest(host=host):
                destination = resolve_destination(remote_window(
                    "/opt/homebrew/bin/mosh-client", f"-# {host} |", "192.0.2.1", "60013"))
                self.assertEqual(destination, Destination(host))

    def test_ssh_preserves_connection_options_but_not_remote_command(self):
        destination = _ssh_destination([
            "-t", "-p2222", "-i", "/tmp/test key", "-J", "jump",
            "-o", "User=test", "-L", "9000:localhost:9000", "test@host", "tmux", "attach",
        ])
        self.assertEqual(destination, Destination("test@host", (
            "-p", "2222", "-i", "/tmp/test key", "-J", "jump", "-o", "User=test")))

    def test_explicit_metadata_takes_precedence(self):
        window = remote_window("mosh-client", "-# OldHost |", "192.0.2.1", "60013")
        window["user_vars"] = {"ktm_ssh_host": "user@CorrectHost", "ktm_ssh_port": "2222"}
        self.assertEqual(resolve_destination(window), Destination("user@CorrectHost", ("-p", "2222")))

    def test_mosh_startup_distinguishes_udp_and_custom_ssh_ports(self):
        destination = resolve_destination(remote_window(
            "mosh", "--port", "60013", "--ssh=ssh -p 2222 -i /tmp/test-key", "user@Genie", "tmux", "attach"))
        self.assertEqual(destination, Destination("user@Genie", ("-p", "2222", "-i", "/tmp/test-key")))

    def test_ambiguous_or_missing_mosh_destination_requires_override(self):
        windows = [remote_window("mosh-client", "192.0.2.1", "60013"), {
            "foreground_processes": [
                {"cmdline": ["ssh", "HostA"]}, {"cmdline": ["ssh", "HostB"]},
            ]}]
        for window in windows:
            with self.subTest(window=window), self.assertRaisesRegex(ValueError, "ktm_ssh_host"):
                resolve_destination(window)

    def test_shell_metacharacters_cannot_become_destinations(self):
        for host in ("-oProxyCommand=bad", "Host;bad", "$(bad)", "Host\nother"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                resolve_destination({"user_vars": {"ktm_ssh_host": host}})


class ClipboardFilesTests(unittest.TestCase):
    @patch("kitty_tab_monitor.clipboard_upload.sys.platform", "darwin")
    @patch("kitty_tab_monitor.clipboard_upload._run")
    def test_file_urls_decode_spaces_unicode_and_multiple_files(self, run):
        paths = ["/tmp/report final.pdf", "/tmp/r\u00e9sum\u00e9.html", "/tmp/file#name.txt"]
        run.return_value = json.dumps(["file://" + quote(path) for path in paths]).encode()
        self.assertEqual(clipboard_files(), [Path(path) for path in paths])
        self.assertEqual(run.call_args.args[0][:3], ["/usr/bin/osascript", "-l", "JavaScript"])
        self.assertIn("public.file-url", run.call_args.args[0][-1])
        self.assertIn("NSFilenamesPboardType", run.call_args.args[0][-1])
        self.assertNotIn("public.utf8-plain-text", run.call_args.args[0][-1])

    @patch("kitty_tab_monitor.clipboard_upload.sys.platform", "darwin")
    @patch("kitty_tab_monitor.clipboard_upload._run")
    def test_duplicate_file_urls_are_uploaded_once(self, run):
        run.return_value = b'["file:///tmp/test.txt", "file://localhost/tmp/test.txt"]'
        self.assertEqual(clipboard_files(), [Path("/tmp/test.txt")])

    @patch("kitty_tab_monitor.clipboard_upload.sys.platform", "darwin")
    @patch("kitty_tab_monitor.clipboard_upload._run")
    def test_empty_file_clipboard_allows_image_fallback(self, run):
        run.return_value = b"[]\n"
        self.assertEqual(clipboard_files(), [])

    @patch("kitty_tab_monitor.clipboard_upload.sys.platform", "darwin")
    @patch("kitty_tab_monitor.clipboard_upload._run")
    def test_invalid_clipboard_references_fail_closed(self, run):
        outputs = [b"invalid", b"{}", b"[null]", b'["https://host/file"]',
                   b'["file://other-host/tmp/file"]', b'["file:relative.txt"]',
                   b'["file:///tmp/test?query"]']
        for output in outputs:
            with self.subTest(output=output), self.assertRaises(ValueError):
                run.return_value = output
                clipboard_files()

    @patch("kitty_tab_monitor.clipboard_upload.sys.platform", "darwin")
    @patch("kitty_tab_monitor.clipboard_upload._run",
           return_value=b'["file:///.file/id=6571367.37428757"]')
    def test_unresolved_finder_reference_requests_a_fresh_copy(self, _run):
        with self.assertRaisesRegex(ValueError, "copy it again in Finder"):
            clipboard_files()

    @patch("kitty_tab_monitor.clipboard_upload.sys.platform", "linux")
    @patch("kitty_tab_monitor.clipboard_upload._run")
    def test_other_platforms_do_not_run_macos_reader(self, run):
        self.assertEqual(clipboard_files(), [])
        run.assert_not_called()


class InputIdentityTests(unittest.TestCase):
    @staticmethod
    def multiline_screen():
        return ("agent output\n\u203a Analyze this draft\n"
                "  second draft line\n  third draft line\n\n"
                "  GPT-6.1-Sol xhigh\n  ? for shortcuts\n"
                '[agent] 0:shell- 1:codex* "agent" 12:30')

    def test_existing_text_allows_cursor_at_start_middle_or_end(self):
        text = "agent output\n\u203a Some existing text\n\n  ? for shortcuts"
        for column in (3, 8, 21):
            with self.subTest(column=column):
                input_identity(text, (2, column))

    def test_multiline_draft_allows_any_input_row(self):
        for cursor in ((2, 3), (2, 10), (3, 8), (4, 19)):
            with self.subTest(cursor=cursor):
                input_identity(self.multiline_screen(), cursor)

    def test_soft_wrapped_draft_allows_unindented_continuation(self):
        text = "agent output\n\u203a first part\rwrapped part\rfinal part\n\n  ? for shortcuts"
        for cursor in ((2, 3), (3, 1), (3, 8), (4, 11)):
            with self.subTest(cursor=cursor):
                input_identity(text, cursor)

    def test_blank_line_inside_multiline_input_is_allowed(self):
        text = "agent output\n\u203a first line\n\n  last line\n\n  ? for shortcuts"
        for cursor in ((3, 3), (4, 9)):
            with self.subTest(cursor=cursor):
                input_identity(text, cursor)

    def test_quoted_text_inside_draft_is_not_a_new_input(self):
        text = "agent output\n\u203a Review this:\n  > quoted text\n  last line\n\n  ? for shortcuts"
        first = input_identity(text, (2, 10))
        last = input_identity(text, (4, 8))
        self.assertEqual(first[0], last[0])
        self.assertNotEqual(first, last)

    def test_entire_draft_participates_in_identity(self):
        before = self.multiline_screen()
        after = before.replace("third draft line", "changed draft line")
        self.assertNotEqual(input_identity(before, (2, 8)), input_identity(after, (2, 8)))
        self.assertNotEqual(input_identity(before, (3, 8)), input_identity(before, (4, 8)))

    def test_changing_status_ui_does_not_change_input_identity(self):
        cases = (
            ("agent output\n\u203a existing draft\n  ? for shortcuts  99% context left",
             "agent output\n\u203a existing draft\n  ? for shortcuts  98% context left"),
            ("Running 1 shell command (9s \u00b7 timeout 1m)\n\u276f existing draft\nmanual mode on",
             "Running 1 shell command (10s \u00b7 timeout 1m)\n\u276f existing draft\nmanual mode on"),
            ("agent output\n\u203a existing draft\n[agent] 0:shell- 1:codex* 12:30",
             "agent output\n\u203a existing draft\n[agent] 0:shell- 1:codex* 12:31"),
            ("agent output\n\u203a existing draft\n[agent_0:shell- 1:codex* 12:30",
             "agent output\n\u203a existing draft\n[agent_0:shell- 1:codex* 12:31"),
        )
        for before, after in cases:
            with self.subTest(before=before):
                self.assertEqual(input_identity(before, (2, 8)), input_identity(after, (2, 8)))

    def test_working_timer_and_spinner_do_not_change_input_identity(self):
        changes = (
            ("\u2022 Working (9s \u2022 esc to interrupt)",
             "\u2022 Working (10s \u2022 esc to interrupt)"),
            ("\u2722 Churning\u2026 (59s \u00b7 \u2191 990 tokens \u00b7 thought for 4s)",
             "\u273b Churning\u2026 (1m 0s \u00b7 \u2191 1.1k tokens \u00b7 thought for 5s)"),
        )
        for before, after in changes:
            with self.subTest(before=before):
                draft = "\u203a existing draft"
                self.assertEqual(input_identity(f"{before}\n{draft}", (2, 8)),
                                 input_identity(f"{after}\n{draft}", (2, 8)))
                self.assertEqual(input_identity(f"{draft}\n{before}", (1, 8)),
                                 input_identity(f"{draft}\n{after}", (1, 8)))

    def test_working_timer_normalization_preserves_task_and_draft_changes(self):
        before = ("\u2722 Churning\u2026 (59s \u00b7 waiting for review)\n"
                  "\u203a Existing draft\n"
                  "  \u2022 Working (9s \u2022 esc to interrupt)")
        for old, new in (("waiting for review", "waiting for tests"),
                         ("Churning", "Planning"), ("(9s", "(10s")):
            with self.subTest(old=old):
                self.assertNotEqual(input_identity(before, (2, 8)),
                                    input_identity(before.replace(old, new), (2, 8)))

    def test_tmux_working_title_spinner_preserves_session_identity(self):
        before = ('agent output\n\u203a existing draft\n\n'
                  '  GPT-6.2-Astra xhigh \u00b7 ~/Dev/project\n'
                  '  \u2190 for agents \u00b7 ? for shortcuts\n'
                  '[work]0:shell  1:codex*  2:tests  "\u2827 Codex working | project" 11:23')
        after = before.replace("\u2827", "\u2807").replace("11:23", "11:24")
        self.assertEqual(input_identity(before, (2, 8)), input_identity(after, (2, 8)))
        for old, new in (("1:codex*  2:tests", "1:codex  2:tests*"),
                         ("project\"", "other project\""), ("[work]", "[other]")):
            with self.subTest(old=old):
                self.assertNotEqual(input_identity(before, (2, 8)),
                                    input_identity(after.replace(old, new), (2, 8)))

    def test_status_like_text_in_draft_is_not_normalized(self):
        before = "agent output\n\u203a existing draft: 99% context left\n  ? for shortcuts"
        after = before.replace("99%", "98%")
        self.assertNotEqual(input_identity(before, (2, 8)), input_identity(after, (2, 8)))

    def test_tmux_window_switch_is_not_treated_as_clock_change(self):
        for prefix in ("[agent] ", "[agent_"):
            before = "agent output\n\u203a existing draft\n" + prefix + "0:shell- 1:codex* 12:30"
            after = "agent output\n\u203a existing draft\n" + prefix + "0:shell* 1:codex- 12:31"
            with self.subTest(prefix=prefix):
                self.assertNotEqual(input_identity(before, (2, 8)), input_identity(after, (2, 8)))

    def test_footer_output_menu_and_superseded_input_are_rejected(self):
        cases = (
            (self.multiline_screen(), (6, 8)),
            (self.multiline_screen(), (7, 8)),
            (self.multiline_screen(), (8, 8)),
            ("\u203a earlier input\nAgent output", (2, 8)),
            ("\u203a earlier input\n  old output\n\u203a newer input", (2, 8)),
            ("\u276f 1. Yes\n  2. No", (2, 8)),
            ("\u276f draft\n  Password:", (2, 12)),
            ("\u276f draft\n----------------\nmanual mode on", (2, 8)),
            ("\u276f draft", (1, 1)),
        )
        for text, cursor in cases:
            with self.subTest(text=text, cursor=cursor), self.assertRaises(ValueError):
                input_identity(text, cursor)


class UploadTests(unittest.TestCase):
    def setUp(self):
        reader = patch("kitty_tab_monitor.clipboard_upload.clipboard_files", return_value=[])
        self.clipboard_files = reader.start()
        self.addCleanup(reader.stop)

    def test_remote_protocol_verifies_complete_write_and_private_permissions(self):
        # Execute the actual upload shell protocol in an isolated local directory.
        with tempfile.TemporaryDirectory() as temporary:
            root = str(Path(temporary) / "uploads")
            with patch("kitty_tab_monitor.clipboard_upload.REMOTE_ROOT", root):
                result = subprocess.run(["sh", "-c", remote_upload_command(8)],
                                        input=b"PNG test", capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            path = Path(result.stdout.decode().strip())
            self.assertEqual(path.name, "snapshot.png")
            self.assertEqual(path.read_bytes(), b"PNG test")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)

    def test_remote_protocol_does_not_publish_partial_upload(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = str(Path(temporary) / "uploads")
            with patch("kitty_tab_monitor.clipboard_upload.REMOTE_ROOT", root):
                result = subprocess.run(["sh", "-c", remote_upload_command(100)],
                                        input=b"short", capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(list(Path(root).glob("*/snapshot.png")), [])

    def test_arbitrary_files_preserve_names_contents_and_permissions(self):
        names = ["notes.txt", "report.pdf", "page.html", "archive.zip", "empty.bin",
                 "report final.pdf", "r\u00e9sum\u00e9.txt", "$(touch injected); 'quote'.txt",
                 "-leading-dash.txt", "trailing space "]
        with tempfile.TemporaryDirectory() as temporary:
            root = str(Path(temporary) / "uploads")
            for filename in names:
                payload = b"" if filename == "empty.bin" else b"\x00\xff\x01binary\r\ncontents"
                with self.subTest(filename=filename), patch("kitty_tab_monitor.clipboard_upload.REMOTE_ROOT", root):
                    result = subprocess.run(["sh", "-c", remote_upload_command(len(payload), filename, "file-")],
                                            input=payload, capture_output=True, cwd=temporary)
                self.assertEqual(result.returncode, 0, result.stderr)
                path = Path(result.stdout.decode().rstrip("\n"))
                self.assertEqual(path.name, filename)
                self.assertEqual(path.read_bytes(), payload)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                self.assertEqual(len(list(path.parent.iterdir())), 1)
            self.assertFalse((Path(temporary) / "injected").exists())

    def test_partial_generic_upload_is_not_published(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = str(Path(temporary) / "uploads")
            with patch("kitty_tab_monitor.clipboard_upload.REMOTE_ROOT", root):
                result = subprocess.run(["sh", "-c", remote_upload_command(100, "report.pdf", "file-")],
                                        input=b"short", capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(list(Path(root).glob("*/report.pdf")), [])

    def test_unsafe_filename_or_layout_is_rejected(self):
        for name in ("", ".", "..", "../escape", "name\nline", "name\rline", "name\x1bescape", "name\x00null"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                remote_upload_command(1, name, "file-")
        with self.assertRaises(ValueError):
            remote_upload_command(1, "file.txt", "../escape")

    def test_symlink_upload_root_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "uploads"
            root.symlink_to(temporary, target_is_directory=True)
            with patch("kitty_tab_monitor.clipboard_upload.REMOTE_ROOT", str(root)):
                result = subprocess.run(["sh", "-c", remote_upload_command(3)],
                                        input=b"abc", capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(list(Path(temporary).glob("*/snapshot.png")), [])

    @patch("kitty_tab_monitor.clipboard_upload._run")
    def test_ssh_uses_batch_auth_and_stdin_upload(self, run):
        run.return_value = b"login banner\n/tmp/ktm_coding_agent/image-ab1234/snapshot.png\n"
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / "snapshot.png"
            image.write_bytes(b"test")
            path = upload_png(image, Destination("Genie"))
        self.assertEqual(path, "/tmp/ktm_coding_agent/image-ab1234/snapshot.png")
        command = run.call_args.args[0]
        self.assertIn("BatchMode=yes", command)
        self.assertIn("ConnectTimeout=10", command)
        self.assertEqual(command[-2], "Genie")
        self.assertIn("stdin", run.call_args.kwargs)

    @patch("kitty_tab_monitor.clipboard_upload._run")
    def test_non_image_clipboard_is_rejected(self, run):
        with tempfile.TemporaryDirectory() as temporary:
            snapshot = Path(temporary) / "snapshot.png"
            run.side_effect = lambda *args, **kwargs: snapshot.write_text("not a PNG")
            with self.assertRaisesRegex(ValueError, "PNG"):
                capture_png(snapshot, "clip2png")
            run.assert_called_once_with(["clip2png", str(snapshot)], timeout=15)

    @patch("kitty_tab_monitor.clipboard_upload._run")
    def test_generic_ssh_upload_preserves_trailing_spaces_in_filename(self, run):
        expected = REMOTE_ROOT + "/file-test/report final "
        run.return_value = ("banner\n" + expected + "\n").encode()
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "report final "
            source.write_bytes(b"\x00\xff")
            self.assertEqual(upload_file(source, Destination("Genie")), expected)

    @patch("kitty_tab_monitor.clipboard_upload._run")
    def test_ssh_response_cannot_invent_different_filename(self, run):
        run.return_value = (REMOTE_ROOT + "/file-test/other.txt\n").encode()
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "notes.txt"
            source.write_bytes(b"text")
            with self.assertRaisesRegex(RuntimeError, "expected file path"):
                upload_file(source, Destination("Genie"))

    def test_menu_and_missing_cursor_are_not_text_inputs(self):
        for text, cursor in (("\u276f 1. Yes", (1, 3)), ("password:", (1, 10)), ("\u276f", None)):
            with self.subTest(text=text), self.assertRaises(ValueError):
                input_identity(text, cursor)

    def make_rc(self):
        rc = Mock()
        listing = [{"tabs": [{"windows": [{
            "id": 7, **remote_window("mosh-client", "-# Genie |", "192.0.2.1", "60013"),
        }]}]}]
        rc.ls.return_value = listing
        rc.get_text_with_cursor.return_value = ("agent output\n\u276f \nmanual mode on", (2, 3))
        rc.paste_text.return_value = True
        return rc

    @patch("kitty_tab_monitor.clipboard_upload.upload_png", return_value=REMOTE_ROOT + "/image-test/snapshot.png")
    @patch("kitty_tab_monitor.clipboard_upload.capture_png", side_effect=lambda output, clip: output.write_bytes(b"PNG test"))
    def test_pastes_only_path_into_original_window_without_enter(self, _capture, _upload):
        rc = self.make_rc()
        result = upload_to_window(rc, 7, "clip2png")
        self.assertTrue(result["pasted"])
        rc.paste_text.assert_called_once_with(7, REMOTE_ROOT + "/image-test/snapshot.png ")
        rc.send_key.assert_not_called()
        self.assertTrue(all(call.kwargs.get("preserve_wrapped_lines")
                            for call in rc.get_text_with_cursor.call_args_list))
        self.assertTrue(all(call.kwargs.get("preserve_wrap_markers")
                            for call in rc.get_text_with_cursor.call_args_list))

    @patch("kitty_tab_monitor.clipboard_upload.upload_png", return_value=REMOTE_ROOT + "/image-test/snapshot.png")
    @patch("kitty_tab_monitor.clipboard_upload.capture_png", side_effect=lambda output, clip: output.write_bytes(b"PNG test"))
    def test_process_bookkeeping_changes_do_not_block_paste(self, _capture, _upload):
        rc = self.make_rc()
        initial = copy.deepcopy(rc.ls.return_value)
        processes = initial[0]["tabs"][0]["windows"][0]["foreground_processes"]
        processes[0]["cwd"] = "/tmp/old-cwd"
        processes.append({"pid": 1300, "cmdline": ["helper"], "cwd": "/tmp/helper"})
        updated = copy.deepcopy(initial)
        changed = updated[0]["tabs"][0]["windows"][0]["foreground_processes"]
        changed[0]["cwd"] = "/tmp/new-cwd"
        changed.reverse()
        rc.ls.side_effect = [initial, updated]
        result = upload_to_window(rc, 7, "clip2png")
        self.assertTrue(result["pasted"], result)
        rc.paste_text.assert_called_once()
        rc.send_key.assert_not_called()

    @patch("kitty_tab_monitor.clipboard_upload.upload_png", return_value=REMOTE_ROOT + "/image-test/snapshot.png")
    @patch("kitty_tab_monitor.clipboard_upload.capture_png", side_effect=lambda output, clip: output.write_bytes(b"PNG test"))
    def test_real_connection_or_process_change_still_blocks_paste(self, _capture, _upload):
        for change in ("pid", "host", "command", "disconnected"):
            with self.subTest(change=change):
                rc = self.make_rc()
                initial = copy.deepcopy(rc.ls.return_value)
                updated = copy.deepcopy(initial)
                window = updated[0]["tabs"][0]["windows"][0]
                process = window["foreground_processes"][0]
                if change == "pid":
                    process["pid"] += 1
                elif change == "host":
                    process["cmdline"][1] = "-# OtherHost |"
                elif change == "command":
                    process["cmdline"][-1] = "60014"
                else:
                    window["foreground_processes"] = []
                rc.ls.side_effect = [initial, updated]
                result = upload_to_window(rc, 7, "clip2png")
                self.assertFalse(result["pasted"], result)
                self.assertIn("changed", result["reason"])
                self.assertIn("connection", result["reason"])
                rc.paste_text.assert_not_called()

    @patch("kitty_tab_monitor.clipboard_upload.upload_png", return_value=REMOTE_ROOT + "/image-test/snapshot.png")
    @patch("kitty_tab_monitor.clipboard_upload.capture_png", side_effect=lambda output, clip: output.write_bytes(b"PNG test"))
    def test_changing_footer_counters_do_not_block_paste(self, _capture, _upload):
        rc = self.make_rc()
        screen = "agent output\n\u203a existing draft\n  ? for shortcuts  99% context left"
        rc.get_text_with_cursor.side_effect = [
            (screen, (2, 8)), (screen.replace("99%", "98%"), (2, 8)),
        ]
        result = upload_to_window(rc, 7, "clip2png")
        self.assertTrue(result["pasted"], result)
        rc.paste_text.assert_called_once()

    @patch("kitty_tab_monitor.clipboard_upload.upload_file",
           return_value=REMOTE_ROOT + "/file-test/report.pdf")
    def test_copied_file_pastes_after_working_timer_wraps(self, upload):
        rc = self.make_rc()
        draft = "\u203a existing draft\n  second draft line\n\n  ? for shortcuts"
        before = "\u2022 Working (59s \u2022 esc to interrupt)\n" + draft
        after = "\u2022 Working (1m 0s \u2022 esc to interrup\rt)\n" + draft
        rc.get_text_with_cursor.side_effect = [(before, (3, 9)), (after, (4, 9))]
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "report.pdf"
            source.write_bytes(b"copied report")
            self.clipboard_files.return_value = [source]
            result = upload_to_window(rc, 7, "clip2png")
            self.assertTrue(result["pasted"], result)
            upload.assert_called_once()
        rc.paste_text.assert_called_once_with(7, REMOTE_ROOT + "/file-test/report.pdf ")
        rc.send_key.assert_not_called()

    @patch("kitty_tab_monitor.clipboard_upload._save_local",
           return_value=REMOTE_ROOT + "/image-test/snapshot.png")
    @patch("kitty_tab_monitor.clipboard_upload.capture_png",
           side_effect=lambda output, clip: output.write_bytes(b"PNG test"))
    def test_local_image_pastes_when_tmux_title_spinner_changes(self, _capture, save):
        rc = self.make_rc()
        rc.ls.return_value[0]["tabs"][0]["windows"][0]["foreground_processes"] = [
            {"pid": 123, "cmdline": ["tmux", "attach"], "cwd": "/tmp"}
        ]
        screen = ('agent output\n\u203a \n\n'
                  '  GPT-6.2-Astra xhigh \u00b7 ~/Dev/project\n'
                  '  \u2190 for agents \u00b7 ? for shortcuts\n'
                  '[work]0:shell  1:codex*  "\u2827 Codex working | project" 11:23')
        rc.get_text_with_cursor.side_effect = [
            (screen, (2, 3)), (screen.replace("\u2827", "\u2807"), (2, 3)),
        ]
        result = upload_to_window(rc, 7, "clip2png")
        self.assertTrue(result["pasted"], result)
        save.assert_called_once()
        rc.paste_text.assert_called_once_with(7, REMOTE_ROOT + "/image-test/snapshot.png ")
        rc.send_key.assert_not_called()

    @patch("kitty_tab_monitor.clipboard_upload.upload_png", return_value=REMOTE_ROOT + "/image-test/snapshot.png")
    @patch("kitty_tab_monitor.clipboard_upload.capture_png", side_effect=lambda output, clip: output.write_bytes(b"PNG test"))
    def test_pastes_into_existing_and_wrapped_drafts_without_enter(self, _capture, _upload):
        cases = (
            ("agent output\n\u203a Analyze this ", (2, 16)),
            (InputIdentityTests.multiline_screen(), (2, 8)),
            (InputIdentityTests.multiline_screen(), (3, 8)),
            ("agent output\n\u203a Long draft\rwrapped text\n\n  ? for shortcuts", (3, 13)),
        )
        for screen, cursor in cases:
            with self.subTest(cursor=cursor):
                rc = self.make_rc()
                rc.get_text_with_cursor.return_value = (screen, cursor)
                result = upload_to_window(rc, 7, "clip2png")
                self.assertTrue(result["pasted"], result)
                rc.paste_text.assert_called_once_with(7, REMOTE_ROOT + "/image-test/snapshot.png ")
                rc.send_text.assert_not_called()
                rc.send_key.assert_not_called()
                rc.focus_tab.assert_not_called()
                rc.focus_window.assert_not_called()

    @patch("kitty_tab_monitor.clipboard_upload.upload_png", return_value=REMOTE_ROOT + "/image-test/snapshot.png")
    @patch("kitty_tab_monitor.clipboard_upload.capture_png", side_effect=lambda output, clip: output.write_bytes(b"PNG test"))
    def test_changed_multiline_draft_or_insertion_point_skips_paste(self, _capture, _upload):
        initial = InputIdentityTests.multiline_screen()
        cases = (
            (initial.replace("third draft line", "updated draft line"), (2, 8)),
            (initial, (3, 8)),
            (initial, (2, 10)),
        )
        for screen, cursor in cases:
            with self.subTest(cursor=cursor, screen=screen):
                rc = self.make_rc()
                rc.get_text_with_cursor.side_effect = [(initial, (2, 8)), (screen, cursor)]
                result = upload_to_window(rc, 7, "clip2png")
                self.assertFalse(result["pasted"])
                self.assertIn("changed", result["reason"])
                self.assertNotIn("connection", result["reason"])
                rc.paste_text.assert_not_called()

    @patch("kitty_tab_monitor.clipboard_upload.upload_png", return_value=REMOTE_ROOT + "/image-test/snapshot.png")
    @patch("kitty_tab_monitor.clipboard_upload.capture_png", side_effect=lambda output, clip: output.write_bytes(b"PNG test"))
    def test_changed_tmux_input_retains_upload_without_pasting(self, _capture, _upload):
        rc = self.make_rc()
        rc.get_text_with_cursor.side_effect = [
            ("agent output\n\u276f \nmanual mode on", (2, 3)),
            ("other pane\n\u276f \nmanual mode on", (2, 3)),
        ]
        result = upload_to_window(rc, 7, "clip2png")
        self.assertFalse(result["pasted"])
        self.assertIn("changed", result["reason"])
        rc.paste_text.assert_not_called()

    @patch("kitty_tab_monitor.clipboard_upload.upload_png", side_effect=RuntimeError("SSH unavailable"))
    @patch("kitty_tab_monitor.clipboard_upload.capture_png", side_effect=lambda output, clip: output.write_bytes(b"PNG test"))
    def test_failed_upload_never_pastes(self, _capture, _upload):
        rc = self.make_rc()
        with self.assertRaisesRegex(RuntimeError, "SSH unavailable"):
            upload_to_window(rc, 7, "clip2png")
        rc.paste_text.assert_not_called()

    @patch("kitty_tab_monitor.clipboard_upload.upload_file")
    @patch("kitty_tab_monitor.clipboard_upload.capture_png")
    def test_finder_files_take_priority_over_image_preview(self, capture, upload):
        with tempfile.TemporaryDirectory() as temporary:
            files = [Path(temporary) / "notes.txt", Path(temporary) / "report final.pdf"]
            for file in files:
                file.write_bytes(b"arbitrary bytes")
            self.clipboard_files.return_value = files
            paths = [REMOTE_ROOT + "/file-first/notes.txt", REMOTE_ROOT + "/file-second/report final.pdf"]
            upload.side_effect = paths
            rc = self.make_rc()
            result = upload_to_window(rc, 7, "clip2png")
        self.assertEqual(result["paths"], paths)
        self.assertEqual(result["path"], paths[0])
        self.assertTrue(result["pasted"])
        self.assertEqual([call.args[0] for call in upload.call_args_list], files)
        rc.paste_text.assert_called_once_with(7, " ".join(shlex.quote(path) for path in paths) + " ")
        rc.send_key.assert_not_called()
        capture.assert_not_called()

    @patch("kitty_tab_monitor.clipboard_upload.upload_file", return_value=REMOTE_ROOT + "/file-test/page.html")
    @patch("kitty_tab_monitor.clipboard_upload.capture_png")
    def test_explicit_file_bypasses_clipboard_and_png_validation(self, capture, upload):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "page.html"
            source.write_text("<html>test</html>")
            result = upload_to_window(self.make_rc(), 7, "clip2png", source, paste=False)
        self.assertFalse(result["pasted"])
        self.assertEqual(result["paths"], [REMOTE_ROOT + "/file-test/page.html"])
        self.clipboard_files.assert_not_called()
        capture.assert_not_called()

    @patch("kitty_tab_monitor.clipboard_upload.upload_file")
    @patch("kitty_tab_monitor.clipboard_upload.capture_png")
    def test_missing_file_or_folder_never_falls_back_to_preview(self, capture, upload):
        with tempfile.TemporaryDirectory() as temporary:
            for file in (Path(temporary), Path(temporary) / "missing.txt"):
                self.clipboard_files.return_value = [file]
                rc = self.make_rc()
                with self.subTest(file=file), self.assertRaises((ValueError, OSError)):
                    upload_to_window(rc, 7, "clip2png")
                rc.paste_text.assert_not_called()
        capture.assert_not_called()
        upload.assert_not_called()

    @patch("kitty_tab_monitor.clipboard_upload.upload_file")
    def test_partial_multi_file_failure_reports_paths_without_pasting(self, upload):
        path = REMOTE_ROOT + "/file-test/first.txt"
        upload.side_effect = [path, RuntimeError("SSH unavailable")]
        with tempfile.TemporaryDirectory() as temporary:
            files = [Path(temporary) / "first.txt", Path(temporary) / "second.txt"]
            for file in files:
                file.write_text("test")
            rc = self.make_rc()
            with self.assertRaises(PartialUploadError) as caught:
                upload_to_window(rc, 7, "clip2png", files)
        self.assertEqual(caught.exception.paths, [path])
        rc.paste_text.assert_not_called()

    def test_local_generic_file_keeps_name_bytes_and_private_permissions(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "report final.pdf"
            payload = b"\x00\xffbinary contents"
            source.write_bytes(payload)
            rc = self.make_rc()
            rc.ls.return_value = [{"tabs": [{"windows": [{"id": 7}]}]}]
            with patch("kitty_tab_monitor.clipboard_upload.REMOTE_ROOT", str(Path(temporary) / "uploads")):
                result = upload_to_window(rc, 7, "clip2png", source)
            uploaded = Path(result["path"])
            self.assertEqual(uploaded.name, source.name)
            self.assertEqual(uploaded.read_bytes(), payload)
            self.assertEqual(uploaded.stat().st_mode & 0o777, 0o600)
            self.assertEqual(uploaded.parent.stat().st_mode & 0o777, 0o700)
            rc.paste_text.assert_called_once_with(7, shlex.quote(str(uploaded)) + " ")
            self.assertEqual(source.read_bytes(), payload)

    def test_cli_accepts_multiple_files_of_any_type(self):
        args = build_parser().parse_args(["--file", "/tmp/report.pdf", "--file", "/tmp/page.html"])
        self.assertEqual(args.file, [Path("/tmp/report.pdf"), Path("/tmp/page.html")])

    @patch("kitty_tab_monitor.clipboard_upload.show_preview")
    def test_preview_shows_one_batch_after_a_successful_paste(self, preview):
        rc = self.make_rc()
        with tempfile.TemporaryDirectory() as folder:
            sources = [Path(folder) / name for name in ("first.png", "notes.txt", "last.jpg")]
            for source in sources:
                source.write_bytes(b"fixture")
            paths = [REMOTE_ROOT + "/file-fixture/" + source.name for source in sources]
            with patch("kitty_tab_monitor.clipboard_upload.upload_file", side_effect=paths):
                def check_preview(_rc, _wid, files, destinations, temporary):
                    self.assertTrue(Path(temporary).is_dir())
                    rc.paste_text.assert_called_once_with(7, " ".join(paths) + " ")
                    self.assertEqual(files, sources)
                    self.assertEqual(destinations, paths)
                    return True

                preview.side_effect = check_preview
                result = upload_to_window(rc, 7, "clip2png", sources, preview=True)
        self.assertTrue(result["previewed"])
        preview.assert_called_once()
        rc.send_key.assert_not_called()

    @patch("kitty_tab_monitor.clipboard_upload.show_preview")
    @patch("kitty_tab_monitor.clipboard_upload.upload_png", return_value=REMOTE_ROOT + "/image-fixture/snapshot.png")
    @patch("kitty_tab_monitor.clipboard_upload.capture_png", side_effect=lambda output, clip: output.write_bytes(b"PNG test"))
    def test_snapshot_remains_available_and_preview_failure_preserves_paste(self, _capture, _upload, preview):
        rc = self.make_rc()

        def check_preview(_rc, _wid, files, destinations, temporary):
            self.assertEqual(files, [temporary / "snapshot.png"])
            self.assertEqual(files[0].read_bytes(), b"PNG test")
            self.assertEqual(destinations, [REMOTE_ROOT + "/image-fixture/snapshot.png"])
            raise RuntimeError("overlay unavailable")

        preview.side_effect = check_preview
        result = upload_to_window(rc, 7, "clip2png", preview=True)
        self.assertTrue(result["pasted"])
        self.assertFalse(result["previewed"])
        preview.assert_called_once()
        files = preview.call_args.args[2]
        self.assertEqual([file.name for file in files], ["snapshot.png"])
        self.assertFalse(files[0].exists())

    @patch("kitty_tab_monitor.clipboard_upload.show_preview")
    @patch("kitty_tab_monitor.clipboard_upload.upload_png", return_value=REMOTE_ROOT + "/image-fixture/snapshot.png")
    @patch("kitty_tab_monitor.clipboard_upload.capture_png", side_effect=lambda output, clip: output.write_bytes(b"PNG test"))
    def test_preview_skips_rejected_pastes_and_upload_only(self, _capture, _upload, preview):
        rc = self.make_rc()
        rc.paste_text.return_value = False
        self.assertFalse(upload_to_window(rc, 7, "clip2png", preview=True)["pasted"])
        upload_to_window(rc, 7, "clip2png", paste=False, preview=True)
        preview.assert_not_called()

    def claude_rc(self, attaches=True, prompt="\u276f"):
        rule = "\u2500" * 40
        before = f"  [Image #2] earlier screenshot\n{rule}\n{prompt} \n{rule}\n  \u23f5\u23f5 auto mode on"
        after = before.replace(f"{prompt} \n", f"{prompt} [Image #3] \n")
        rc = Mock()
        rc.ls.return_value = [{"tabs": [{"windows": [{"id": 7}]}]}]
        rc.send_key.return_value = True
        rc.paste_text.return_value = True
        rc.get_text_with_cursor.side_effect = lambda *_args, **_kwargs: (
            after if attaches and rc.send_key.called else before, (3, 3))
        return rc

    @patch("kitty_tab_monitor.clipboard_upload.capture_png", side_effect=lambda output, clip: output.write_bytes(b"PNG test"))
    def test_local_claude_attaches_the_clipboard_image_once(self, _capture):
        # Claude Code also attaches the clipboard image on any paste, so a pasted path doubles it.
        rc = self.claude_rc()
        with tempfile.TemporaryDirectory() as temporary, \
                patch("kitty_tab_monitor.clipboard_upload.REMOTE_ROOT", temporary):
            result = upload_to_window(rc, 7, "clip2png")
            self.assertEqual(Path(result["path"]).read_bytes(), b"PNG test")
        rc.send_key.assert_called_once_with(7, "ctrl+v")
        rc.paste_text.assert_not_called()
        self.assertTrue(result["pasted"])
        self.assertEqual(result["attached"], "clipboard")

    @patch("kitty_tab_monitor.clipboard_upload._ATTACH_POLL_SECONDS", 0.01)
    @patch("kitty_tab_monitor.clipboard_upload._ATTACH_SECONDS", 0.05)
    @patch("kitty_tab_monitor.clipboard_upload.capture_png", side_effect=lambda output, clip: output.write_bytes(b"PNG test"))
    def test_local_claude_falls_back_to_the_path_when_no_image_appears(self, _capture):
        rc = self.claude_rc(attaches=False)
        with tempfile.TemporaryDirectory() as temporary, \
                patch("kitty_tab_monitor.clipboard_upload.REMOTE_ROOT", temporary):
            result = upload_to_window(rc, 7, "clip2png")
        rc.send_key.assert_called_once_with(7, "ctrl+v")
        rc.paste_text.assert_called_once_with(7, shlex.quote(result["path"]) + " ")
        self.assertTrue(result["pasted"])
        self.assertNotIn("attached", result)

    @patch("kitty_tab_monitor.clipboard_upload.upload_png", return_value=REMOTE_ROOT + "/image-test/snapshot.png")
    @patch("kitty_tab_monitor.clipboard_upload.capture_png", side_effect=lambda output, clip: output.write_bytes(b"PNG test"))
    def test_codex_remote_agents_and_copied_files_keep_pasting_paths(self, _capture, _upload):
        remote = self.claude_rc()
        remote.ls.return_value = self.make_rc().ls.return_value
        with tempfile.TemporaryDirectory() as temporary, \
                patch("kitty_tab_monitor.clipboard_upload.REMOTE_ROOT", temporary):
            source = Path(temporary) / "notes.txt"
            source.write_text("notes")
            cases = (("local Codex", self.claude_rc(prompt="\u203a"), None),
                     ("remote Claude", remote, None),
                     ("copied file", self.claude_rc(), source))
            for name, rc, file in cases:
                with self.subTest(name):
                    self.assertTrue(upload_to_window(rc, 7, "clip2png", file)["pasted"])
                    rc.send_key.assert_not_called()
                    rc.paste_text.assert_called_once()

    def test_claude_input_box_is_the_ruled_prompt_holding_the_cursor(self):
        rule = "\u2500" * 40
        box = f"output\n{rule}\n\u276f first line\n  second line\n{rule}\n  ? for shortcuts"
        self.assertTrue(claude_input_box(box, (3, 5)))
        self.assertTrue(claude_input_box(box, (4, 5)))
        self.assertFalse(claude_input_box(box, (1, 1)))
        self.assertFalse(claude_input_box(box.replace("\u276f", "\u203a"), (3, 5)))
        self.assertFalse(claude_input_box(f"{rule}\n\u276f 1. Yes\n  2. No\n{rule}", (2, 3)))
        self.assertFalse(claude_input_box("output\n\u276f draft\n  ? for shortcuts", (2, 3)))

    @patch("kitty_tab_monitor.kitty_rc.subprocess.run")
    def test_paste_transport_uses_bracketed_literal_stdin(self, run):
        run.return_value = SimpleNamespace(returncode=0)
        KittyRC(socket="unix:/tmp/kitty-test").paste_text(7, "/tmp/snapshot.png ")
        self.assertIn("--bracketed-paste=auto", run.call_args.args[0])
        self.assertIn("id:7", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["input"], b"/tmp/snapshot.png ")


class InstallerTests(unittest.TestCase):
    def test_install_is_idempotent_and_preserves_other_settings(self):
        path = Path(__file__).resolve().parents[1] / "scripts/install_clipboard_shortcut.py"
        spec = importlib.util.spec_from_file_location("clipboard_installer", str(path))
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        original = "font_size 14\nmap cmd+t new_tab\n"
        block = installer.configuration_block(Path("/tmp/repo space"), "ctrl+alt+cmd+v",
                                              "/usr/bin/python3", "/path/kitty", "/path/clip2png")
        updated = installer.update_configuration(original, block)
        self.assertIn(original, updated)
        self.assertEqual(updated, installer.update_configuration(updated, block))

    def test_native_kitten_works_without_file_global(self):
        path = Path(__file__).resolve().parents[1] / "kittens/copy_clipboard_to_agent.py"
        namespace = {"__name__": "test_kitten"}
        handler_module = SimpleNamespace(result_handler=lambda **kwargs: lambda function: function)
        with patch.dict(sys.modules, {"kittens.tui.handler": handler_module}):
            exec(compile(path.read_text(), str(path), "exec"), namespace)
        boss = Mock()
        boss.window_id_map = {7: object()}
        namespace["handle_result"]([str(path), "/usr/bin/python3"], None, 7, boss)
        command = boss.call_remote_control.call_args.args[1]
        self.assertIn("--type=background", command)
        self.assertIn("--preview", command)
        self.assertIn("--source-window=id:7", command)
        self.assertIn(str(path.parents[1] / "scripts/copy_clipboard_to_agent.py"), command)


class MonitorCompatibilityTests(unittest.TestCase):
    @patch("kitty_tab_monitor.monitor.decide")
    def test_monitor_does_not_submit_a_pasted_snapshot_path(self, decide):
        from kitty_tab_monitor.config import Config
        from kitty_tab_monitor.monitor import Monitor
        monitor = Monitor(Config(stable_polls=2), lambda message: None)
        monitor.awake = Mock()
        monitor.rc = Mock()
        monitor.rc.ls.return_value = [{"tabs": [{"windows": [{"id": 7}]}]}]
        inputs = [REMOTE_ROOT + "/image-test/snapshot.png ",
                  shlex.quote(REMOTE_ROOT + "/file-test/report final.pdf") + " ",
                  REMOTE_ROOT + "/file-first/notes.txt " + shlex.quote(REMOTE_ROOT + "/file-second/report final.pdf") + " "]
        for text in inputs:
            screen = "Good?\n\u273b Worked for 5s - done\n\u276f " + text + "\nmanual mode on"
            monitor.rc.get_text.return_value = screen
            monitor.rc.get_text_with_cursor.return_value = (screen, (3, len(text) + 3))
            monitor.tick()
            monitor.tick()
        decide.assert_not_called()
        monitor.rc.send_text.assert_not_called()
        monitor.rc.send_key.assert_not_called()


@unittest.skipUnless(sys.platform == "darwin" and os.environ.get("KTM_CLIPBOARD_MACOS_TEST"),
                     "opt-in native macOS clipboard test")
class NativeClipboardTests(unittest.TestCase):
    def test_native_regular_files_upload_without_touching_system_clipboard(self):
        from kitty_tab_monitor.clipboard_upload import _CLIPBOARD_FILES_SCRIPT, _run
        board_name = "org.kitty-tab-monitor.test." + uuid.uuid4().hex
        script = _CLIPBOARD_FILES_SCRIPT.replace(
            "$.NSPasteboard.generalPasteboard",
            "$.NSPasteboard.pasteboardWithName(" + json.dumps(board_name) + ")")
        with tempfile.TemporaryDirectory() as temporary:
            files = [Path(temporary) / name for name in ("r\u00e9sum\u00e9 final.pdf", "notes.txt", "data")]
            payloads = [b"%PDF-1.4\nsynthetic fixture\n", b"notes\n", b"\x00\xff"]
            for file, payload in zip(files, payloads):
                file.write_bytes(payload)
            setup = """
ObjC.import('AppKit');
ObjC.import('Foundation');
function run(argv) {
    var board = $.NSPasteboard.pasteboardWithName(argv[0]);
    board.clearContents;
    var objects = $.NSMutableArray.alloc.init;
    for (var i = 2; i < argv.length; i++) {
        var url = $.NSURL.fileURLWithPath(argv[i]);
        if (argv[1] === 'reference') {
            var item = $.NSPasteboardItem.alloc.init;
            var reference = i === 2 ? url.fileReferenceURL : url;
            var value = reference.absoluteString;
            if (i === 2 && ObjC.unwrap(value).indexOf('/.file/id=') < 0) {
                throw new Error('fixture did not produce a file-ID URL');
            }
            if (!item.setStringForType(value, 'public.file-url')) {
                throw new Error('could not write file URL to item');
            }
            objects.addObject(item);
        } else {
            objects.addObject(argv[1] === 'modern' ? url : $(argv[i]));
        }
    }
    if (argv[1] !== 'legacy') {
        if (!board.writeObjects(objects)) throw new Error('could not write file URLs');
    } else {
        board.declareTypesOwner($.NSArray.arrayWithObject('NSFilenamesPboardType'), null);
        if (!board.setPropertyListForType(objects, 'NSFilenamesPboardType')) {
            throw new Error('could not write legacy files');
        }
    }
    return 'ok';
}
"""
            try:
                cases = [("modern", files), ("reference", files[:1]),
                         ("reference", files), ("legacy", files)]
                for mode, selected in cases:
                    with self.subTest(mode=mode, count=len(selected)):
                        _run(["/usr/bin/osascript", "-l", "JavaScript", "-e", setup,
                              board_name, mode, *[str(file) for file in selected]], timeout=15)
                        rc = Mock()
                        rc.ls.return_value = [{"tabs": [{"windows": [{"id": 7}]}]}]
                        rc.get_text_with_cursor.return_value = ("\u276f ", (1, 3))
                        rc.paste_text.return_value = True
                        with patch("kitty_tab_monitor.clipboard_upload._CLIPBOARD_FILES_SCRIPT", script), \
                             patch("kitty_tab_monitor.clipboard_upload.REMOTE_ROOT", str(Path(temporary) / "uploads")), \
                             patch("kitty_tab_monitor.clipboard_upload.capture_png") as capture:
                            copied = clipboard_files()
                            result = upload_to_window(rc, 7, "clip2png", preview=True)
                        capture.assert_not_called()
                        self.assertEqual(len(copied), len(selected))
                        # macOS file URLs can use decomposed Unicode filenames.
                        self.assertTrue(all(a.samefile(b) for a, b in zip(copied, selected)))
                        uploaded = [Path(path) for path in result["paths"]]
                        self.assertEqual([path.name for path in uploaded], [path.name for path in copied])
                        self.assertEqual([path.read_bytes() for path in uploaded], payloads[:len(selected)])
                        self.assertTrue(result["pasted"])
                        self.assertTrue(result["previewed"])
                        rc.launch_focused_overlay.assert_called_once()
            finally:
                _run(["/usr/bin/osascript", "-l", "JavaScript", "-e",
                      "ObjC.import('AppKit'); function run(argv) { "
                      "$.NSPasteboard.pasteboardWithName(argv[0]).releaseGlobally; }", board_name], timeout=15)


@unittest.skipUnless(os.environ.get("KTM_CLIPBOARD_LIVE_TEST"), "opt-in live SSH test")
class LiveUploadTests(unittest.TestCase):
    def test_native_kitten_launches_background_uploader(self):
        from kitty_tab_monitor.clipboard_upload import find_window
        rc = KittyRC()
        window_id = int(os.environ.get("KTM_CLIPBOARD_TEST_WINDOWS", "2,5").split(",")[0])
        log = Path.home() / ".local/share/kitty-tab-monitor/clipboard-upload.log"
        position = log.stat().st_size if log.exists() else 0
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "snapshot.png"
            source.write_bytes(base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aWQAAAABJRU5ErkJggg=="))
            root = Path(__file__).resolve().parents[1]
            response = rc._run([
                "kitten", "--match", f"id:{window_id}",
                str(root / "kittens/copy_clipboard_to_agent.py"),
                os.path.realpath(os.sys.executable), "--kitty-bin", rc.kitty,
                "--file", str(source), "--no-paste",
            ])
            self.assertEqual(response.returncode, 0, response.stderr)
            deadline = time.monotonic() + 75
            result = None
            while time.monotonic() < deadline:
                if log.exists():
                    with log.open() as stream:
                        stream.seek(position)
                        lines = stream.read().splitlines()
                    if lines:
                        result = json.loads(lines[-1].split(" ", 1)[1])
                        break
                time.sleep(0.2)
            self.assertIsNotNone(result, "native kitten did not complete its background upload")
            self.assertNotIn("error", result)
            self.assertFalse(result["pasted"])
            self.assertEqual(result["host"], resolve_destination(find_window(rc, window_id)).host)
            print("Verified native kitty background launch: " + result["path"], flush=True)

    def test_upload_generated_png_and_verify_remote_bytes(self):
        from kitty_tab_monitor.clipboard_upload import _run, find_window
        payload = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aWQAAAABJRU5ErkJggg==")
        rc = KittyRC()
        windows = [int(value) for value in os.environ.get("KTM_CLIPBOARD_TEST_WINDOWS", "2,5").split(",")]
        for window_id in windows:
            with self.subTest(window_id=window_id), tempfile.TemporaryDirectory() as temporary:
                source = Path(temporary) / "snapshot.png"
                source.write_bytes(payload)
                result = upload_to_window(rc, window_id, "unused", source, paste=False)
                destination = resolve_destination(find_window(rc, window_id))
                digest = _run(["ssh", "-T", *destination.options, "-o", "BatchMode=yes",
                               "-o", "ConnectTimeout=10", "--", destination.host,
                               "sha256sum " + result["path"]], timeout=20).decode().splitlines()[-1].split()[0]
                self.assertEqual(digest, hashlib.sha256(payload).hexdigest())
                self.assertFalse(result["pasted"])
                print("Verified upload to " + result["host"] + ": " + result["path"], flush=True)

    def test_upload_arbitrary_files_and_verify_remote_bytes(self):
        from kitty_tab_monitor.clipboard_upload import _run, find_window
        fixtures = [
            ("notes.txt", b"Synthetic text upload\n"),
            ("report final.pdf", b"%PDF-1.4\nsynthetic transfer fixture\n"),
            ("page.html", b"<html><body>Upload test</body></html>"),
            ("r\u00e9sum\u00e9.bin", b"\x00\xff\x01binary\r\n"),
            ("empty.dat", b""),
        ]
        rc = KittyRC()
        windows = [int(value) for value in os.environ.get("KTM_CLIPBOARD_TEST_WINDOWS", "2,5").split(",")]
        with tempfile.TemporaryDirectory() as temporary:
            files = []
            for filename, payload in fixtures:
                source = Path(temporary) / filename
                source.write_bytes(payload)
                files.append(source)
            for window_id in windows:
                with self.subTest(window_id=window_id):
                    result = upload_to_window(rc, window_id, "unused", files, paste=False)
                    destination = resolve_destination(find_window(rc, window_id))
                    self.assertFalse(result["pasted"])
                    self.assertEqual(len(result["paths"]), len(fixtures))
                    for path, (filename, payload) in zip(result["paths"], fixtures):
                        self.assertEqual(Path(path).name, filename)
                        output = _run(["ssh", "-T", *destination.options, "-o", "BatchMode=yes",
                                       "-o", "ConnectTimeout=10", "--", destination.host,
                                       "sha256sum -- " + shlex.quote(path)], timeout=20)
                        digest = output.decode().splitlines()[-1].split()[0]
                        self.assertEqual(digest, hashlib.sha256(payload).hexdigest())
                    print("Verified five generic-file uploads to " + result["host"], flush=True)


if __name__ == "__main__":
    unittest.main()
