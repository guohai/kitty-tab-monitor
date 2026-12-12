"""The interactive assistant pane that runs beside a kitty window."""
from __future__ import annotations

import argparse
import os
import queue
import select
import shutil
import signal
import subprocess
import sys
import threading
import time

from .assistant import (
    KEY_MISSING, Conversation, ReadOnlyKitty, ask_model, build_messages, history_path, is_pane,
    language_rule, prune_histories, take_inbox,
)
from .config import Config
from .earlier import EarlierContent
from .kitty_rc import KittyRC, iter_windows
from .pane_terminal import (
    BOLD, DIM, ENTER_MODES, LEAVE_MODES, NORMAL, KeyDecoder, LineEditor, WrappedWriter,
    layout_input, text_width,
)
from .shell_help import (
    ModelHelpError, _manual_round, _remember, _remembered, _substantial_output, explain, shell_context,
)

_ROOT_CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json")
_PROMPT = "› "
_PLACEHOLDER = "Ask about this window · /help"
_IDLE_POLL = 0.25
_BUSY_POLL = 0.03
_TARGET_CHECK = 2.0
_MORE_STEP = 200
_HELP = (
    "Enter sends · Shift+Enter adds a line · Esc closes · Ctrl+C stops an answer\n"
    "/more [question]  add earlier output from the window (repeat for more)\n"
    "/lang <language>  always answer in that language; /lang auto follows yours\n"
    "/clear            forget this window's conversation"
)
_SUMMARY_REQUEST = (
    "Explain what matters in this window right now: the task or command, its results, errors "
    "and their causes, and anything waiting for the user. Keep it short when little matters and "
    "say a little more when more is important. Leave out minor details."
)
_MORE_REQUEST = "Using the earlier output too, add anything important that changes or extends your last answer."


