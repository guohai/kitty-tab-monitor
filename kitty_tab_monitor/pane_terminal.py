"""Keyboard decoding, the input line, and wrapped output for the assistant pane."""
from __future__ import annotations

import codecs
import re
import unicodedata

# Kitty's keyboard protocol (flag 1) reports Esc as CSI 27 u, so a lone Esc is never
# confused with the start of an arrow key. Bracketed paste keeps pasted newlines literal.
ENTER_MODES = "\x1b[>1u\x1b[?2004h"
LEAVE_MODES = "\x1b[<u\x1b[?2004l"
DIM, BOLD, NORMAL = "\x1b[2m", "\x1b[1m", "\x1b[22m"

_PASTE_START, _PASTE_END = "\x1b[200~", "\x1b[201~"
_CSI = re.compile(r"\x1b\[([0-?]*)([ -/]*)([@-~])")
_CONTROL_KEYS = {
    "\r": "enter", "\n": "shift+enter", "\t": "tab", "\x7f": "backspace", "\x08": "backspace",
    "\x01": "ctrl+a", "\x03": "ctrl+c", "\x04": "ctrl+d", "\x05": "ctrl+e", "\x0b": "ctrl+k",
    "\x0c": "ctrl+l", "\x15": "ctrl+u", "\x17": "ctrl+w",
}
_FUNCTIONAL = {27: "escape", 13: "enter", 9: "tab", 127: "backspace"}
_TILDE = {"1": "home", "7": "home", "4": "end", "8": "end", "3": "delete",
          "5": "page_up", "6": "page_down"}
_LETTER = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end"}


def cell_width(char: str) -> int:
    if unicodedata.category(char) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def text_width(text: str) -> int:
    return sum(cell_width(char) for char in text)


