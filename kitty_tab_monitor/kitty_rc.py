"""Thin wrapper over kitty's remote-control CLI (`kitty @ ...`).

Uses subprocess so it is dependency-free and works from any shell that can
reach the kitty control socket (inherit KITTY_LISTEN_ON, or pass --to).
"""
from __future__ import annotations

import glob
import json
import os
import re
import stat
import subprocess
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlparse


_REMOTE_PROGRAMS = {"autossh", "mosh", "mosh-client", "ssh"}
_ANSI_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_CURSOR_POSITION = re.compile(r"\x1b\[(\d+);(\d+)H")


def _cwd_path(value) -> str:
    """Convert kitty's cwd value (usually a file URL) into a local path."""
    if not isinstance(value, str) or not value:
        return ""
    parsed = urlparse(value)
    if parsed.scheme == "file":
        return unquote(parsed.path)
    return value


@lru_cache(maxsize=256)
def _workspace_for_cwd(value: str) -> str:
    """Use the nearest Git root as the workspace, falling back to the cwd."""
    cwd = _cwd_path(value)
    if not cwd:
        return ""
    path = Path(cwd).expanduser()
    try:
        if not path.is_dir():
            return cwd
        for candidate in (path, *path.parents):
            if (candidate / ".git").exists():
                return str(candidate)
    except OSError:
        pass
    return str(path)


def _window_cwd(window: dict) -> str:
    cwd = _cwd_path(window.get("cwd"))
    if cwd:
        return cwd
    for process in reversed(window.get("foreground_processes") or []):
        cwd = _cwd_path(process.get("cwd"))
        if cwd:
            return cwd
    return ""


def is_remote_session(window: dict) -> bool:
    if window.get("session_type") == "remote":
        return True
    for process in window.get("foreground_processes") or []:
        cmdline = process.get("cmdline") or []
        if isinstance(cmdline, str):
            cmdline = [cmdline]
        if cmdline and Path(str(cmdline[0])).name.lower().lstrip("-") in _REMOTE_PROGRAMS:
            return True
    return False