class AssistantPane:
    def __init__(self, cfg, kitty: ReadOnlyKitty, target: int, *, out=None, earlier=None):
        self.cfg = cfg
        self.kitty = kitty
        self.target = target
        self.out = out or sys.stdout
        self.earlier_source = earlier or EarlierContent(kitty)
        self.conversation = Conversation.load(history_path(kitty.socket, target))
        self.editor = LineEditor(self.conversation.inputs)
        self.writer = WrappedWriter(self._write, self._width)
        self.events = queue.Queue()
        self.busy = None              # generation number of the answer being streamed
        self.generation = 0
        self.started_output = False
        self.earlier = ""
        self.more_lines = 0
        self.input_shown = False
        self.input_row = 0
        self.closed = False

    # --- terminal output -------------------------------------------------
    def _write(self, text: str) -> None:
        self.out.write(text)

    def _width(self) -> int:
        return shutil.get_terminal_size((80, 24)).columns

    def _flush(self) -> None:
        self.out.flush()

    def hide_input(self) -> None:
        if self.input_shown:
            if self.input_row:
                self._write(f"\x1b[{self.input_row}A")
            self._write("\r\x1b[J")
            self.input_shown = False

    def show_input(self) -> None:
        if self.input_shown or self.busy is not None or self.closed:
            return
        width = self._width()
        rows, row, column = layout_input(_PROMPT, self.editor.text, self.editor.cursor, width)
        if not self.editor.text:
            room = width - text_width(_PROMPT) - 1
            rows[0] += DIM + _PLACEHOLDER[:max(0, room)] + NORMAL
        self._write("\n".join(rows))
        up = len(rows) - 1 - row
        if up:
            self._write(f"\x1b[{up}A")
        self._write("\r" + (f"\x1b[{column}C" if column else ""))
        self.input_row = row
        self.input_shown = True

    def _wrapped(self, text: str, indent: int = 0) -> None:
        writer = WrappedWriter(self._write, self._width, indent)
        writer.write(text)
        writer.finish()

    def note(self, text: str) -> None:
        self.hide_input()
        self._write(DIM)
        self._wrapped(text)
        self._write(NORMAL)

    def show_answer(self, text: str) -> None:
        self.hide_input()
        self.writer.write(text)
        self.writer.finish()
        self._write("\n")

    def show_question(self, text: str) -> None:
        self.hide_input()
        self._write("\n" + BOLD + _PROMPT + NORMAL)
        self._wrapped(text, indent=text_width(_PROMPT))
        self._write("\n")

    # --- startup -----------------------------------------------------------
    def start(self) -> None:
        window = self.window()
        title = (window or {}).get("window_title") or f"window {self.target}"
        self.note(f"Assistant for {title}\n{_HELP.splitlines()[0]} · /help")
        self.replay()
        if not self.cfg.assistant_api_key:
            self.note("\n" + KEY_MISSING)
        self.check_inbox()

    def replay(self) -> None:
        for message in self.conversation.messages:
            kind = message.get("kind")
            if kind == "context":
                first = message["content"].splitlines()[1:2]
                self.note("\n" + (first[0] if first else "Command"))
            elif kind == "question":
                self.show_question(message["content"])
            elif message.get("role") == "assistant":
                self.show_answer(message["content"])

    # --- target window -------------------------------------------------------
    def window(self) -> dict | None:
        try:
            windows = iter_windows(self.kitty.ls())
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            return None
        return next((w for w in windows if w["window_id"] == self.target), None)

    def target_closed(self) -> bool:
        """True only when kitty answered and the window is gone; a failed read proves nothing."""
        try:
            windows = list(iter_windows(self.kitty.ls()))
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            return False
        return not any(w["window_id"] == self.target for w in windows)

    def screen(self) -> str:
        try:
            return self.kitty.get_text(self.target)
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            return ""

    # --- inbox: work handed over by the monitor or the shortcut --------------
    def check_inbox(self) -> None:
        if self.busy is not None:
            return
        for entry in take_inbox(self.kitty.socket, self.target):
            if entry.get("type") == "explanation":
                self.receive_explanation(entry)
            elif entry.get("type") == "explain":
                self.explain_target()
            if self.busy is not None:
                break

    def receive_explanation(self, entry: dict) -> None:
        identity = str(entry.get("identity") or "")
        if identity and identity in self.conversation.explained:
            return
        context = str(entry.get("context") or "")
        answer = str(entry.get("answer") or "")
        first = context.splitlines()[1:2]
        self.note("\n" + (first[0] if first else "Command failed"))
        self.show_answer(answer)
        if context and answer:
            self.conversation.add("user", "context", context)
            self.conversation.add("assistant", "answer", answer)
        if identity:
            self.conversation.explained.append(identity)
        self.conversation.save()

    def explain_target(self) -> None:
        window = self.window()
        if window is None:
            self.note("The window is no longer open.")
            return
        try:
            command = _manual_round(self.kitty, window)
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            command = None
        if command is None:
            if not any(m.get("role") == "assistant" for m in self.conversation.messages):
                self.ask(_SUMMARY_REQUEST, shown=False)
            return
        identity = command.identity + ("-detailed" if _substantial_output(command) else "")
        if identity in self.conversation.explained:
            return
        context = shell_context(command)
        self.note(f"\n$ {command.command}")
        cached = _remembered(self.kitty, self.target, identity)
        if cached:
            self.show_answer(cached)
            self._record_explanation(identity, context, cached)
            return
        if not self.cfg.assistant_api_key:
            self.note(KEY_MISSING)
            return
        rule = language_rule(self.conversation)

        def work(emit):
            try:
                answer = explain(self.cfg, command, automatic=False, language=rule, on_text=emit)
            except ModelHelpError as error:
                return None, str(error)
            return answer, None

        def done(answer, streamed):
            if answer:
                self._record_explanation(identity, context, answer)
                try:
                    _remember(self.kitty, self.target, identity, answer)
                except OSError:
                    pass

        self.run_request(work, done)

    def _record_explanation(self, identity: str, context: str, answer: str) -> None:
        self.conversation.add("user", "context", context)
        self.conversation.add("assistant", "answer", answer)
        self.conversation.explained.append(identity)
        self.conversation.save()

    # --- questions -------------------------------------------------------------
    def submit(self, text: str) -> None:
        self.conversation.inputs = self.editor.history
        stripped = text.strip()
        word, _, rest = stripped.partition(" ")
        if word == "/help":
            self.show_question(stripped)
            self.note(_HELP)
        elif word == "/lang":
            self.show_question(stripped)
            value = rest.strip()
            self.conversation.language = "" if value.lower() in ("", "auto") else value
            self.note(f"Answers will use {self.conversation.language}." if self.conversation.language
                      else "Answers will follow the language you write in.")
            self.conversation.save()
        elif word == "/clear":
            self.show_question(stripped)
            self.conversation.messages.clear()
            self.conversation.explained.clear()
            self.earlier, self.more_lines = "", 0
            self.conversation.save()
            self.note("Forgot this window's conversation.")
        elif word == "/more":
            self.show_question(stripped)
            self.more(rest.strip())
        else:
            self.show_question(text)
            self.ask(text)

    def more(self, question: str) -> None:
        window = self.window()
        if window is None:
            self.note("The window is no longer open.")
            return
        self.more_lines += _MORE_STEP
        self.note("Reading earlier output…")
        self._flush()
        text, source = self.earlier_source.fetch(window, self.screen(), self.more_lines)
        if not text or text == self.earlier:
            self.more_lines -= _MORE_STEP
            reason = source if not text else f"{source} has nothing earlier"
            self.note(f"No earlier output added: {reason}. Scroll that window to show it, then ask again.")
            return
        self.earlier = text
        self.note(f"Added {len(text.splitlines())} earlier lines from {source}.")
        if question:
            self.ask(question)
        elif self.conversation.messages:
            self.ask(_MORE_REQUEST, shown=False)
        else:
            self.ask(_SUMMARY_REQUEST, shown=False)

    def ask(self, question: str, *, shown: bool = True) -> None:
        if not self.cfg.assistant_api_key:
            self.note(KEY_MISSING)
            return
        window = self.window()
        if window is None:
            self.note("The window is no longer open.")
            return
        screen = self.screen()
        messages = build_messages(self.conversation, question=question, window=window,
                                  screen=screen, earlier=self.earlier)

        def work(emit):
            return ask_model(self.cfg, messages, on_text=emit)

        def done(answer, streamed):
            if answer:
                self.conversation.add("user", "question" if shown else "request", question)
                self.conversation.add("assistant", "answer", answer)
                self.conversation.save()

        self.run_request(work, done)

    # --- one streamed model request at a time ------------------------------
    def run_request(self, work, done) -> None:
        self.generation += 1
        generation = self.generation
        self.busy = generation
        self.started_output = False
        self.hide_input()
        self._write(DIM + "…" + NORMAL)
        self._flush()

        def emit(piece):
            self.events.put((generation, "text", piece))

        def target():
            try:
                answer, error = work(emit)
            except Exception as failure:  # noqa: BLE001 - a broken provider must not kill the pane
                answer, error = None, f"request failed: {type(failure).__name__}"
            self.events.put((generation, "done", (answer, error, done)))

        threading.Thread(target=target, daemon=True).start()

    def drain_events(self) -> None:
        while True:
            try:
                generation, kind, value = self.events.get_nowait()
            except queue.Empty:
                return
            if generation != self.busy:
                continue  # an answer the user stopped
            if kind == "text":
                if not self.started_output:
                    self._write("\r\x1b[K")
                    self.started_output = True
                self.writer.write(value)
                continue
            answer, error, done = value
            if not self.started_output:
                self._write("\r\x1b[K")
                if answer:
                    self.writer.write(answer)
            self.writer.finish()
            self._write("\n")
            if error:
                self.note(_friendly_error(error, shared=self.cfg.assistant_shared))
            elif not answer:
                self.note("The model returned an empty answer. Try again.")
            self.busy = None
            done(answer, self.started_output)

    def stop_answer(self) -> None:
        if self.busy is None:
            return
        self.busy = None
        if not self.started_output:
            self._write("\r\x1b[K")
        self.writer.finish()
        self.note("Stopped.")

    # --- keys --------------------------------------------------------------------
    def handle(self, event) -> None:
        action = self.editor.handle(event)
        if action == "close":
            self.closed = True
        elif action == "interrupt":
            self.stop_answer()
        elif action == "submit":
            if self.busy is not None:
                return  # Enter while an answer streams keeps the draft for later
            self.submit(self.editor.submit())