def printable(text: str) -> str:
    """Drop terminal control characters so model or screen text cannot drive the pane."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    return "".join(c for c in text if c == "\n" or unicodedata.category(c)[0] != "C")


def _modifiers(field: str) -> str:
    try:
        bits = int(field.split(":")[0] or 1) - 1
    except ValueError:
        return ""
    return "".join(name for bit, name in ((4, "ctrl+"), (2, "alt+"), (1, "shift+")) if bits & bit)


class KeyDecoder:
    """Turn raw terminal bytes into ("text" | "paste" | "key", value) events."""

    def __init__(self):
        self._utf8 = codecs.getincrementaldecoder("utf-8")("replace")
        self._buffer = ""
        self._paste = None

    def feed(self, data: bytes) -> list:
        self._buffer += self._utf8.decode(data)
        return self._drain()

    def flush(self) -> list:
        """A lone Esc that no sequence followed is the Esc key (terminals without kitty's protocol)."""
        if self._buffer == "\x1b" and self._paste is None:
            self._buffer = ""
            return [("key", "escape")]
        return []

    def _drain(self) -> list:
        events = []
        text = []

        def flush_text():
            if text:
                events.append(("text", "".join(text)))
                text.clear()

        while self._buffer:
            if self._paste is not None:
                end = self._buffer.find(_PASTE_END)
                if end < 0:
                    self._paste += self._buffer
                    self._buffer = ""
                    break
                events.append(("paste", self._paste + self._buffer[:end]))
                self._paste = None
                self._buffer = self._buffer[end + len(_PASTE_END):]
                continue
            char = self._buffer[0]
            if char != "\x1b":
                self._buffer = self._buffer[1:]
                if char in _CONTROL_KEYS:
                    flush_text()
                    events.append(("key", _CONTROL_KEYS[char]))
                elif unicodedata.category(char)[0] != "C":
                    text.append(char)
                continue
            flush_text()
            if self._buffer.startswith(_PASTE_START):
                self._buffer = self._buffer[len(_PASTE_START):]
                self._paste = ""
                continue
            if len(self._buffer) == 1:
                break  # wait for the rest of the sequence, or flush() decides it is Esc
            if self._buffer[1] == "[":
                match = _CSI.match(self._buffer)
                if match is None:
                    if len(self._buffer) > 32:  # garbage, not a sequence still arriving
                        self._buffer = self._buffer[2:]
                        continue
                    break
                self._buffer = self._buffer[match.end():]
                key = self._csi_key(*match.groups())
                if key:
                    events.append(key)
                continue
            if self._buffer[1] == "O" and len(self._buffer) >= 3:
                name = _LETTER.get(self._buffer[2])
                self._buffer = self._buffer[3:]
                if name:
                    events.append(("key", name))
                continue
            if self._buffer[1] == "O":
                break
            # Legacy Alt+key arrives as Esc followed by the key.
            alt = self._buffer[1]
            self._buffer = self._buffer[2:]
            events.append(("key", "alt+" + ({"\x7f": "backspace"}.get(alt, alt))))
        flush_text()
        return events

    @staticmethod
    def _csi_key(params: str, _intermediate: str, final: str):
        fields = params.split(";")
        if final == "u":
            try:
                code = int(fields[0].split(":")[0])
            except ValueError:
                return None
            mods = _modifiers(fields[1]) if len(fields) > 1 else ""
            if code in _FUNCTIONAL:
                return ("key", mods + _FUNCTIONAL[code])
            if mods in ("", "shift+") and code >= 32:
                return ("text", chr(code))
            return ("key", mods + chr(code).lower())
        if final == "~":
            name = _TILDE.get(fields[0])
            mods = _modifiers(fields[1]) if len(fields) > 1 else ""
            if fields[0] == "13":  # some terminals encode Shift+Enter as CSI 13;2~
                return ("key", mods + "enter")
            return ("key", mods + name) if name else None
        if final in _LETTER:
            mods = _modifiers(fields[1]) if len(fields) > 1 else ""
            return ("key", mods + _LETTER[final])
        return None  # focus reports and anything else the pane does not use


class LineEditor:
    """A small multi-line input: Enter submits, Shift+Enter adds a line, Esc closes."""

    def __init__(self, history: list | None = None):
        self.text = ""
        self.cursor = 0
        self.history = list(history or [])
        self._recall = None
        self._draft = ""

    def handle(self, event) -> str | None:
        kind, value = event
        if kind == "text":
            self._insert(value)
        elif kind == "paste":
            self._insert(printable(value))
        elif value == "escape":
            return "close"
        elif value == "enter":
            return "submit" if self.text.strip() else None
        elif value in ("shift+enter", "alt+enter", "ctrl+enter"):
            self._insert("\n")
        elif value == "ctrl+c":
            if not self.text:
                return "interrupt"
            self.clear()
        elif value == "ctrl+d" and not self.text:
            return "close"
        elif value == "backspace" and self.cursor:
            self.text = self.text[:self.cursor - 1] + self.text[self.cursor:]
            self.cursor -= 1
        elif value in ("delete", "ctrl+d") and self.cursor < len(self.text):
            self.text = self.text[:self.cursor] + self.text[self.cursor + 1:]
        elif value == "left":
            self.cursor = max(0, self.cursor - 1)
        elif value == "right":
            self.cursor = min(len(self.text), self.cursor + 1)
        elif value in ("home", "ctrl+a"):
            self.cursor = self.text.rfind("\n", 0, self.cursor) + 1
        elif value in ("end", "ctrl+e"):
            end = self.text.find("\n", self.cursor)
            self.cursor = len(self.text) if end < 0 else end
        elif value == "ctrl+u":
            start = self.text.rfind("\n", 0, self.cursor) + 1
            self.text = self.text[:start] + self.text[self.cursor:]
            self.cursor = start
        elif value == "ctrl+k":
            end = self.text.find("\n", self.cursor)
            end = len(self.text) if end < 0 else end
            self.text = self.text[:self.cursor] + self.text[end:]
        elif value in ("ctrl+w", "alt+backspace"):
            start = self.cursor
            while start and self.text[start - 1] == " ":
                start -= 1
            while start and self.text[start - 1] not in " \n":
                start -= 1
            self.text = self.text[:start] + self.text[self.cursor:]
            self.cursor = start
        elif value in ("ctrl+left", "alt+left", "alt+b"):
            while self.cursor and self.text[self.cursor - 1] == " ":
                self.cursor -= 1
            while self.cursor and self.text[self.cursor - 1] not in " \n":
                self.cursor -= 1
        elif value in ("ctrl+right", "alt+right", "alt+f"):
            while self.cursor < len(self.text) and self.text[self.cursor] == " ":
                self.cursor += 1
            while self.cursor < len(self.text) and self.text[self.cursor] not in " \n":
                self.cursor += 1
        elif value == "up":
            self._vertical(-1)
        elif value == "down":
            self._vertical(1)
        return None

    def clear(self) -> None:
        self.text = ""
        self.cursor = 0
        self._recall = None

    def submit(self) -> str:
        value = self.text
        if value.strip() and (not self.history or self.history[-1] != value):
            self.history.append(value)
        self.clear()
        return value

    def _insert(self, value: str) -> None:
        self.text = self.text[:self.cursor] + value + self.text[self.cursor:]
        self.cursor += len(value)

    def _vertical(self, step: int) -> None:
        start = self.text.rfind("\n", 0, self.cursor) + 1
        column = self.cursor - start
        if step < 0 and start:
            previous = self.text.rfind("\n", 0, start - 1) + 1
            self.cursor = min(previous + column, start - 1)
        elif step > 0 and "\n" in self.text[self.cursor:]:
            following = self.text.find("\n", self.cursor) + 1
            end = self.text.find("\n", following)
            self.cursor = min(following + column, len(self.text) if end < 0 else end)
        else:
            self._recall_history(step)

    def _recall_history(self, step: int) -> None:
        if not self.history:
            return
        if self._recall is None:
            if step > 0:
                return
            self._draft = self.text
            self._recall = len(self.history)
        self._recall = max(0, self._recall + step)
        if self._recall >= len(self.history):
            self._recall = None
            self.text = self._draft
        else:
            self.text = self.history[self._recall]
        self.cursor = len(self.text)


def layout_input(prefix: str, text: str, cursor: int, width: int) -> tuple:
    """Wrap the input for display; return (rows, cursor_row, cursor_column)."""
    width = max(width, text_width(prefix) + 2)
    indent = " " * text_width(prefix)
    rows = [prefix]
    column = text_width(prefix)
    position = (0, column)
    for index, char in enumerate(text):
        if index == cursor:
            position = (len(rows) - 1, column)
        if char == "\n":
            rows.append(indent)
            column = len(indent)
            continue
        size = cell_width(char)
        if column + size > width:
            rows.append(indent)
            column = len(indent)
            if index == cursor:
                position = (len(rows) - 1, column)
        rows[-1] += char
        column += size
    if cursor >= len(text):
        position = (len(rows) - 1, column)
    if position[1] >= width:
        rows.append(indent)
        position = (len(rows) - 1, len(indent))
    return rows, position[0], position[1]


class WrappedWriter:
    """Word-wrap streamed text at the pane width; wide (CJK) characters may break anywhere.

    Continuation rows start with `indent` spaces; the caller writes the first row's prefix.
    """

    def __init__(self, write, width, indent: int = 0):
        self._write = write
        self._width = width
        self._indent = indent
        self.column = indent
        self._word = ""
        self._spaces = 0

    def write(self, text: str) -> None:
        for char in printable(text):
            if char == "\n":
                self._flush_word()
                self._newline()
            elif char == " ":
                self._flush_word()
                self._spaces += 1
            elif cell_width(char) == 2:
                self._flush_word()
                self._word = char
                self._flush_word()
            else:
                self._word += char

    def finish(self) -> None:
        self._flush_word()
        if self.column > self._indent:
            self._write("\n")
        self.column = self._indent
        self._spaces = 0

    def _newline(self) -> None:
        self._write("\n" + " " * self._indent)
        self.column = self._indent
        self._spaces = 0

    def _flush_word(self) -> None:
        width = max(self._width(), self._indent + 8)
        size = text_width(self._word)
        if not self._word:
            return
        if self.column > self._indent and self.column + self._spaces + size > width:
            self._newline()
        elif self._spaces:
            self._write(" " * self._spaces)
            self.column += self._spaces
        self._spaces = 0
        for char in self._word:
            if self.column + cell_width(char) > width:
                self._newline()
            self._write(char)
            self.column += cell_width(char)
        self._word = ""
