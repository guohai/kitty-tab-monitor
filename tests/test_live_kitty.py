"""Opt-in tests against the real kitty, tmux, Claude Code, and Codex.

Run with KTM_LIVE_KITTY_TEST=1 while kitty runs with remote control (set KTM_SOCKET when more
than one kitty socket exists). The tests open background tabs without taking focus and close
them afterwards. The agent test needs an image on the macOS clipboard: it uploads that image
and counts what each agent attaches. KTM_LIVE_AGENTS picks the agents (default: claude,codex).
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from kitty_tab_monitor.clipboard_upload import (
    REMOTE_ROOT, _default_clip2png, capture_png, input_identity,
)
from kitty_tab_monitor.earlier import tool_env
from kitty_tab_monitor.kitty_rc import KittyRC, iter_windows
from kitty_tab_monitor.lightbox import show_preview

ROOT = Path(__file__).resolve().parents[1]
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aWQAAAABJRU5ErkJggg==")
IMAGE = re.compile(r"\[Image #(\d+)\]")
# Reused so Claude Code asks to trust the folder only once.
WORKSPACE = Path.home() / ".cache/kitty-tab-monitor/live-agent"


def wait_for(check, timeout: float, interval: float = 0.2):
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(interval)


@unittest.skipUnless(os.environ.get("KTM_LIVE_KITTY_TEST"), "opt-in live kitty test")
class LiveKittyTests(unittest.TestCase):
    def setUp(self):
        self.env = tool_env()
        kitty = (os.environ.get("KTM_KITTY_BIN") or shutil.which("kitty", path=self.env["PATH"])
                 or "/Applications/kitty.app/Contents/MacOS/kitty")
        self.rc = KittyRC(socket=os.environ.get("KTM_SOCKET", ""), kitty_bin=kitty)
        self.rc.ls()

    def open_tab(self, command: list, **kwargs) -> int:
        arguments = ["launch", "--type=tab", "--keep-focus", "--tab-title=ktm live test",
                     "--title=ktm live test", f"--env=PATH={self.env['PATH']}"]
        if kwargs.get("cwd"):
            arguments.append(f"--cwd={kwargs['cwd']}")
        result = self.rc._run(arguments + ["--", *command])
        self.assertEqual(result.returncode, 0, result.stderr)
        window = int(result.stdout.decode().strip())
        # Close the whole tab: an overlay can outlive the window it covered.
        tab = next(w["tab_id"] for w in iter_windows(self.rc.ls()) if w["window_id"] == window)
        self.addCleanup(self.rc._run, ["close-tab", "--match", f"id:{tab}"])
        return window

    def tab_windows(self, window: int) -> list:
        windows = list(iter_windows(self.rc.ls()))
        tab = next(w["tab_id"] for w in windows if w["window_id"] == window)
        return [w for w in windows if w["tab_id"] == tab]

    def test_lightbox_returns_at_once_and_removes_its_copy_on_close(self):
        host = self.open_tab(["sh", "-c", "sleep 600"])
        commands = []

        def launch(window_id, command, *, title):
            commands.append(command)
            # The same kitty launch without the keyboard-focus filter, so no focus is taken.
            return self.rc._launch_overlay(f"id:{window_id}", command, title=title)

        self.rc.launch_focused_overlay = launch
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / "snapshot.png"
            image.write_bytes(PNG)
            started = time.monotonic()
            self.assertTrue(show_preview(self.rc, host, [image], [REMOTE_ROOT + "/image-live/snapshot.png"],
                                         Path(temporary)))
            self.assertLess(time.monotonic() - started, 5, "launching the lightbox waited for it to close")
        copy = Path(commands[0][-1]).parent
        self.assertTrue(copy.is_dir(), "the lightbox lost its files with the uploader's directory")
        overlay = wait_for(lambda: next((w["window_id"] for w in self.tab_windows(host)
                                         if w["window_title"] == "tab-monitor lightbox"), None), 10)
        self.assertTrue(overlay, "the lightbox overlay did not open")
        self.rc._run(["send-text", "--match", f"id:{overlay}", "q"])
        self.assertTrue(wait_for(lambda: not copy.exists(), 10), "the lightbox kept its copy after closing")

    def test_one_clipboard_image_becomes_one_attachment(self):
        clip2png = _default_clip2png()
        with tempfile.TemporaryDirectory() as temporary:
            try:
                capture_png(Path(temporary) / "probe.png", clip2png)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                self.skipTest(f"copy an image to the clipboard first ({error})")
        tmux = shutil.which("tmux", path=self.env["PATH"])
        if not tmux:
            self.skipTest("tmux is not installed")
        WORKSPACE.mkdir(mode=0o700, parents=True, exist_ok=True)
        agents = os.environ.get("KTM_LIVE_AGENTS", "claude,codex").split(",")
        for agent in filter(None, map(str.strip, agents)):
            with self.subTest(agent=agent):
                program = shutil.which(agent, path=self.env["PATH"])
                if not program:
                    self.skipTest(f"{agent} is not installed")
                self.check_single_attachment(agent, program, tmux, clip2png)

    def check_single_attachment(self, agent: str, program: str, tmux: str, clip2png: str):
        # A private tmux server, as the agent runs in tmux in daily use.
        server = f"ktm-live-{os.getpid()}-{agent}"
        window = self.open_tab([tmux, "-L", server, "new-session", "-s", "live", program], cwd=WORKSPACE)
        self.addCleanup(subprocess.run, [tmux, "-L", server, "kill-server"], capture_output=True)
        screen = self.wait_for_input(window)
        before = set(IMAGE.findall(screen))
        upload = subprocess.run(
            [sys.executable, str(ROOT / "scripts/copy_clipboard_to_agent.py"), "--window-id", str(window),
             "--socket", self.rc.socket, "--kitty-bin", self.rc.kitty, "--clip2png", clip2png],
            capture_output=True, timeout=60)
        output = (upload.stdout + upload.stderr).decode(errors="replace")
        self.assertEqual(upload.returncode, 0, output)
        report = json.loads(upload.stdout.decode().splitlines()[-1])
        for path in report.get("paths", []):
            if path.startswith(REMOTE_ROOT + "/"):
                self.addCleanup(shutil.rmtree, str(Path(path).parent), True)
        self.assertTrue(report["pasted"], output)
        time.sleep(3)  # a duplicate attachment arrives within about a second
        screen = self.rc.get_text(window)
        added = set(IMAGE.findall(screen)) - before
        self.assertEqual(len(added), 1, f"{agent} attached {sorted(added)}:\n{screen}")
        if agent == "claude":
            self.assertEqual(report.get("attached"), "clipboard", output)

    def wait_for_input(self, window: int) -> str:
        """Accept Claude Code's folder-trust prompt, then wait for a steady input line."""
        previous = None

        def ready():
            nonlocal previous
            text, cursor = self.rc.get_text_with_cursor(
                window, preserve_wrapped_lines=True, preserve_wrap_markers=True)
            if "Yes, I trust this folder" in text:
                if "❯ Yes, I trust this folder" not in text:
                    self.rc.send_key(window, "down")
                else:
                    self.rc.send_key(window, "enter")
                previous = None
                return None
            try:
                identity = input_identity(text, cursor)
            except ValueError:
                previous = None
                return None
            steady, previous = identity == previous, identity
            return text if steady else None

        text = wait_for(ready, 60, interval=1)
        self.assertTrue(text, "the agent's input line never appeared:\n" + self.rc.get_text(window))
        return text


if __name__ == "__main__":
    unittest.main()