def _friendly_error(error: str, *, shared: bool = False) -> str:
    key, url = ("KTM_API_KEY", "KTM_BASE_URL") if shared else ("KTM_ASSISTANT_API_KEY", "KTM_ASSISTANT_BASE_URL")
    if error.startswith(("HTTP 401", "HTTP 403")):
        return f"The assistant key was rejected. Check {key} in .env."
    if error.startswith("HTTP 404"):
        return f"The assistant model or address was not found. Check KTM_ASSISTANT_MODEL and {url}."
    if error.startswith("HTTP "):
        return f"The model request failed ({error.split(':', 1)[0]})."
    if error.startswith("request failed: "):
        return "The model request failed: " + error[len("request failed: "):]
    if error.startswith("request "):
        return "The model " + error  # e.g. request timed out after 180s
    if error.startswith("stream error: "):
        return "The model reported an error: " + error[len("stream error: "):]
    return error  # already a display-safe sentence


def _own_tab(rc: KittyRC, own_window: int | None) -> int | None:
    try:
        windows = iter_windows(rc.ls())
        return next((w["tab_id"] for w in windows if w["window_id"] == own_window), None)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        return None


def _restore_layout(rc: KittyRC, own_window: int | None, tab_id: int | None, layout: str) -> None:
    """Switch the tab back from splits once this pane's window has closed.

    When kitty closes the pane itself, the window may already be gone from `ls`, so the
    tab is recorded at startup.
    """
    if not layout or tab_id is None:
        return
    try:
        windows = [w for w in iter_windows(rc.ls()) if w["tab_id"] == tab_id]
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        return
    if not windows or windows[0].get("tab_layout") != "splits":
        return
    if any(is_pane(w) and w["window_id"] != own_window for w in windows):
        return  # another pane in this tab still needs the split
    command = rc._cmd(["goto-layout", "--match", f"id:{tab_id}", layout])
    env = {**os.environ, "KITTY_RC_PASSWORD": rc.password} if rc.password else None
    # Run after this window closes, so the agent is resized once rather than twice.
    subprocess.Popen(["sh", "-c", 'sleep 0.3; exec "$@"', "sh", *command],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, env=env)


