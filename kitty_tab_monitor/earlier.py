"""Earlier terminal content for the assistant's /more command. Every source is read-only."""
from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import PurePath

from .detector import _TMUX_STATUS_LINE

_SSH_VALUE_OPTIONS = set("BbcDEeFIiJLlmOoPpQRSWw")
_MOSH_VALUE_OPTIONS = {"-p", "--port"}
_PANE_ID = re.compile(r"%\d+")
_RECORD = "\x1e"
_TIMEOUT = 12
_MIN_MATCH_CHARACTERS = 40
_MATCH_THRESHOLD = 0.85
# kitty started from the Dock or Finder gives its windows a PATH without these directories.
_TOOL_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin", "/home/linuxbrew/.linuxbrew/bin",
              "/run/current-system/sw/bin", "/nix/var/nix/profiles/default/bin", "~/.nix-profile/bin")
# A missing tmux would otherwise look like an empty listing, since a pipeline exits with its last command.
_REQUIRE_TMUX = "command -v tmux >/dev/null 2>&1 || exit 127; "
_NOT_FOUND = 127
# Panes of the active window in every attached session: what some client is showing.
_LIST_VISIBLE_PANES = (
    "tmux list-panes -a -F '#{pane_id} #{pane_active} #{window_id}' "
    "-f '#{&&:#{session_attached},#{window_active}}' | "
    "while read -r p a w; do printf '\\036%s %s %s\\n' \"$p\" \"$a\" \"$w\"; "
    "tmux capture-pane -p -t \"$p\"; done"
)


def remote_host(window: dict) -> str:
    """Return the host a mosh or ssh client in this window connects to, if any."""
    for process in window.get("foreground_processes") or ():
        args = process.get("cmdline") or []
        if isinstance(args, str):
            args = args.split()
        if not args:
            continue
        program = PurePath(str(args[0])).name.lower()
        if program == "mosh-client":
            # mosh-client keeps the user's original `mosh ...` arguments in its -# argument.
            original = next((arg[2:] for arg in args if str(arg).startswith("-#")), "")
            return _first_operand(original.split("|", 1)[0], _MOSH_VALUE_OPTIONS, set())
        if program in ("ssh", "autossh", "mosh"):
            return _first_operand(" ".join(map(shlex.quote, args[1:])), set(), _SSH_VALUE_OPTIONS)
    return ""


def _first_operand(command: str, long_values: set, short_values: set) -> str:
    try:
        words = shlex.split(command)
    except ValueError:
        return ""
    skip = False
    for word in words:
        if skip:
            skip = False
        elif word == "--":
            return ""
        elif word.startswith("--"):
            skip = word in long_values
        elif word.startswith("-") and len(word) > 1:
            skip = word in long_values or (len(word) == 2 and word[1] in short_values)
        else:
            return word if re.fullmatch(r"[\w.@:-]+", word) else ""
    return ""


def tool_env(environ=None) -> dict:
    """The environment with common tool directories appended to PATH."""
    environ = os.environ if environ is None else environ
    path = [part for part in environ.get("PATH", "").split(os.pathsep) if part]
    path += [d for d in map(os.path.expanduser, _TOOL_DIRS) if d not in path]
    return {**environ, "PATH": os.pathsep.join(path)}


def _runs_local_tmux(window: dict) -> bool:
    for process in window.get("foreground_processes") or ():
        args = process.get("cmdline") or []
        if isinstance(args, str):
            args = args.split()
        if args and PurePath(str(args[0])).name.lower() == "tmux":
            return True
    return False


def _rows(text: str) -> list:
    rows = [row.rstrip() for row in text.rstrip("\n").split("\n")]
    while rows and not rows[-1]:
        rows.pop()
    return rows


def match_score(pane: str, screen_rows: list) -> float:
    """Share of the pane's visible characters found row by row in kitty's rows.

    Weighting by characters keeps short shared rows (an agent footer) from matching an
    idle pane, and a live agent may redraw a status row between the two reads.
    """
    rows = _rows(pane)
    total = sum(len(row.strip()) for row in rows)
    if total < _MIN_MATCH_CHARACTERS or len(rows) > len(screen_rows):
        return 0.0
    best = 0
    for offset in range(len(screen_rows) - len(rows) + 1):
        best = max(best, sum(len(row.strip()) for index, row in enumerate(rows)
                             if row.strip() and row.strip() in screen_rows[offset + index]))
    return best / total


