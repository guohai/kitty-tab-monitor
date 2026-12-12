"""Recognize the latest completed shell command and its output."""
from __future__ import annotations

import hashlib
import re
import shlex
from dataclasses import dataclass
from pathlib import PurePath

from .detector import _TMUX_STATUS_LINE, looks_like_pager, looks_like_password

_AUTOMATIC_HISTORY_LINES = 160
_ENV_LABEL = r"\([\w.-]+\)"
_HEADER = re.compile(rf"^(?:{_ENV_LABEL}[ \t]+)?#\s+[\w.-]+@[\w.-]+\s+in\s+.+"
                     r"\[\d{1,2}:\d{2}(?::\d{2})?\].*$")
_PROMPT = re.compile(
    r"^(?:\([^()\r\n]+\)[ \t]+)?(?P<owner>[\w.-]+@[\w.-]+(?::[^\r\n]*?)?)?"
    r"[$%](?:[ \t]+(?P<command>.*))?$"
)
_TRAILING_ENV_LABEL = re.compile(rf"[ \t]{{2,}}{_ENV_LABEL}[ \t]*$")
_STATUS = re.compile(r"(?:^|\s)C:(\d+)\b")
_SHELLS = {"bash", "dash", "fish", "ksh", "sh", "tcsh", "zsh"}
_TRANSPORTS = {"autossh", "mosh", "mosh-client", "screen", "ssh", "tmux"}
_AGENTS = {"aider", "amp", "claude", "claude-code", "codex", "copilot", "cursor-agent", "gemini", "opencode"}
_AGENT_INPUT = re.compile(
    r"^\s*(?:[\u276f\u203a](?:[ \t]|$)|\? for shortcuts\b|"
    r"(?:auto|manual|plan|accept edits) mode on\b)", re.I,
)
_PANE_BORDER = re.compile(r"[\u2502\u2503\u2551]|[\u2500\u2501\u2550]{4,}")
_MOSH_STATUS = re.compile(r"(?im)^\s*mosh:.*(?:last contact|nothing received|connection (?:lost|closed))")
_ERROR = re.compile(
    r"(?im)^\s*(?:"
    r"(?:[^\n:]{1,70}:\s*){0,2}(?:unknown|invalid|unrecognized) (?:command|option|argument)\b|"
    r"(?:[^\n:]{1,70}:\s*){0,3}(?:command not found|permission denied|no such file or directory|"
    r"too (?:many|few) arguments|syntax error|connection refused)\b|"
    r"(?:fatal|error)(?:\[[^\]\n]+\])?:\s+\S|"
    r"npm (?:err!|error)\s+missing script:|"
    r"git: '[^'\n]+' is not a git command\.|"
    r"(?:ModuleNotFoundError: |[^\n:]+: )?No module named |"
    r"Traceback \(most recent call last\):)"
)
_CANCELLED = re.compile(r"(?:\^(?:C|\\)\s*$|^\s*(?:KeyboardInterrupt|Interrupted|Cancelled|Canceled)\.?\s*$)", re.M)
_ROUTINE = re.compile(r"^(?:command\s+)?(?:grep|egrep|fgrep|rg|test|false|diff|cmp|\[\[?)(?:\s|$)")
_SENSITIVE = re.compile(
    r"(?i)\b(?:password|passwd|passphrase|api[_-]?key|access[_-]?token|secret(?:[_-]?key)?|"
    r"authorization|cookie|client[_-]?secret|private[_-]?key)\b[\"']?\s*(?:[:=]|\s+\S)|"
    r"(?:^|\s)--(?:password|passphrase|token|secret|api-key|access-token|client-secret)\b|"
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"AKIA[A-Z0-9]{16}|Bearer\s+\S+)|-----BEGIN [^-\n]*PRIVATE KEY-----|"
    r"\b\w+://[^/\s:@]+:[^/\s@]+@|(?:^|[/\s])\.env(?:[.\s]|$)"
)
_ENV_DUMP = re.compile(r"(?:command\s+)?(?:env|printenv|set|export)(?:\s+-p)?$")
_COMMAND_WRAPPERS = {"command", "env", "exec", "sudo", "npx", "uvx"}


@dataclass(frozen=True)
class ShellRound:
    command: str
    output: str
    exit_code: int | None
    identity: str
    draft: bool

    @property
    def failed(self) -> bool:
        if self.exit_code in (0, 130, 131) or _CANCELLED.search(self.output):
            return False
        if _ROUTINE.match(self.command) and self.exit_code in (None, 1):
            return False
        return bool(self.exit_code or _ERROR.search(self.output))


_TMUX_ACTIVE_WINDOW = re.compile(r"\d+:[^\s\"]*\*")


def _tmux_identity(status_line: str) -> str:
    """The session and active window from tmux's status line.

    The clock and pane title change on their own, and a narrow pane cuts the window list (`<`, `>`),
    but tmux always keeps the active window visible.
    """
    line = status_line.strip()
    session = line[:line.index("]") + 1] if "]" in line else line.split()[0]
    active = _TMUX_ACTIVE_WINDOW.search(line[len(session):])
    return f"{session} {active.group()}" if active else session