def run(pane: AssistantPane, fd: int) -> None:
    import termios

    saved = termios.tcgetattr(fd)
    mode = termios.tcgetattr(fd)
    mode[0] &= ~(termios.IXON | termios.ICRNL)
    mode[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG | termios.IEXTEN)
    mode[6][termios.VMIN], mode[6][termios.VTIME] = 1, 0
    resized = []
    signal.signal(signal.SIGWINCH, lambda *_: resized.append(True))
    decoder = KeyDecoder()
    try:
        termios.tcsetattr(fd, termios.TCSANOW, mode)
        pane._write(ENTER_MODES)
        pane.start()
        last_check = time.monotonic()
        while not pane.closed:
            pane.show_input()
            pane._flush()
            ready = select.select([fd], [], [], _BUSY_POLL if pane.busy is not None else _IDLE_POLL)[0]
            if ready:
                data = os.read(fd, 4096)
                if not data:
                    break
                events = decoder.feed(data)
            else:
                events = decoder.flush()
            changed = bool(events)
            for event in events:
                pane.handle(event)
                if pane.closed:
                    break
            pane.drain_events()
            if resized:
                resized.clear()
                changed = True
            if pane.busy is None and not pane.closed:
                pane.check_inbox()
            now = time.monotonic()
            if now - last_check >= _TARGET_CHECK and pane.busy is None:
                last_check = now
                if pane.target_closed():
                    break
            if changed and pane.input_shown:
                pane.hide_input()
    finally:
        # kitty's hangup can follow the closed-pty read; it must not cut the save short.
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        pane.closed = True
        # Save before touching the terminal: when kitty closed the window, writes fail.
        pane.conversation.inputs = pane.editor.history
        try:
            pane.conversation.save()
        except OSError:
            pass
        try:
            pane.hide_input()
            pane._write(LEAVE_MODES)
            pane._flush()
            termios.tcsetattr(fd, termios.TCSANOW, saved)
        except (OSError, termios.error):
            pass


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=int, required=True)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--kitty-bin", default="kitty")
    parser.add_argument("--config", default=_ROOT_CONFIG)
    parser.add_argument("--restore-layout", default="")
    args = parser.parse_args(argv)

    cfg = Config.load(args.config)
    rc = KittyRC(args.socket, kitty_bin=args.kitty_bin, password=cfg.kitty_rc_password)
    kitty = ReadOnlyKitty(KittyRC(args.socket, kitty_bin=args.kitty_bin, password=cfg.kitty_rc_password))
    own_window = os.environ.get("KITTY_WINDOW_ID", "")
    own_window = int(own_window) if own_window.isdigit() else None

    def leave(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGHUP, leave)
    signal.signal(signal.SIGTERM, leave)
    own_tab = _own_tab(rc, own_window) if args.restore_layout else None
    prune_histories(args.socket)
    try:
        pane = AssistantPane(cfg, kitty, args.target)
        run(pane, sys.stdin.fileno())
    finally:
        _restore_layout(rc, own_window, own_tab, args.restore_layout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
