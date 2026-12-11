"""Recognize a completed shell command in a bounded kitty viewport."""
from __future__ import annotations

import hashlib
import re
import shlex
from dataclasses import dataclass
from pathlib import PurePath

from .detector import _TMUX_STATUS_LINE, looks_like_pager, looks_like_password

_HEADER = re.compile(r"^#\s+[\w.-]+@[\w.-]+\s+in\s+.+\[\d{1,2}:\d{2}(?::\d{2})?\].*$")
_PROMPT = re.compile(
    r"^(?P<owner>(?:\([^\r\n]+\) )?[\w.-]+@[\w.-]+(?::[^\r\n]*?)?)?"
    r"[$%](?:[ \t]+(?P<command>.*))?$"
)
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


def shell_round(window: dict, screen: str) -> ShellRound | None:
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

    lines = screen.rstrip().splitlines()[-160:]
    tmux = ""
    if lines and _TMUX_STATUS_LINE.match(lines[-1].lstrip()):
        # tmux's quoted pane title and clock can change without a pane switch.
        tmux = re.split(r'\s+"|\s{3,}', lines.pop().strip(), maxsplit=1)[0].rstrip()
    while lines and not lines[-1].strip():
        lines.pop()
    if len(lines) < 2:
        return None
    ready = _PROMPT.fullmatch(lines[-1])
    if ready is None:
        return None
    end = len(lines) - 1
    while end and not lines[end - 1].strip():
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
    # Avoid app launches, echoed shell prompts in AI output, and credentials.
    if not command or len(command) > 1200 or _launches_agent(command):
        return None
    context = "\n".join(lines[start + 1:end]).strip()
    if _ENV_DUMP.fullmatch(command) or _SENSITIVE.search(command + "\n" + context):
        return None
    output = "\n".join(context.splitlines()[-30:])[-4000:]
    status = _STATUS.search(header)
    code = int(status.group(1)) if status else None
    previous_header = next((row for row in reversed(lines[:start]) if row.strip()), "")
    if not _HEADER.fullmatch(previous_header):
        previous_header = ""
    if (tmux or wrapped_shell) and not ((header and previous_header) or (ready["owner"] and match["owner"])):
        return None
    digest = hashlib.sha256(repr((sorted(owners, key=repr), tmux, previous_header,
                                  line, context, header)).encode()).hexdigest()
    return ShellRound(command, output, code, digest, bool((ready["command"] or "").strip()))
