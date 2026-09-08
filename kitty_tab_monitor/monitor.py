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
    _tail,
    decision_signature,
    interaction_surface,
    looks_like_auto_mode_failure,
    looks_like_classifier_retry_offer,
    looks_like_decision,
    looks_like_pager,
    looks_like_password,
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
        self.running_tasks = {}
        self.pending_work = {}
        self.awake_active = False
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

    def _set_awake_active(self, active: bool) -> None:
        active = bool(active)
        if active == self.awake_active:
            return
        self.awake_active = active
        self.awake.set_active(active)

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
        start = next(
            (
                i + 1
                for i, line in enumerate(lines)
                if re.match(r"^\s*(?:Bash|Shell) command\b", line, re.I)
            ),
            None,
        )
        if start is None:
            return " ".join(text.split()) or "terminal decision"

        end = next(
            (
                i
                for i in range(start, len(lines))
                if re.match(r"^\s*Run shell command\s*$", lines[i], re.I)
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
        text: str, cursor: tuple[int, int] | None
    ) -> bool:
        if cursor is None:
            return False
        if not _CLAUDE_MODE_FOOTER.search(text):
            return False
        row, column = cursor
        lines = text.splitlines()
        if row < 1 or row > len(lines):
            return False
        line = lines[row - 1]
        prefix = _INPUT_PROMPT_PREFIX.match(line)
        if prefix is None or column - 1 != prefix.end():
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
    def _latest_input_is_empty(text: str) -> bool:
        prompts = list(_INPUT_PROMPT_LINE.finditer(text))
        return bool(prompts and not prompts[-1].group("value").strip())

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
            "[Controller metadata: cursor-confirmed Claude ghost suggestion]\n"
            + prompt.group(0).strip()
        )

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
            running_task = has_running_task(
                w,
                text,
                self.extra_decision_patterns,
                self.extra_password_patterns,
                self.extra_running_patterns,
            )
            self.running_tasks[wid] = running_task
            pager = looks_like_pager(text)
            waiting, _waiting_kind = looks_like_decision(
                text,
                self.cfg.capture_lines,
                self.extra_decision_patterns,
            )
            pending = not remote_down and (
                running_task
                or (
                    not pager
                    and (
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
                )
            )
            self.pending_work[wid] = pending
            if pending:
                # Establish the hold before a potentially slow LLM request.
                self._set_awake_active(True)
            screen_changed = bool(previous_sig) and sig != previous_sig
            if not remote_down and screen_changed:
                self.awake.renew()

            # A clearly running command cannot be waiting for a decision.
            if running_task:
                continue

            if pager:
                continue

            if (self.tracker.is_paused(st) and
                    self._recover_classifier_retry_offer(w, st, sig, text)):
                continue

            if self._recover_from_auto_mode_failure(w, text):
                continue

            if not self.tracker.is_paused(st):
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
            decision_surface = (
                pending_surface
                if pending_surface and (local_decision is not None or ghost_suggestion)
                else interaction_surface(text, self.cfg.capture_lines)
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
                strict_target=ghost_suggestion,
            )

        for wid in set(self.pending_work) - seen_windows:
            self.pending_work.pop(wid, None)
            self.running_tasks.pop(wid, None)
        self._set_awake_active(any(self.pending_work.values()))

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
                    f"[win {wid}] DRY-RUN: would send 'retry\\r' without changing "
                    f"focus :: {details}"
                )
                return True

            if not self._target_still_matches(wid, sig):
                return True
            ok = self.rc.send_text(wid, "retry\r")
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
                f"[win {wid}] {'SENT' if ok else 'SEND FAILED'} 'retry\\r' "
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

        decision = self._local_continuation_decision(
            text,
            self.extra_continuation_values,
            self.cfg.capture_lines,
        )
        err = None
        if decision is None:
            decision, err = decide(
                self.cfg,
                title,
                tail,
                w.get("workspace", ""),
                w.get("cwd", ""),
                w.get("session_type", "local"),
            )
        if err:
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