class KittyRC:
    def __init__(self, socket: str = "", kitty_bin: str = "kitty", password: str = ""):
        self.socket = socket
        self.kitty = kitty_bin
        self.password = password

    def _cmd(self, args: list[str]) -> list[str]:
        base = [self.kitty, "@"]
        if self.socket:
            base += ["--to", self.socket]
        return base + args

    def _discover_socket(self) -> str:
        """Find this user's kitty socket without falling back to terminal escapes."""
        patterns = ["/tmp/kitty-*"]
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
        if runtime_dir:
            patterns.append(str(Path(runtime_dir) / "kitty-*"))

        paths = set()
        for pattern in patterns:
            paths.update(glob.glob(pattern))

        candidates = []
        for path in sorted(paths):
            try:
                info = os.stat(path)
            except OSError:
                continue
            if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid():
                candidates.append(path)

        if not candidates:
            raise RuntimeError(
                "no kitty control socket found; set KTM_SOCKET to kitty's listen_on address"
            )
        if len(candidates) == 1:
            return "unix:" + candidates[0]

        kitty_pid = os.environ.get("KITTY_PID", "")
        expected = f"/tmp/kitty-{kitty_pid}" if kitty_pid.isdigit() else ""
        if expected in candidates:
            return "unix:" + expected

        raise RuntimeError(
            "multiple kitty control sockets found; set KTM_SOCKET to the correct listen_on address"
        )

    def _run(self, args: list[str], input_bytes: bytes | None = None, timeout: int = 8):
        if not self.socket:
            self.socket = self._discover_socket()
        env = None
        if self.password and os.environ.get("KITTY_PUBLIC_KEY"):
            # kitty reads this variable by default, keeping the secret out of argv.
            env = {**os.environ, "KITTY_RC_PASSWORD": self.password}
        return subprocess.run(
            self._cmd(args), input=input_bytes,
            capture_output=True, timeout=timeout, env=env,
        )

    def ls(self) -> list:
        r = self._run(["ls"])
        if r.returncode != 0:
            detail = r.stderr.decode(errors="replace").strip()
            if "Remote control is disabled" in detail:
                detail += "; use socket-only mode or restart kitty to obtain KITTY_PUBLIC_KEY"
            raise RuntimeError("kitty @ ls failed: " + detail)
        return json.loads(r.stdout.decode())

    def get_text(self, window_id: int, extent: str = "screen", wrap_markers: bool = False) -> str:
        """With `wrap_markers`, a bare CR marks where a long line wrapped at the window edge."""
        r = self._run(["get-text", "--match", f"id:{window_id}", "--extent", extent,
                       *(["--add-wrap-markers"] if wrap_markers else [])])
        if r.returncode != 0:
            detail = r.stderr.decode(errors="replace").strip()
            if not detail:
                detail = f"exit status {r.returncode}"
            raise RuntimeError(
                f"kitty @ get-text failed for window {window_id}: {detail}"
            )
        return r.stdout.decode(errors="replace")

    def get_text_with_cursor(
        self, window_id: int, extent: str = "screen", preserve_wrapped_lines: bool = False,
        preserve_wrap_markers: bool = False,
    ) -> tuple[str, tuple[int, int] | None]:
        arguments = [
            "get-text", "--match", f"id:{window_id}", "--extent", extent,
            "--add-cursor",
        ]
        if preserve_wrapped_lines or preserve_wrap_markers:
            arguments.append("--add-wrap-markers")
        r = self._run(arguments)
        if r.returncode != 0:
            detail = r.stderr.decode(errors="replace").strip()
            if not detail:
                detail = f"exit status {r.returncode}"
            raise RuntimeError(
                f"kitty @ get-text failed for window {window_id}: {detail}"
            )

        raw = r.stdout.decode(errors="replace")
        cursor_matches = list(_CURSOR_POSITION.finditer(raw))
        cursor = None
        if cursor_matches:
            row, column = cursor_matches[-1].groups()
            cursor = (int(row), int(column))
        text = _ANSI_CSI.sub("", raw)
        if preserve_wrapped_lines and not preserve_wrap_markers:
            # Cursor rows refer to physical screen rows, not joined soft wraps.
            text = text.replace("\r\n", "\n").replace("\r", "\n")
        return text, cursor

    def send_text(self, window_id: int, text: str) -> bool:
        # --stdin sends the exact bytes, so nothing in `text` is treated as an escape.
        r = self._run(["send-text", "--match", f"id:{window_id}", "--stdin"],
                      input_bytes=text.encode())
        return r.returncode == 0

    def paste_text(self, window_id: int, text: str) -> bool:
        """Paste literal text without submitting it or changing focus."""
        r = self._run([
            "send-text", "--match", f"id:{window_id}",
            "--bracketed-paste=auto", "--stdin",
        ], input_bytes=text.encode())
        return r.returncode == 0

    def send_key(self, window_id: int, key: str) -> bool:
        r = self._run(["send-key", "--match", f"id:{window_id}", key])
        return r.returncode == 0

    def launch_beside(
        self, window_id: int, command: list[str], *, title: str, percent: int,
        take_focus: bool, user_vars: dict | None = None,
    ) -> int | None:
        """Open a split window next to `window_id` in its own tab; return the new window id."""
        r = self._run([
            "launch", "--type=window", f"--title={title}",
            "--match", f"window_id:{window_id}", "--next-to", f"id:{window_id}",
            "--location=vsplit", f"--bias={percent}",
            *([] if take_focus else ["--keep-focus"]),
            *(f"--var={key}={value}" for key, value in (user_vars or {}).items()),
            "--", *command,
        ])
        if r.returncode != 0:
            return None
        try:
            return int(r.stdout.decode().strip())
        except ValueError:
            return None

    def goto_layout(self, tab_id: int, layout: str) -> bool:
        r = self._run(["goto-layout", "--match", f"id:{tab_id}", layout])
        return r.returncode == 0

    def focus_window(self, window_id: int) -> bool:
        r = self._run(["focus-window", "--match", f"id:{window_id}"])
        return r.returncode == 0

    def launch_focused_overlay(self, window_id: int, command: list[str], *, title: str) -> bool:
        """Open an overlay for the window currently receiving keyboard input."""
        if not any(w["window_id"] == window_id and w["has_keyboard_focus"]
                   for w in iter_windows(self.ls())):
            return False
        return self._launch_overlay(f"id:{window_id} and state:focused", command, title=title)

    def _launch_overlay(self, target: str, command: list[str], *, title: str) -> bool:
        # Never pass `--wait-for-child-to-exit`: kitty 0.48 does not answer it after the
        # child exits, which leaves the caller blocked.
        r = self._run([
            "launch", "--type=overlay", f"--title={title}",
            "--match", target.replace("id:", "window_id:", 1), "--source-window", target,
            "--", *command,
        ], timeout=8)
        return r.returncode == 0


def iter_windows(ls_data: list):
    """Flatten `kitty @ ls` output into one dict per window."""
    for osw in ls_data:
        for tab in osw.get("tabs", []):
            for w in tab.get("windows", []):
                cwd = _window_cwd(w)
                yield {
                    "os_window_id": osw.get("id"),
                    "tab_id": tab.get("id"),
                    "tab_title": tab.get("title", "") or "",
                    "tab_layout": tab.get("layout", "") or "",
                    "window_id": w.get("id"),
                    "window_title": w.get("title", "") or "",
                    "foreground_processes": w.get("foreground_processes") or [],
                    "at_prompt": w.get("at_prompt") is True,
                    "last_reported_cmdline": w.get("last_reported_cmdline") or "",
                    "last_cmd_exit_status": w.get("last_cmd_exit_status"),
                    "in_alternate_screen": w.get("in_alternate_screen") is True,
                    "user_vars": w.get("user_vars") or {},
                    "session_type": "remote" if is_remote_session(w) else "local",
                    "cwd": cwd,
                    "workspace": _workspace_for_cwd(cwd),
                    "has_keyboard_focus": bool(osw.get("is_focused") and tab.get("is_active")
                                               and w.get("is_focused")),
                }