class EarlierContent:
    def __init__(self, kitty, run=subprocess.run):
        self.kitty = kitty
        self.run = run

    def fetch(self, window: dict, screen: str, lines: int) -> tuple:
        """Return (earlier_text, source) or ("", reason it is unavailable)."""
        screen_rows = _rows(screen)
        if screen_rows and _TMUX_STATUS_LINE.match(screen_rows[-1].lstrip()):
            return self._tmux(window, screen_rows[:-1], lines)
        try:
            everything = _rows(self.kitty.get_text(window["window_id"], extent="all"))
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            return "", "kitty did not return this window's scrollback"
        earlier = everything[:max(0, len(everything) - len(screen_rows))]
        if not earlier:
            if remote_host(window):
                return "", "this remote session keeps no history that kitty or tmux can reach"
            return "", "there is no earlier output in kitty's scrollback"
        return "\n".join(earlier[-lines:]), "kitty scrollback"

    def _physical_rows(self, window: dict, screen_rows: list) -> list:
        """kitty's rows as drawn: tmux lists physical rows, but get-text joins wrapped lines."""
        try:
            text = self.kitty.get_text(window["window_id"], wrap_markers=True)
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            return screen_rows
        rows = _rows(text.replace("\r\n", "\n").replace("\r", "\n"))
        if rows and _TMUX_STATUS_LINE.match(rows[-1].lstrip()):
            return rows[:-1]
        return screen_rows

    def _tmux(self, window: dict, screen_rows: list, lines: int) -> tuple:
        if _runs_local_tmux(window):
            where, prefix = "local tmux", []
        else:
            host = remote_host(window)
            if not host:
                return "", "tmux runs somewhere this machine cannot reach"
            where = f"tmux on {host}"
            prefix = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host]
        listing, status = self._call(prefix, _LIST_VISIBLE_PANES)
        if status == _NOT_FOUND:
            return "", f"could not find the tmux command for {where}"
        if listing is None:
            return "", f"could not read {where}"
        pane_id = self._matching_pane(listing, self._physical_rows(window, screen_rows))
        if pane_id is None:
            return "", f"could not match this window to one pane in {where}"
        history, _status = self._call(prefix, f"tmux capture-pane -p -J -S -{int(lines)} -E -1 -t {pane_id}")
        if history is None:
            return "", f"could not read history from {where}"
        rows = _rows(history)
        if not rows:
            return "", f"{where} has no earlier lines for this pane"
        return "\n".join(rows), where

    @staticmethod
    def _matching_pane(listing: str, screen_rows: list) -> str | None:
        matches = []
        for record in listing.split(_RECORD)[1:]:
            header, _, pane = record.partition("\n")
            fields = header.split()
            if len(fields) == 3 and _PANE_ID.fullmatch(fields[0]):
                score = match_score(pane, screen_rows)
                if score >= _MATCH_THRESHOLD:
                    matches.append((fields[2], fields[1] == "1", score, fields[0]))
        # Panes of one tmux window can all be visible (splits); the active one is in use.
        if len({window for window, *_ in matches}) != 1:
            return None
        return max(matches, key=lambda match: (match[1], match[2]))[3]

    def _call(self, prefix: list, script: str) -> tuple:
        """Run a tmux script locally or over ssh; return (stdout or None, exit status)."""
        script = _REQUIRE_TMUX + script
        # ssh hands its command to the remote login shell, which may not be POSIX (fish).
        command = prefix + ["sh -c " + shlex.quote(script)] if prefix else ["sh", "-c", script]
        try:
            result = self.run(command, capture_output=True, text=True, timeout=_TIMEOUT, env=tool_env())
        except (OSError, subprocess.TimeoutExpired):
            return None, None
        return (result.stdout if result.returncode == 0 else None), result.returncode
