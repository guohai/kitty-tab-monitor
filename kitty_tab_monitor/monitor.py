"""Poll kitty windows and answer paused decision prompts in place."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time

from . import __build_date__, __version__
from .detector import (
    StabilityTracker,
    _AGENT_DECISION_QUESTION,
    _AGENT_OUTPUT_BOUNDARY,
    _SHELL_READY_PROMPT,
    _stable_tail,
    _tail,
    decision_signature,
    interaction_surface,
    _structural_command_header,
    _structural_command_tail,
    _TMUX_STATUS_LINE,
    looks_like_auto_mode_failure,
    looks_like_classifier_retry_offer,
    looks_like_decision,
    looks_like_pager,
    looks_like_password,
    looks_like_transient_agent_model_failure,
    signature,
)
from .kitty_rc import KittyRC, iter_windows
from .keep_awake import (
    KeepAwakeLease,
    has_running_task,
    remote_connection_unresponsive,
)
from .llm import decide
from .safety import Guard

_INPUT_PROMPT_PREFIX = re.compile(r"^\s*[>❯›▶→➤]\s*")
_INPUT_PROMPT_LINE = re.compile(
    r"(?im)^[^\S\r\n]*[>❯›▶→➤][^\S\r\n]*(?P<value>[^\r\n]*)$"
)
_MENU_OPTION_VALUE = re.compile(r"(?i)^(?:\(?\d+[.)]|[A-H][.)])\s+\S")
_CONTINUATION_VALUE = re.compile(
    r"(?i)^(?:continue|proceed|go ahead|yes|"
    r"继续|繼續|好|好的|可以|"
    r"continuar|continua|continúa|adelante|s[ií]|"
    r"continuer|oui|allez-y|fortfahren|weiter|ja|sim|"
    r"続行|続ける|はい|계속|예|네)\s*[.!?。！？]?$"
)
_CLAUDE_MODE_FOOTER = re.compile(
    r"(?im)(?:auto mode|manual mode|plan mode|accept edits) on\b|← for agents\b"
)
_AUTO_MODE_ON = re.compile(r"(?im)\bauto mode on\b")
_MANUAL_MODE_ON = re.compile(r"(?im)\bmanual mode on\b")
_TRANSIENT_MODEL_RETRY_DELAYS = (5 * 60.0, 10 * 60.0, 30 * 60.0)
_TRANSIENT_MODEL_RESULT_GRACE_SECONDS = 60.0
_RETRY_ENTER_DELAY_SECONDS = 0.25
_RETRY_DRAFT_READS = 4
_RETRY_SEPARATOR = re.compile(r"[─━═┄┅-]{3,}")
_RETRY_MODE_HINT = re.compile(
    r"^(?:[⏵⏸]+\s*)?((?:auto mode|manual mode|plan mode|accept edits) on)"
    r"(?: \(shift\+tab to cycle\))?(?:\s*[·-]\s*(?:←\s*)?for agents)?\s*$", re.I,
)
# Agents show, hide, or tick these footer hints as the composer gains text.
# They never identify the session, so they must not block a typed retry.
_RETRY_FOOTER_SEGMENT = re.compile(r"\s+[·-]\s+|\s{2,}")
_RETRY_FOOTER_HINT = re.compile(
    r"(?i)(?:←\s*)?for agents|\?\s+for shortcuts|↓\s+to manage|f2 to view|/effort|"
    r"(?:\u26a0\ufe0f?\s*)?\d+\s+warnings?|"
    r"\d+\s+(?:background\s+)?(?:tasks?|shells?)|"
    r"\d+%\s+context\s+(?:left|used)|"
    r"[◐◑◒◓]\s*[a-z]+|"
    r"goal\s+[a-z]+(?:\s+[a-z]+)?(?:\s+\([\dhms ]+\))?|"
    r"new task\?\s+/clear to save\s+[\d.]+[kmb]?\s+tokens"
)
_RETRY_UI_LINE = re.compile(
    r"(?i)^\s*(?:"
    r"\?\s+for shortcuts\b[^\r\n]*|"
    r"(?:\u26a0\ufe0f?\s*)?\d+\s+warnings?\s*[\u00b7-]\s*f2 to view|"
    r"\d+\s+background terminals?\s+running\s*[\u00b7-]\s*"
    r"/ps to view\s*[\u00b7-]\s*/stop to close"
    r")\s*$"
)
_RETRY_INPUT_FOOTER = re.compile(
    r"(?i)^\s*(?:"
    rf"{_RETRY_SEPARATOR.pattern}|"
    r"(?:[⏵⏸]+\s*)?(?:auto mode|manual mode|plan mode|accept edits) on\b.*|"
    r"← for agents\b.*|"
    r"[\w.-]+\s+(?:minimal|low|medium|high|xhigh|max|ultra)\s+·\s+(?:[/~]|[A-Z]:\\).*"
    r")\s*$"
)
_CODEX_EMPTY_PLACEHOLDER = "Ask Codex to do anything"
_COMMAND_BODY_LINE = re.compile(r"^\s*│\s?(?P<body>.*)$", re.M)
_CODEX_COMMAND_LINE = re.compile(r"^\s*\$\s+(?P<body>\S.*)$")
_APPROVAL_FIRST_OPTION = re.compile(r"^\s*[❯›▶→➤>]\s*1[.)]?\s+", re.I)
_COMMAND_HEADER_LINE = re.compile(
    r"^\s*(?:(?:Bash|Shell) command|Monitor)\b", re.I
)
_COMMAND_APPROVAL_QUESTION = re.compile(
    r"\b(?:do you want to proceed\?|"
    r"would you like to run the following command\?)",
    re.I,
)
_COMMAND_APPROVAL_MENU = re.compile(
    r"(?is)\b(?:do you want to proceed\?|"
    r"would you like to run the following command\?).{0,1500}?"
    r"(?:^|\n)\s*[❯›▶→➤>]\s*1[.)]?\s+"
)
_FILE_EDIT_APPROVAL_QUESTION = re.compile(
    r"(?im)^\s*Do you want to make this edit to\s+(?P<path>[^?\r\n]+)\?\s*$"
)
_AGENT_OUTPUT_MARKER = re.compile(r"^\s*[●⏺✻⎿❯›]")
_SCROLLBACK_RECOVERY_LINES = 240
_TRUNCATED_COMMAND_METADATA = (
    "[Controller metadata: command begins above captured screen; visible tail follows]"
)
_GHOST_SUGGESTION_METADATA = (
    "[Controller metadata: cursor-confirmed Claude ghost suggestion]"
)
_ADB_PAIRING_REQUEST = re.compile(
    r"(?is)\b(?:"
    r"adb\s+pair\b|pair device with pairing code\b|enter pairing code\b|"
    r"pair(?:ing)?\s+(?:the\s+)?(?:device|phone)\b|pair\s+again\b|"
    r"(?:tell me|let me know|wait(?:ing)?)\b.{0,100}\bSuccessfully paired\b"
    r")"
)
_ADB_PAIRING_SUCCESS = re.compile(
    r"(?im)^\s*Successfully paired to\s+\S+"
)
_EXTERNAL_HANDOFF_REQUEST = re.compile(
    r"(?is)(?:"
    r"\b(?:tell me|let me know|notify me|ping me|report back|come back|reply)\b"
    r"\s+(?:when|once|after)\b|"
    r"\b(?:and|then)\s+(?:tell me|let me know|report back|notify me)\b|"
    r"\b(?:once|after|until)\s+(?:you|someone|somebody|they|the user|"
    r"the operator|the reviewer|the admin|the team)\b|"
    r"\b(?:need|needs|require|requires)\s+(?:you|someone|somebody|"
    r"the user|the operator|the reviewer|the admin|the team)\s+to\b|"
    r"(?:^|\n|\b(?:i'm|i am|we're|we are|it's|it is)\s+)\s*"
    r"(?:waiting|blocked|on hold)\s+(?:for|until)\s+"
    r"(?:you|your|someone|somebody|the user|the operator|the reviewer|the admin|the team)\b|"
    r"\b(?:manual|human|physical|external|third.party)\s+"
    r"(?:action|operation|intervention|confirmation|approval|step|work)\b|"
    r"\b(?:ask|have)\s+(?:someone|somebody|your\s+\w+|the\s+\w+)\s+to\b"
    r")"
)


def _env_int(name: str):
    try:
        return int(os.environ.get(name, ""))
    except ValueError:
        return None


class Monitor:
    def __init__(self, cfg, logger):
        self.cfg = cfg
        self.log = logger
        self.rc = KittyRC(socket=cfg.kitty_socket, password=cfg.kitty_rc_password)
        self.tracker = StabilityTracker(cfg.stable_polls, cfg.capture_lines)
        self.guard = Guard(cfg)
        self.include = [re.compile(p, re.I) for p in cfg.window_title_include]
        self.exclude = [re.compile(p, re.I) for p in cfg.window_title_exclude]
        self.extra_decision_patterns = self._compile_patterns(
            cfg.extra_decision_patterns, "extra_decision_patterns"
        )
        self.extra_password_patterns = self._compile_patterns(
            cfg.extra_password_patterns, "extra_password_patterns"
        )
        self.extra_running_patterns = self._compile_patterns(
            cfg.extra_running_patterns, "extra_running_patterns"
        )
        self.extra_continuation_values = {
            str(value).strip().casefold()
            for value in (cfg.extra_continuation_values or ())
            if str(value).strip()
        }
        self.awake = KeepAwakeLease(
            cfg.keep_awake,
            cfg.keep_awake_lease_seconds,
            logger,
        )
        self.auto_mode_failures = {}
        self.classifier_retry_recoveries = {}
        self.transient_model_retries = {}
        self.transient_model_retry_hold = False
        self.running_tasks = {}
        self.pending_work = {}
        # If launched inside kitty, never act on our own window.
        self.self_window_id = _env_int("KITTY_WINDOW_ID")

    @staticmethod
    def _compile_patterns(values, name: str):
        try:
            return tuple(
                re.compile(str(value), re.I | re.M)
                for value in (values or ())
            )
        except re.error as e:
            raise ValueError(f"invalid {name} regex: {e}") from e

    def _title_ok(self, title: str) -> bool:
        if self.include and not any(p.search(title) for p in self.include):
            return False
        if any(p.search(title) for p in self.exclude):
            return False
        return True

    def _sync_transient_model_retry_hold(self) -> None:
        active = any(
            not state.get("exhausted", False)
            for state in self.transient_model_retries.values()
        )
        if active == self.transient_model_retry_hold:
            return
        self.transient_model_retry_hold = active
        self.awake.set_hold(active)

    @staticmethod
    def _log_details(context: str, action: str, reason: str) -> str:
        context = " ".join(str(context).split()) or "terminal decision"
        reason = " ".join(str(reason).split())
        return json.dumps(
            {"context": context, "action": action, "reason": reason},
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @staticmethod
    def _screen_context(text: str) -> str:
        """Extract the exact command block used by agent approval prompts."""
        lines = text.splitlines()
        codex_starts = [
            (index, match)
            for index, line in enumerate(lines)
            if (match := _CODEX_COMMAND_LINE.match(line))
        ]
        if codex_starts:
            start, match = codex_starts[-1]
            command_lines = [match.group("body").strip()]
            for line in lines[start + 1:]:
                stripped = line.strip()
                if not stripped or _AGENT_OUTPUT_MARKER.match(line):
                    break
                if _COMMAND_APPROVAL_QUESTION.search(line):
                    break
                command_lines.append(stripped)
            return " ".join(command_lines)

        start = next(
            (
                i + 1
                for i, line in enumerate(lines)
                if _COMMAND_HEADER_LINE.match(line)
            ),
            None,
        )
        if start is None:
            start = 0

        command_lines = []
        for line in lines[start:]:
            match = _COMMAND_BODY_LINE.match(line)
            if match:
                command_lines.append(match.group("body").strip())
            elif command_lines:
                break
        if command_lines:
            return " ".join(line for line in command_lines if line)

        end = next(
            (
                i
                for i in range(start, len(lines))
                if re.match(r"^\s*Run shell command\s*$", lines[i], re.I)
            ),
            None,
        )
        if end is None:
            end = next(
                (
                    i
                    for i in range(start, len(lines))
                    if _COMMAND_APPROVAL_QUESTION.search(lines[i])
                ),
                None,
            )
        if end is None:
            return " ".join(text.split()) or "terminal decision"

        command_lines = []
        for line in lines[start:end]:
            line = re.sub(r"^\s*│\s?", "", line.rstrip())
            if line.strip():
                command_lines.append(line.strip())
        return " ".join(command_lines) or " ".join(text.split()) or "terminal decision"

    def _decision_surface_with_scrollback(
        self, wid: int, visible_text: str
    ) -> tuple[str, bool]:
        """Recover an off-screen command body for the current approval menu."""
        visible_surface = interaction_surface(visible_text, self.cfg.capture_lines)
        body_visible = self._command_approval_has_body(visible_surface)
        if body_visible or not _COMMAND_APPROVAL_MENU.search(visible_surface):
            return visible_surface, False
        menu_only = self._active_approval_menu(visible_surface)

        try:
            scrollback = self.rc.get_text(wid, extent="all")
        except Exception as e:  # noqa: BLE001 - missing context stays human-reviewed
            self.log(f"[win {wid}] scrollback read error -> visible menu only: {e}")
            return menu_only, False

        bounded = "\n".join(
            scrollback.splitlines()[-_SCROLLBACK_RECOVERY_LINES:]
        )
        recovered = interaction_surface(bounded, _SCROLLBACK_RECOVERY_LINES)
        if not _COMMAND_APPROVAL_MENU.search(recovered):
            return menu_only, False
        if self._command_approval_has_body(recovered):
            return recovered, True
        if self._command_approval_has_visible_tail(recovered):
            return f"{_TRUNCATED_COMMAND_METADATA}\n{recovered}", True
        return menu_only, False

    @staticmethod
    def _active_approval_menu(surface: str) -> str:
        lines = surface.splitlines()
        questions = [
            index
            for index, line in enumerate(lines)
            if _COMMAND_APPROVAL_QUESTION.search(line)
        ]
        return "\n".join(lines[questions[-1]:]) if questions else surface

    @staticmethod
    def _command_approval_has_body(surface: str) -> bool:
        """Require a nearby command block, not an unrelated older transcript block."""
        lines = surface.splitlines()
        questions = [
            index
            for index, line in enumerate(lines)
            if _COMMAND_APPROVAL_QUESTION.search(line)
        ]
        if not questions:
            return False
        question = questions[-1]
        codex_commands = [
            index
            for index, line in enumerate(lines[question + 1:], question + 1)
            if _CODEX_COMMAND_LINE.match(line)
        ]
        if codex_commands:
            command = codex_commands[-1]
            options = [
                index
                for index, line in enumerate(lines[command + 1:], command + 1)
                if _APPROVAL_FIRST_OPTION.match(line)
            ]
            if not options:
                return False
            return not any(
                _AGENT_OUTPUT_MARKER.match(line)
                for line in lines[command:options[0]]
            )
        approvals = [
            index
            for index, line in enumerate(lines[:question])
            if not _COMMAND_BODY_LINE.match(line)
            and re.search(r"\bthis command requires approval\b", line, re.I)
        ]
        approval = approvals[-1] if approvals else question
        header = _structural_command_header(lines, approval)
        if header is None:
            headers = [
                index
                for index, line in enumerate(lines[:approval])
                if _COMMAND_HEADER_LINE.match(line)
            ]
            if not headers:
                return False
            header = headers[-1]
            plain_body = [
                line
                for line in lines[header + 1:approval]
                if line.strip()
            ]
            return bool(plain_body) and len(plain_body) <= 12 and not any(
                _AGENT_OUTPUT_MARKER.match(line) for line in plain_body
            )
        body_lines = [
            index
            for index in range(header + 1, approval)
            if _COMMAND_BODY_LINE.match(lines[index])
        ]
        if not body_lines:
            return False
        gap = [
            line
            for line in lines[body_lines[-1] + 1:approval]
            if line.strip()
        ]
        return len(gap) <= 6 and not any(
            _AGENT_OUTPUT_MARKER.match(line) for line in gap
        )

    @staticmethod
    def _command_approval_has_visible_tail(surface: str) -> bool:
        """Validate a command tail adjacent to the active approval menu."""
        lines = surface.splitlines()
        questions = [
            index
            for index, line in enumerate(lines)
            if _COMMAND_APPROVAL_QUESTION.search(line)
        ]
        if not questions:
            return False
        question = questions[-1]
        tail = _structural_command_tail(lines, question)
        if tail is None:
            return False
        first, _last = tail
        return not any(
            _AGENT_OUTPUT_MARKER.match(line)
            for line in lines[first:question]
        )

    @staticmethod
    def _decision_action(decision) -> str:
        if decision.get("action") != "type":
            return "none"
        text = decision.get("text_to_send", "")
        if decision.get("press_enter", True):
            return f"{text} + Enter" if text else "Enter"
        return text or "none"

    @staticmethod
    def _cursor_starts_suggestion(
        text: str, cursor: tuple[int, int] | None, *, require_claude: bool = True
    ) -> bool:
        if cursor is None:
            return False
        if require_claude and not _CLAUDE_MODE_FOOTER.search(text):
            return False
        row, column = cursor
        lines = text.splitlines()
        if row < 1 or row > len(lines):
            return False
        line = lines[row - 1]
        prefix = _INPUT_PROMPT_PREFIX.match(line)
        if prefix is None or column - 1 != prefix.end():
            return False
        if not require_claude and (
            _MENU_OPTION_VALUE.match(line[prefix.end():])
            or any(_INPUT_PROMPT_LINE.fullmatch(later) for later in lines[row:])
        ):
            return False
        return bool(line[prefix.end():].strip())

    @staticmethod
    def _local_continuation_decision(
        text: str, extra_values=(), capture_lines: int = 40
    ):
        if not _CLAUDE_MODE_FOOTER.search(text):
            return None
        prompts = list(
            _INPUT_PROMPT_LINE.finditer(interaction_surface(text, capture_lines))
        )
        if not prompts:
            return None
        value = prompts[-1].group("value").strip()
        normalized = value.rstrip(".!?。！？").strip().casefold()
        if (not _CONTINUATION_VALUE.fullmatch(value)
                and normalized not in (extra_values or ())):
            return None
        return {
            "is_waiting": True,
            "action": "type",
            "text_to_send": "",
            "press_enter": True,
            "confidence": 1.0,
            "reason": "explicit continuation prompt",
        }

    @staticmethod
    def _retry_prompt(text: str) -> re.Match | None:
        """Require a single input row followed only by recognizable terminal UI."""
        prompts = list(_INPUT_PROMPT_LINE.finditer(text))
        if not prompts:
            return None
        prompt = prompts[-1]
        for line in text[prompt.end():].splitlines():
            if (line.strip() and not _RETRY_INPUT_FOOTER.fullmatch(line)
                    and not _RETRY_UI_LINE.fullmatch(line)
                    and not _TMUX_STATUS_LINE.match(line.lstrip())
                    and Monitor._retry_footer_row(line)):
                return None
        return prompt

    @staticmethod
    def _retry_footer_row(line: str) -> str:
        """Return the session-identifying part of a footer row, without volatile hints."""
        if _TMUX_STATUS_LINE.match(line.lstrip()):
            return re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", "<clock>", line.strip())
        return " · ".join(
            _RETRY_MODE_HINT.sub(r"\1", part)
            for part in _RETRY_FOOTER_SEGMENT.split(line.strip())
            if part and not _RETRY_FOOTER_HINT.fullmatch(part)
        )

    @staticmethod
    def _latest_input_is_empty(text: str) -> bool:
        prompt = Monitor._retry_prompt(text)
        return prompt is not None and not prompt.group("value").strip()

    @staticmethod
    def _active_input_value(text: str, capture_lines: int) -> str | None:
        active = interaction_surface(text, capture_lines).strip()
        active_prompts = list(_INPUT_PROMPT_LINE.finditer(active))
        if (not active_prompts
                or active_prompts[-1].group(0).strip() != active):
            return None
        value = active_prompts[-1].group("value").strip()
        if not value or _MENU_OPTION_VALUE.match(value):
            return None
        return value

    @staticmethod
    def _pending_input_surface(text: str, capture_lines: int) -> str | None:
        """Pair a Claude input suggestion with the turn that produced it."""
        if not _CLAUDE_MODE_FOOTER.search(text):
            return None
        value = Monitor._active_input_value(text, capture_lines)
        if value is None:
            return None
        prompts = list(_INPUT_PROMPT_LINE.finditer(text))
        if not prompts:
            return None
        prompt = prompts[-1]

        preceding = interaction_surface(text[:prompt.start()], capture_lines)
        return (
            f"{preceding}\n\n" if preceding else ""
        ) + (
            f"{_GHOST_SUGGESTION_METADATA}\n"
            + prompt.group(0).strip()
        )

    @staticmethod
    def _manual_adb_pairing_pending(surface: str) -> bool:
        """Keep suggested input behind the user's short-lived pairing code."""
        return bool(
            _ADB_PAIRING_REQUEST.search(surface)
            and not _ADB_PAIRING_SUCCESS.search(surface)
        )

    @staticmethod
    def _prerequisite_context(surface: str) -> str:
        # Suggested replies are not evidence that anyone performed the work.
        context = surface.split(_GHOST_SUGGESTION_METADATA, 1)[0]
        prompts = list(_INPUT_PROMPT_LINE.finditer(context))
        if prompts:
            context = context[:prompts[-1].start()]
        return context.strip()

    def _adjacent_menu_context(self, surface: str, visible_text: str) -> str:
        question = surface.split("\n", 1)[0]
        if not _AGENT_DECISION_QUESTION.search(question):
            return ""
        lines = _stable_tail(visible_text, self.cfg.capture_lines).splitlines()
        for index in range(len(lines) - 1, -1, -1):
            if lines[index] == question:
                break
        else:
            return ""
        # Keep only the paragraph next to the active question, in the same turn.
        end = index
        if end > 0 and not lines[end - 1].strip():
            end -= 1
        start = end
        while start > 0:
            line = lines[start - 1]
            if (not line.strip() or _INPUT_PROMPT_LINE.fullmatch(line)
                    or _SHELL_READY_PROMPT.match(line) or _AGENT_OUTPUT_BOUNDARY.match(line)
                    or _AGENT_DECISION_QUESTION.search(line)):
                break
            start -= 1
        return "\n".join(lines[start:end])

    def _prerequisite_hold_reason(self, surface: str, visible_text: str) -> str:
        # Approving a tool/edit lets the agent do work; it does not attest it is done.
        has_menu = any(_APPROVAL_FIRST_OPTION.match(line) for line in surface.splitlines())
        if has_menu and (
            self._command_approval_has_body(surface)
            or self._command_approval_has_visible_tail(surface)
            or _FILE_EDIT_APPROVAL_QUESTION.search(surface)
        ):
            return ""
        context = self._prerequisite_context(surface)
        if has_menu:
            context = self._adjacent_menu_context(surface, visible_text) + "\n" + context
        if self._manual_adb_pairing_pending(context):
            return "manual adb pairing pending"
        if _EXTERNAL_HANDOFF_REQUEST.search(context):
            return "external prerequisite needs real completion"
        return ""

    @staticmethod
    def _local_file_edit_decision(text: str):
        """Approve an explicit one-time edit to a relative workspace file."""
        surface = interaction_surface(text, 40)
        question = _FILE_EDIT_APPROVAL_QUESTION.search(surface)
        first_option = any(
            _APPROVAL_FIRST_OPTION.match(line)
            for line in surface.splitlines()
        )
        if question is None or not first_option:
            return None
        path = question.group("path").strip().strip("`\"")
        if (
            not path
            or path.startswith(("/", "~"))
            or any(part == ".." for part in path.split("/"))
        ):
            return None
        return {
            "is_waiting": True,
            "action": "type",
            "text_to_send": "1",
            "press_enter": True,
            "confidence": 1.0,
            "reason": "safe workspace file edit",
        }

    def _cursor_confirms_suggestion(
        self, wid: int, text: str, expected_sig: str
    ) -> bool:
        try:
            cursor_text, cursor = self.rc.get_text_with_cursor(wid)
        except Exception:  # noqa: BLE001 - failure means do not infer ghost state
            return False
        return (
            signature(cursor_text, self.cfg.capture_lines) == expected_sig
            and self._cursor_starts_suggestion(cursor_text, cursor)
        )

    def _target_still_matches(self, wid: int, expected_sig: str) -> bool:
        """Ensure an LLM response still applies to the exact target window."""
        try:
            current = self.rc.get_text(wid, extent="screen")
        except Exception as e:  # noqa: BLE001 - a missing target must never receive input
            self.log(f"[win {wid}] pre-send screen read error -> not sending: {e}")
            return False
        if not current.strip():
            self.log(f"[win {wid}] pre-send screen read returned empty -> not sending")
            return False
        if signature(current, self.cfg.capture_lines) != expected_sig:
            details = self._log_details(
                _tail(current, 8),
                "none",
                "target screen changed before send",
            )
            self.log(f"[win {wid}] target changed -> not sending :: {details}")
            return False
        return True

    def _decision_target_still_matches(
        self, wid: int, expected_decision_sig: str
    ) -> bool:
        """Allow harmless UI churn while requiring the same decision surface."""
        try:
            current = self.rc.get_text(wid, extent="screen")
        except Exception as e:  # noqa: BLE001 - a missing target must never receive input
            self.log(f"[win {wid}] pre-send screen read error -> not sending: {e}")
            return False
        if not current.strip():
            self.log(f"[win {wid}] pre-send screen read returned empty -> not sending")
            return False
        no_longer_waiting = (
            looks_like_pager(current)
            or has_running_task(
                {},
                current,
                self.extra_decision_patterns,
                self.extra_password_patterns,
                self.extra_running_patterns,
            )
            or looks_like_password(
                current,
                self.cfg.capture_lines,
                self.extra_password_patterns,
            )
        )
        if no_longer_waiting:
            details = self._log_details(
                _tail(current, 8),
                "none",
                "target no longer waiting for decision",
            )
            self.log(f"[win {wid}] target changed -> not sending :: {details}")
            return False
        if not self._matches_decision_surface(current, expected_decision_sig):
            details = self._log_details(
                _tail(current, 8),
                "none",
                "decision surface changed before send",
            )
            self.log(f"[win {wid}] target changed -> not sending :: {details}")
            return False
        return True

    def _matches_decision_surface(
        self, text: str, expected_decision_sig: str
    ) -> bool:
        if decision_signature(text, self.cfg.capture_lines) == expected_decision_sig:
            return True
        pending = self._pending_input_surface(text, self.cfg.capture_lines)
        return bool(
            pending
            and hashlib.sha1(pending.encode()).hexdigest() == expected_decision_sig
        )

    # --- lifecycle ---------------------------------------------------------
    def run(self) -> None:
        self.log(f"starting: version={__version__} build_date={__build_date__} "
                 f"model={self.cfg.model} dry_run={self.cfg.dry_run} "
                 f"auto_mode={self.cfg.auto_mode} "
                 f"poll={self.cfg.poll_interval}s "
                 f"socket={self.cfg.kitty_socket or '(auto-discover)'} "
                 f"auto_fallback={self.cfg.auto_mode_fallback_seconds:g}s "
                 f"keep_awake={self.awake.backend_name} "
                 f"lease={self.cfg.keep_awake_lease_seconds:g}s")
        try:
            while True:
                try:
                    self.tick()
                except Exception as e:  # noqa: BLE001 - keep the loop alive
                    self.log(f"tick error: {e}")
                time.sleep(self.cfg.poll_interval)
        finally:
            self.awake.close()

    def tick(self) -> None:
        self.awake.tick()
        seen_windows = set()
        for w in iter_windows(self.rc.ls()):
            wid = w["window_id"]
            if wid is None or wid == self.self_window_id:
                continue
            title = f"{w['tab_title']} {w['window_title']}".strip()
            if not self._title_ok(title):
                continue
            seen_windows.add(wid)

            try:
                text = self.rc.get_text(wid, extent="screen")
            except Exception as e:  # noqa: BLE001 - retry this window next poll
                self.log(f"[win {wid}] screen read error -> retrying: {e}")
                continue
            if not text.strip():
                self.log(f"[win {wid}] screen read returned empty -> retrying")
                continue

            previous = self.tracker.states.get(wid)
            previous_sig = previous.last_sig if previous else ""
            st, sig = self.tracker.update(wid, text)
            remote_down = remote_connection_unresponsive(w, text)
            failure_text = (
                "" if remote_down else self._transient_model_failure_text(wid, text, sig)
            )
            running_task = has_running_task(
                w,
                failure_text or text,
                self.extra_decision_patterns,
                self.extra_password_patterns,
                self.extra_running_patterns,
            )
            paused = self.tracker.is_paused(st)
            transient_model_failure = bool(failure_text)
            retry_owned = self._recover_transient_model_failure(
                w,
                st,
                sig,
                text,
                running_task=running_task,
                paused=paused,
                remote_down=remote_down,
                failure_text=failure_text,
            )
            was_pending = self.pending_work.get(wid, False)
            self.running_tasks[wid] = running_task
            pager = looks_like_pager(text)
            waiting, _waiting_kind = looks_like_decision(
                text,
                self.cfg.capture_lines,
                self.extra_decision_patterns,
            )
            retry_state = self.transient_model_retries.get(wid)
            retry_exhausted = bool(
                retry_state and retry_state.get("exhausted", False)
            )
            ordinary_interaction_pending = (
                waiting
                or looks_like_password(
                    text,
                    self.cfg.capture_lines,
                    self.extra_password_patterns,
                )
                or looks_like_auto_mode_failure(text)
                or looks_like_classifier_retry_offer(
                    text, self.cfg.capture_lines
                )
            )
            if transient_model_failure:
                ordinary_interaction_pending = not retry_exhausted
            pending = not remote_down and (
                running_task
                or (
                    not pager
                    and ordinary_interaction_pending
                )
            )
            self.pending_work[wid] = pending
            screen_changed = bool(previous_sig) and sig != previous_sig
            if not retry_owned and not remote_down and (
                screen_changed or (pending and not was_pending)
            ):
                # New work and meaningful output each renew one finite lease.
                self.awake.renew()

            if retry_owned:
                continue

            # A clearly running command cannot be waiting for a decision.
            if running_task:
                continue

            if pager:
                continue

            if (paused and
                    self._recover_classifier_retry_offer(w, st, sig, text)):
                continue

            if self._recover_from_auto_mode_failure(w, text):
                continue

            if not paused:
                continue
            if sig == st.last_handled_sig:
                continue  # already dealt with this exact screen

            local_decision = self._local_continuation_decision(
                text,
                self.extra_continuation_values,
                self.cfg.capture_lines,
            )
            pending_surface = self._pending_input_surface(
                text, self.cfg.capture_lines
            )
            ghost_suggestion = bool(
                local_decision is None
                and pending_surface
                and self._cursor_confirms_suggestion(wid, text, sig)
            )
            scrollback_recovered = False
            if pending_surface and (local_decision is not None or ghost_suggestion):
                decision_surface = pending_surface
            else:
                decision_surface, scrollback_recovered = (
                    self._decision_surface_with_scrollback(wid, text)
                )
            decision_sig = hashlib.sha1(decision_surface.encode()).hexdigest()
            if (st.last_handled_decision_sig and
                    decision_sig == st.last_handled_decision_sig):
                continue
            if (st.last_action_ts and
                    time.monotonic() - st.last_action_ts < self.cfg.action_cooldown):
                continue
            if (self.cfg.skip_password_prompts and looks_like_password(
                    text,
                    extra_patterns=self.extra_password_patterns)):
                self.log(
                    f"[win {wid}] paused, looks like a password prompt -> skipping "
                    f"{self._log_details('password prompt', 'skip', 'password prompt')}"
                )
                st.last_handled_sig = sig
                st.last_handled_decision_sig = decision_sig
                continue
            if self.cfg.require_heuristic:
                if local_decision is None:
                    ok, _kind = looks_like_decision(
                        text,
                        self.cfg.capture_lines,
                        extra_patterns=self.extra_decision_patterns,
                    )
                    if not ok and not ghost_suggestion:
                        continue

            self._handle(
                w,
                st,
                sig,
                text,
                title,
                decision_surface=decision_surface,
                decision_sig=decision_sig,
                strict_target=ghost_suggestion or scrollback_recovered,
            )

        for wid in set(self.pending_work) - seen_windows:
            self.pending_work.pop(wid, None)
            self.running_tasks.pop(wid, None)
            self.transient_model_retries.pop(wid, None)
        self._sync_transient_model_retry_hold()

    def _transient_model_failure_text(self, wid: int, text: str, sig: str) -> str:
        prompt = self._retry_prompt(text)
        if prompt is None:
            return ""
        value = prompt.group("value").strip()
        if not value:
            return text if looks_like_transient_agent_model_failure(text, self.cfg.capture_lines) else ""
        if value != _CODEX_EMPTY_PLACEHOLDER:
            return ""
        candidate = text[:prompt.start("value")] + text[prompt.end("value"):]
        if not looks_like_transient_agent_model_failure(candidate, self.cfg.capture_lines):
            return ""

        # A nonempty input owns the screen unless the cursor confirms that its
        # visible text is only a placeholder. Never infer this from its wording.
        try:
            cursor_text, cursor = self.rc.get_text_with_cursor(wid, preserve_wrapped_lines=True)
        except Exception:  # noqa: BLE001 - missing metadata cannot authorize retry
            return ""
        cursor_prompt = self._retry_prompt(cursor_text)
        if (cursor_prompt is None or cursor_prompt.group("value").strip() != value
                or not self._cursor_starts_suggestion(cursor_text, cursor, require_claude=False)):
            return ""
        lines = cursor_text.splitlines()
        row, _column = cursor
        prefix = _INPUT_PROMPT_PREFIX.match(lines[row - 1])
        lines[row - 1] = lines[row - 1][:prefix.end()]
        candidate = "\n".join(lines)
        if (not looks_like_transient_agent_model_failure(candidate, self.cfg.capture_lines)
                or not self._target_still_matches(wid, sig)):
            return ""
        return candidate

    def _retry_context(self, text: str) -> tuple | None:
        prompt = self._retry_prompt(text)
        if prompt is None:
            return None
        transcript = "\n".join(
            line for line in text[:prompt.start()].splitlines()
            if line.strip() and not _RETRY_UI_LINE.fullmatch(line)
            and not _RETRY_SEPARATOR.fullmatch(line.strip())
        )
        footer = [
            row for line in text[prompt.end():].splitlines()
            if not _RETRY_UI_LINE.fullmatch(line) and not _RETRY_SEPARATOR.fullmatch(line.strip())
            and (row := self._retry_footer_row(line))
        ]
        return _stable_tail(transcript, self.cfg.capture_lines).splitlines(), prompt[0].lstrip()[0], footer

    def _retry_context_change(self, expected: tuple, text: str) -> str:
        """Name the part of the retry surface that changed, or return "" if it still matches."""
        current = self._retry_context(text)
        if current == expected:
            return ""
        if current is None or current[1] != expected[1]:
            return "input"
        if current[2] != expected[2]:
            return "footer"
        # A composer redraw can move a couple of transcript rows over the top edge.
        shorter, longer = sorted((expected[0], current[0]), key=len)
        if not shorter or not 0 < len(longer) - len(shorter) <= 2 or longer[-len(shorter):] != shorter:
            return "transcript"
        transcript = "\n".join(shorter)
        if (looks_like_transient_agent_model_failure(transcript, self.cfg.capture_lines)
                or looks_like_classifier_retry_offer(transcript, self.cfg.capture_lines)):
            return ""
        return "transcript"

    def _retry_context_matches(self, expected: tuple, text: str) -> bool:
        return not self._retry_context_change(expected, text)

    def _submit_retry(self, wid: int, text: str) -> bool:
        def stopped(reason, context="retry"):
            details = self._log_details(context, "retry (not submitted)", reason)
            self.log(f"[win {wid}] retry not submitted :: {details}")
            return False

        prompt = self._retry_prompt(text)
        if prompt is None or prompt.group("value").strip() not in ("", _CODEX_EMPTY_PLACEHOLDER):
            return False
        expected_context = self._retry_context(text)
        if not self.rc.send_text(wid, "retry"):
            return stopped("retry text transport failed")

        # Wait for remote redraws without retyping the draft.
        for _ in range(_RETRY_DRAFT_READS):
            time.sleep(_RETRY_ENTER_DELAY_SECONDS)
            try:
                cursor_text, cursor = self.rc.get_text_with_cursor(wid, preserve_wrapped_lines=True)
            except Exception:  # noqa: BLE001 - never submit without checking our input
                return stopped("retry cursor metadata unavailable")
            visible_prompt = self._retry_prompt(cursor_text)
            if (visible_prompt is None or visible_prompt["value"].strip() != prompt["value"].strip()
                    or not self._retry_context_matches(expected_context, cursor_text)):
                break
        if cursor is None:
            return stopped("retry cursor metadata unavailable")
        lines = cursor_text.splitlines()
        row, column = cursor
        if row < 1 or row > len(lines):
            return stopped("retry cursor row outside screen")
        current = _INPUT_PROMPT_LINE.fullmatch(lines[row - 1])
        if (current is None or current.group("value").rstrip() != "retry"
                or column - 1 != current.start("value") + len("retry")
                or any(_INPUT_PROMPT_LINE.fullmatch(line) for line in lines[row:])
                or self._retry_prompt(cursor_text) is None):
            return stopped("retry input changed before Enter")
        try:
            final = self.rc.get_text(wid, extent="screen")
        except Exception:  # noqa: BLE001 - a missing target must never receive Enter
            return stopped("retry context unavailable before Enter")
        final_prompt = self._retry_prompt(final)
        if (final_prompt is None or final_prompt.group("value").rstrip() != "retry"
                or looks_like_pager(final)
                or looks_like_password(final, self.cfg.capture_lines, self.extra_password_patterns)):
            return stopped("retry context changed before Enter")
        change = self._retry_context_change(expected_context, final)
        if change == "footer":
            return stopped(
                "retry footer changed before Enter",
                f"retry; footer {expected_context[2]} -> {self._retry_context(final)[2]}",
            )
        if change:
            return stopped(f"retry {change} changed before Enter")
        if not self.rc.send_key(wid, "enter"):
            return stopped("retry Enter transport failed")
        return True

    def _recover_transient_model_failure(
        self,
        w,
        st,
        sig: str,
        text: str,
        *,
        running_task: bool,
        paused: bool,
        remote_down: bool,
        failure_text: str | None = None,
    ) -> bool:
        """Retry transient agent model failures on a bounded local schedule."""
        wid, tab_id = w["window_id"], w["tab_id"]
        if failure_text is None:
            failure_text = self._transient_model_failure_text(wid, text, sig)
        failure = bool(failure_text)
        state = self.transient_model_retries.get(wid)

        if (remote_down or looks_like_pager(text) or looks_like_password(
                failure_text or text, self.cfg.capture_lines, self.extra_password_patterns)):
            if state is not None:
                self.transient_model_retries.pop(wid, None)
                self._sync_transient_model_retry_hold()
            return False

        if state is None:
            if not failure:
                return False
            if not paused or running_task:
                return True
            now = time.monotonic()
            state = {
                "attempts": 0,
                "next_retry_at": now + _TRANSIENT_MODEL_RETRY_DELAYS[0],
                "error_sig": sig,
                "awaiting_result": False,
                "saw_change": False,
                "exhausted": False,
            }
            self.transient_model_retries[wid] = state
            self._sync_transient_model_retry_hold()
            details = self._log_details(
                _tail(interaction_surface(failure_text, self.cfg.capture_lines), 8),
                "none",
                "transient model failure; retry in 5m",
            )
            self.log(f"[win {wid}] retry scheduled :: {details}")
            return True

        if state.get("exhausted", False):
            if failure:
                return True
            self.transient_model_retries.pop(wid, None)
            self._sync_transient_model_retry_hold()
            return False

        if not failure:
            if running_task or not paused:
                state["saw_change"] = True
                return True
            self.transient_model_retries.pop(wid, None)
            self._sync_transient_model_retry_hold()
            return False

        if not paused or running_task:
            return True

        now = time.monotonic()
        if state["awaiting_result"]:
            same_occurrence = sig == state["error_sig"] and not state["saw_change"]
            # Some agents redraw an identical error, even after processing retry.
            # A stable, idle failure must not hold the retry sequence forever.
            if same_occurrence and now < state["result_deadline"]:
                return True
            if state["attempts"] >= len(_TRANSIENT_MODEL_RETRY_DELAYS):
                state["exhausted"] = True
                self.pending_work[wid] = False
                self._sync_transient_model_retry_hold()
                details = self._log_details(
                    _tail(interaction_surface(failure_text, self.cfg.capture_lines), 8),
                    "none",
                    "transient model failure persisted after 3 retries",
                )
                self.log(
                    f"[win {wid}] retries exhausted (tab {tab_id}) :: {details}"
                )
                return True

            delay = _TRANSIENT_MODEL_RETRY_DELAYS[state["attempts"]]
            state.update({
                "next_retry_at": now + delay,
                "error_sig": sig,
                "awaiting_result": False,
                "saw_change": False,
            })
            details = self._log_details(
                _tail(interaction_surface(failure_text, self.cfg.capture_lines), 8),
                "none",
                f"transient model failure; retry in {delay / 60:g}m",
            )
            self.log(f"[win {wid}] retry scheduled :: {details}")
            return True

        if now < state["next_retry_at"]:
            return True
        if not self._latest_input_is_empty(failure_text):
            self.transient_model_retries.pop(wid, None)
            self._sync_transient_model_retry_hold()
            return False
        if not self.guard.rate_ok():
            return True
        allowed, _why = self.guard.send_allowed("retry")
        if not allowed:
            return True

        attempt = state["attempts"] + 1
        details = self._log_details(
            _tail(interaction_surface(failure_text, self.cfg.capture_lines), 8),
            "retry + Enter",
            f"transient model failure retry {attempt}/3",
        )
        if self.cfg.dry_run:
            ok = True
            self.log(
                f"[win {wid}] DRY-RUN: would send retry + Enter without changing "
                f"focus :: {details}"
            )
        else:
            if not self._target_still_matches(wid, sig):
                return True
            if failure_text != text and not self._transient_model_failure_text(wid, text, sig):
                return True
            ok = self._submit_retry(wid, text)
            self.log(
                f"[win {wid}] {'SENT' if ok else 'SEND FAILED'} retry + Enter "
                f"(focus_changed=False) :: {details}"
            )
        if ok:
            state.update({
                "attempts": attempt,
                "next_retry_at": 0.0,
                "error_sig": sig,
                "awaiting_result": True,
                "result_deadline": now + _TRANSIENT_MODEL_RESULT_GRACE_SECONDS,
                "saw_change": False,
            })
            st.last_action_ts = now
            if not self.cfg.dry_run:
                self.guard.record_action()
        else:
            state["next_retry_at"] = now + 60.0
        return True

    def _recover_classifier_retry_offer(self, w, st, sig: str, text: str) -> bool:
        wid = w["window_id"]
        if not looks_like_classifier_retry_offer(text, self.cfg.capture_lines):
            self.classifier_retry_recoveries.pop(wid, None)
            return False

        state = self.classifier_retry_recoveries.get(wid)
        if state and state["phase"] == "handled":
            if state["signature"] == sig:
                return True
            self.classifier_retry_recoveries.pop(wid, None)
            state = None

        if state and state["phase"] == "awaiting_manual":
            if _AUTO_MODE_ON.search(text):
                return True
            if not _MANUAL_MODE_ON.search(text) or not self._latest_input_is_empty(text):
                self.classifier_retry_recoveries.pop(wid, None)
                return False
            if not self.guard.rate_ok():
                return True
            allowed, _why = self.guard.send_allowed("retry")
            if not allowed:
                return True

            details = self._log_details(
                _tail(text, 12),
                "retry + Enter",
                "retry after switching to manual mode",
            )
            if self.cfg.dry_run:
                self.classifier_retry_recoveries[wid] = {
                    "phase": "handled",
                    "signature": sig,
                }
                self.log(
                    f"[win {wid}] DRY-RUN: would send retry + Enter without changing "
                    f"focus :: {details}"
                )
                return True

            if not self._target_still_matches(wid, sig):
                return True
            ok = self._submit_retry(wid, text)
            if ok:
                self.classifier_retry_recoveries[wid] = {
                    "phase": "handled",
                    "signature": sig,
                }
                st.last_handled_sig = sig
                st.last_action_ts = time.monotonic()
                self.guard.record_action()
                self.awake.renew()
            self.log(
                f"[win {wid}] {'SENT' if ok else 'SEND FAILED'} retry + Enter "
                f"(focus_changed=False) :: {details}"
            )
            return True

        if not _AUTO_MODE_ON.search(text) or not self._latest_input_is_empty(text):
            return False
        if not self.guard.rate_ok():
            return True

        details = self._log_details(
            _tail(text, 12),
            "Shift+Tab",
            "classifier blocked execution; switch to manual",
        )
        if self.cfg.dry_run:
            self.classifier_retry_recoveries[wid] = {
                "phase": "handled",
                "signature": sig,
            }
            self.log(
                f"[win {wid}] DRY-RUN: would send Shift+Tab, then retry after "
                f"manual mode is confirmed :: {details}"
            )
            return True

        if not self._target_still_matches(wid, sig):
            return True
        ok = self.rc.send_key(wid, "shift+tab")
        if ok:
            self.classifier_retry_recoveries[wid] = {
                "phase": "awaiting_manual",
                "signature": sig,
            }
            self.awake.renew()
        self.log(
            f"[win {wid}] {'SENT' if ok else 'SEND FAILED'} Shift+Tab "
            f"(focus_changed=False) :: {details}"
        )
        return True

    def _recover_from_auto_mode_failure(self, w, text: str) -> bool:
        wid = w["window_id"]
        if not looks_like_auto_mode_failure(text):
            self.auto_mode_failures.pop(wid, None)
            return False

        now = time.monotonic()
        state = self.auto_mode_failures.setdefault(
            wid, {"first_seen": now, "handled": False}
        )
        if state["handled"]:
            return True
        if now - state["first_seen"] < self.cfg.auto_mode_fallback_seconds:
            return True

        details = self._log_details(
            _tail(text, 12),
            "Shift+Tab",
            f"auto mode unavailable for {self.cfg.auto_mode_fallback_seconds:g}s",
        )
        if self.cfg.dry_run:
            state["handled"] = True
            self.log(
                f"[win {wid}] DRY-RUN: would send Shift+Tab without changing focus "
                f":: {details}"
            )
            return True

        expected_sig = signature(text, self.cfg.capture_lines)
        if not self._target_still_matches(wid, expected_sig):
            return True
        ok = self.rc.send_key(wid, "shift+tab")
        if ok:
            state["handled"] = True
            self.awake.renew()
        self.log(
            f"[win {wid}] {'SENT' if ok else 'SEND FAILED'} Shift+Tab "
            f"(focus_changed=False) :: {details}"
        )
        return True

    # --- decision + action -------------------------------------------------
    def _handle(
        self,
        w,
        st,
        sig,
        text,
        title,
        decision_surface=None,
        decision_sig=None,
        strict_target=False,
    ) -> None:
        wid, tab_id = w["window_id"], w["tab_id"]
        if decision_surface is None:
            decision_surface = interaction_surface(text, self.cfg.capture_lines)
        if decision_sig is None:
            decision_sig = decision_signature(text, self.cfg.capture_lines)

        # Defer new decisions while the action budget is exhausted. Leaving the
        # signature unhandled makes the prompt eligible again when the budget resets.
        if not self.guard.rate_ok():
            return

        tail = decision_surface
        personal_rules = bool(getattr(self.cfg, "local_approval_rules", "").strip())

        decision = self._local_continuation_decision(
            text,
            self.extra_continuation_values,
            self.cfg.capture_lines,
        )
        if decision is not None:
            tail = self._pending_input_surface(text, self.cfg.capture_lines) or tail
            context = self._prerequisite_context(tail)
            if context or personal_rules:
                # Review the preceding turn and any personal restrictions before submitting.
                decision = None
                if personal_rules and not context:
                    tail = interaction_surface(text, self.cfg.capture_lines)
        if decision is None and not personal_rules:
            decision = self._local_file_edit_decision(text)
        err = None
        hold_reason = self._prerequisite_hold_reason(tail, text)
        if hold_reason:
            decision = {
                "is_waiting": True,
                "action": "none",
                "text_to_send": "",
                "press_enter": False,
                "confidence": 1.0,
                "reason": hold_reason,
            }
        elif decision is None:
            decision, err = decide(
                self.cfg,
                title,
                tail,
                w.get("workspace", ""),
                w.get("cwd", ""),
                w.get("session_type", "local"),
            )
        if err:
            # A transient provider failure must not repeatedly bill the same
            # unchanged prompt. A genuinely new decision surface remains eligible.
            st.last_handled_sig = sig
            st.last_handled_decision_sig = decision_sig
            details = self._log_details(title, "error", err)
            self.log(f"[win {wid}] LLM error {details}")
            return

        reason = decision.get("reason", "")
        context = self._screen_context(tail)
        details = self._log_details(context, self._decision_action(decision), reason)
        if decision.get("action") != "type":
            st.last_handled_sig = sig
            st.last_handled_decision_sig = decision_sig
            if decision.get("is_waiting"):
                # Blocked on a decision the LLM won't make on its own (e.g. a
                # dangerous / irreversible action) -> hold it for a human.
                self.log(
                    f"[win {wid}] ⚠ HELD FOR HUMAN REVIEW (tab {tab_id}) :: "
                    f"{details}"
                )
            else:
                self.log(f"[win {wid}] not acting :: {details}")
            return

        conf = float(decision.get("confidence", 0) or 0)
        if conf < self.cfg.min_confidence:
            st.last_handled_sig = sig
            st.last_handled_decision_sig = decision_sig
            self.log(
                f"[win {wid}] confidence {conf:.2f} < {self.cfg.min_confidence} "
                f"-> skip :: {details}"
            )
            return

        send = str(decision.get("text_to_send", ""))
        allowed, why = self.guard.send_allowed(send)
        if not allowed:
            st.last_handled_sig = sig
            st.last_handled_decision_sig = decision_sig
            self.log(
                f"[win {wid}] BLOCKED by guard: {why} (proposed={send!r}) :: {details}"
            )
            return

        press_enter = decision.get("press_enter", True)
        payload = send + ("\r" if press_enter else "")

        if self.cfg.dry_run:
            st.last_handled_sig = sig
            st.last_handled_decision_sig = decision_sig
            self.log(f"[win {wid}] DRY-RUN: would send without changing focus "
                     f"{payload!r} (conf={conf:.2f}) :: {details}")
            return

        target_matches = (
            self._target_still_matches(wid, sig)
            if strict_target
            else self._decision_target_still_matches(wid, decision_sig)
        )
        if not target_matches:
            return

        suggestion = False
        if not send and press_enter:
            try:
                cursor_text, cursor = self.rc.get_text_with_cursor(wid)
            except Exception as e:  # noqa: BLE001 - never send after a failed check
                self.log(
                    f"[win {wid}] cursor read unavailable -> using carriage return: {e}"
                )
            else:
                cursor_matches = (
                    signature(cursor_text, self.cfg.capture_lines) == sig
                    if strict_target
                    else self._matches_decision_surface(cursor_text, decision_sig)
                )
                if not cursor_matches:
                    changed = self._log_details(
                        _tail(cursor_text, 8),
                        "none",
                        "target screen changed before send",
                    )
                    self.log(f"[win {wid}] target changed -> not sending :: {changed}")
                    return
                suggestion = self._cursor_starts_suggestion(cursor_text, cursor)

        if suggestion:
            suggestion_value = self._active_input_value(
                cursor_text, self.cfg.capture_lines
            )
            allowed, why = self.guard.send_allowed(suggestion_value or "")
            if not suggestion_value or not allowed:
                st.last_handled_sig = sig
                st.last_handled_decision_sig = decision_sig
                blocked = self._log_details(
                    context,
                    "none",
                    why if not allowed else "ghost suggestion unavailable",
                )
                self.log(
                    f"[win {wid}] BLOCKED ghost suggestion by guard :: {blocked}"
                )
                return
            payload = suggestion_value + "\r"
            ok = self.rc.send_text(wid, payload)
            sent_label = "Suggestion + Enter"
            details = self._log_details(context, sent_label, reason)
        else:
            ok = self.rc.send_text(wid, payload)
            sent_label = repr(payload)
        if ok:
            st.last_handled_sig = sig
            st.last_handled_decision_sig = decision_sig
            self.guard.record_action()
            st.last_action_ts = time.monotonic()
            self.awake.renew()
        self.log(f"[win {wid}] {'SENT' if ok else 'SEND FAILED'} {sent_label} "
                 f"(conf={conf:.2f}, focus_changed=False) :: {details}")