def _launches_agent(command: str) -> bool:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        awaiting_program = True
        for word in lexer:
            if word in {";", "|", "||", "&&", "&", "("}:
                awaiting_program = True
            elif awaiting_program:
                name = PurePath(word).name.lower()
                if name in _AGENTS:
                    return True
                if "=" not in word and name not in _COMMAND_WRAPPERS and not word.startswith("-"):
                    awaiting_program = False
    except ValueError:
        return True
    return False


def _checked_round(command: str, output: str, code: int | None, identity: tuple,
                   draft: bool, full_output: bool) -> ShellRound | None:
    if (not command or _launches_agent(command) or _ENV_DUMP.fullmatch(command)
            or _SENSITIVE.search(command + "\n" + output)):
        return None
    tail = "\n".join(output.rsplit("\n", 30)[-30:])[-4000:]
    # A cached automatic explanation can be reused only if its input was identical.
    if full_output and output != tail:
        identity += ("full output",)
    else:
        output = tail
    digest = hashlib.sha256(repr(identity).encode()).hexdigest()
    return ShellRound(command, output, code, digest, draft)


def shell_round(window: dict, screen: str, *, full_output: bool = False,
                history: str | None = None, reported_output: str | None = None) -> ShellRound | None:
    """Use the prompt as the boundary and keep AI programs and unknown owners out."""
    if looks_like_pager(screen) or looks_like_password(screen) or _MOSH_STATUS.search(screen):
        return None
    owners = []
    wrapped_shell = False
    for process in window.get("foreground_processes") or ():
        args = process.get("cmdline") or []
        if isinstance(args, str):
            args = args.split()
        if not args:
            continue
        program = PurePath(str(args[0])).name.lstrip("-").lower()
        if program not in _SHELLS | _TRANSPORTS or (
            program in _SHELLS and "-c" in args[1:]
        ):
            return None
        wrapped_shell |= program in _TRANSPORTS
        owners.append((process.get("pid"), tuple(args)))
    if not owners:
        return None

    owners = sorted(owners, key=repr)
    if reported_output is not None:
        if wrapped_shell or not window.get("at_prompt") or window.get("in_alternate_screen"):
            return None
        command = window["last_reported_cmdline"].strip()
        code = window.get("last_cmd_exit_status")
        code = code if type(code) is int else None
        output = reported_output.rstrip("\n")
        return _checked_round(command, output, code, (owners, command, code, output), False, True)

    lines = (screen if history is None else history).rstrip().splitlines()
    if not full_output:
        lines = lines[-_AUTOMATIC_HISTORY_LINES:]
    tmux = ""
    if lines and _TMUX_STATUS_LINE.match(lines[-1].lstrip()):
        tmux = _tmux_identity(lines.pop())
    while lines and not lines[-1].strip():
        lines.pop()
    if len(lines) < 2:
        return None
    ready_index = len(lines) - 1
    ready = _PROMPT.fullmatch(_TRAILING_ENV_LABEL.sub("", lines[ready_index]))
    reported_command = ""
    if ready is None and re.fullmatch(_ENV_LABEL, lines[ready_index].strip()):
        # An environment label alone does not establish that a remote shell is idle.
        preceding_index = ready_index - 1
        while preceding_index > 0 and not lines[preceding_index].strip():
            preceding_index -= 1
        preceding = _PROMPT.fullmatch(lines[preceding_index])
        if preceding and not preceding["command"]:
            ready_index = preceding_index
            ready = preceding
        elif not wrapped_shell and window.get("at_prompt"):
            reported_command = window.get("last_reported_cmdline", "").strip()
            if reported_command:
                ready = _PROMPT.fullmatch("$")
    if ready is None:
        return None
    end = ready_index
    while end and (not lines[end - 1].strip() or re.fullmatch(_ENV_LABEL, lines[end - 1].strip())):
        end -= 1
    header = lines[end - 1] if end and _HEADER.fullmatch(lines[end - 1]) else ""
    if header:
        end -= 1
    for start in range(end - 1, -1, -1):
        line = lines[start]
        if _AGENT_INPUT.match(line) or _HEADER.match(line) or (tmux and _PANE_BORDER.search(line)):
            return None
        match = _PROMPT.fullmatch(line)
        if match is not None:
            command = (match["command"] or "").strip()
            break
    else:
        return None
    if ((not full_output and len(command) > 1200) or (reported_command and command != reported_command)):
        return None
    context = "\n".join(lines[start + 1:end]).strip()
    status = _STATUS.search(header)
    code = int(status.group(1)) if status else None
    previous_header = next((row for row in reversed(lines[:start])
                            if row.strip() and not re.fullmatch(_ENV_LABEL, row.strip())), "")
    if not _HEADER.fullmatch(previous_header):
        previous_header = ""
    # The first row of a tmux viewport can retain the command after its header scrolls away.
    command_at_top = full_output and tmux and start == 0 and not ready["command"]
    if (tmux or wrapped_shell) and not (
        (header and (previous_header or command_at_top)) or (ready["owner"] and match["owner"])
    ):
        return None
    identity = (owners, tmux, previous_header, line, context, header)
    return _checked_round(command, context, code, identity, bool((ready["command"] or "").strip()), full_output)
