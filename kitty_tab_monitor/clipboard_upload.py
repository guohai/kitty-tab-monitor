"""Upload copied files or a clipboard image into one kitty agent window."""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .detector import looks_like_password, signature
from .kitty_rc import KittyRC, iter_windows, is_remote_session
from .lightbox import show_preview

REMOTE_ROOT = "/tmp/ktm_coding_agent"
_PNG_HEADER = b"\x89PNG\r\n\x1a\n"
_HOST = re.compile(r"^(?:[\w.-]+@)?[\w.:[\]-]+$", re.ASCII)
_PROMPT = re.compile(r"^[ \t]*[>\u276f\u203a\u25b6\u2794\u27a4][ \t]*(.*)$")
_OPTION = re.compile(r"^\(?\d+[.)]\s+")
_RULE_LINE = re.compile(r"^[ \t]*\u2500{8,}[ \t]*$")
_IMAGE_TOKEN = re.compile(r"\[Image #(\d+)\]")
_ATTACH_SECONDS = 6.0
_ATTACH_POLL_SECONDS = 0.2
_INPUT_FOOTER = re.compile(
    r"(?i)^[ \t]*(?:"
    r"[\u2500\u2501\u2550\u254c\u254d-]{3,}\s*$|"
    r"\?\s+for shortcuts\b|"
    r"(?:auto mode|manual mode|plan mode|accept edits)\s+on\b|"
    r"\[(?:[^\]\r\n]+\]\s*\d+:\S|"
    r"[^\]\r\n]+_\d+:\S+(?:\s+\d+:\S+)+)"
    r")"
)
_ELAPSED = r"\d+[dhms](?:[ \t]*\d+[dhms])*"
_WORKING_STATUS = re.compile(
    r"(?i)^\s*(?:[\u2022\u25cf]\s+)?(?P<label>Working|Thinking)"
    r"(?:\u2026|\.\.\.)?\s+\((?:" + _ELAPSED + r")"
    r"(?:\s*[\u00b7\u2022]\s*esc to interrupt)?\)\s*$"
)
_CLAUDE_WORKING_STATUS = re.compile(
    r"(?i)^\s*[\u25d0\u25d1\u25d2\u25d3\u2722\u2733\u2736\u273b\u273d*]\s+"
    r"(?P<label>[^()]+?)(?:\u2026|\.\.\.)\s+\((?:" + _ELAPSED + r")"
    r"(?P<detail>\s*\u00b7\s*[^()\r\n]+)?\)\s*$"
)
_THINKING_ELAPSED = re.compile(r"(?i)(\b(?:thought|thinking) for )" + _ELAPSED + r"\b")
_TMUX_WORKING_TITLE_SPINNER = re.compile(
    r'(?i)(?<=")[\u2800-\u28ff](?=[ \t]+[^"\r\n]*\bworking\s*\|)'
)
_SSH_VALUE_FLAGS = "pliFJo"
_SSH_OPTIONS = {
    "hostname", "user", "port", "identityfile", "identitiesonly",
    "certificatefile", "proxyjump", "proxycommand", "identityagent",
    "controlmaster", "controlpath", "controlpersist",
}
_CLIPBOARD_FILES_SCRIPT = r"""
ObjC.import('AppKit');
ObjC.import('Foundation');
function run() {
    var pasteboard = $.NSPasteboard.generalPasteboard;
    if (!pasteboard || pasteboard.isNil()) throw new Error('macOS clipboard is unavailable');
    var items = pasteboard.pasteboardItems;
    var urls = [];
    if (items && !items.isNil()) {
        for (var i = 0; i < items.count; i++) {
            var value = items.objectAtIndex(i).stringForType('public.file-url');
            if (!value || value.isNil()) continue;
            var url = ObjC.unwrap(value);
            // Finder can put a volume/file ID on the clipboard instead of a path.
            if (/^file:\/\/(?:localhost)?\/\.file\/id=[0-9.]+\/?$/i.test(url)) {
                var reference = $.NSURL.URLWithString(value);
                var resolved = reference && !reference.isNil() ? reference.filePathURL : null;
                if (!resolved || resolved.isNil() || resolved.isFileReferenceURL) {
                    throw new Error('A copied file could not be located. Copy it again in Finder.');
                }
                url = ObjC.unwrap(resolved.absoluteString);
            }
            urls.push(url);
        }
    }
    if (!urls.length) {
        var files = pasteboard.propertyListForType('NSFilenamesPboardType');
        if (files && !files.isNil()) {
            for (var j = 0; j < files.count; j++) {
                urls.push(ObjC.unwrap($.NSURL.fileURLWithPath(
                    files.objectAtIndex(j)).absoluteString));
            }
        }
    }
    return JSON.stringify(urls);
}
"""


@dataclass(frozen=True)
class Destination:
    host: str
    options: tuple = ()


class PartialUploadError(RuntimeError):
    def __init__(self, error: Exception, paths: list):
        super().__init__(f"Upload stopped: {error}. Already uploaded: " + ", ".join(paths))
        self.paths = paths


def _checked_host(host: str) -> str:
    if not _HOST.fullmatch(host) or host.startswith("-"):
        raise ValueError("invalid SSH destination; use an SSH config alias")
    return host


def _ssh_destination(arguments: list) -> Destination:
    options = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        index += 1
        if argument == "--":
            break
        if not argument.startswith("-"):
            return Destination(_checked_host(argument), tuple(options))
        if argument == "-":
            raise ValueError("missing SSH destination")
        flag = argument[1:2]
        if flag in _SSH_VALUE_FLAGS:
            value = argument[2:]
            if not value:
                if index >= len(arguments):
                    raise ValueError("incomplete SSH option")
                value = arguments[index]
                index += 1
            if flag != "o" or re.split(r"[=\s]", value, 1)[0].lower() in _SSH_OPTIONS:
                options.extend(["-" + flag, value])
        elif flag in "bBcDEeILmORSWw":
            # Consume options with arguments even when they do not affect upload routing.
            if len(argument) == 2:
                index += 1
        elif flag not in "1246ACfGgKkMNnqsTtVvXxYy":
            raise ValueError("unrecognized SSH option; set ktm_ssh_host explicitly")
    if index < len(arguments):
        return Destination(_checked_host(arguments[index]), tuple(options))
    raise ValueError("missing SSH destination")


def _mosh_destination(arguments: list) -> Destination:
    options = ()
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        index += 1
        if argument == "--":
            if index < len(arguments):
                return Destination(_checked_host(arguments[index]), options)
            break
        if not argument.startswith("-"):
            return Destination(_checked_host(argument), options)
        name, separator, value = argument.partition("=")
        if name in ("-p", "--port", "--ssh", "--server", "--predict", "--family"):
            if not separator:
                if index >= len(arguments):
                    raise ValueError("incomplete mosh option")
                value = arguments[index]
                index += 1
            if name == "--ssh":
                ssh_command = shlex.split(value)
                if not ssh_command or Path(ssh_command[0]).name != "ssh":
                    raise ValueError("set ktm_ssh_host for this mosh SSH command")
                parsed = _ssh_destination(ssh_command[1:] + ["ktm-upload-target"])
                if parsed.host != "ktm-upload-target":
                    raise ValueError("set ktm_ssh_host for this mosh SSH command")
                options = parsed.options
        elif argument.startswith("-p") and len(argument) > 2:
            continue
        elif name not in ("-4", "-6", "-a", "-n", "--no-init", "--predict-overwrite"):
            raise ValueError("unrecognized mosh option; set ktm_ssh_host explicitly")
    raise ValueError("missing mosh destination")


def resolve_destination(window: dict) -> Destination | None:
    variables = window.get("user_vars") or {}
    if variables.get("ktm_ssh_host"):
        options = []
        if variables.get("ktm_ssh_port"):
            port = str(variables["ktm_ssh_port"])
            if not port.isdigit() or not 1 <= int(port) <= 65535:
                raise ValueError("invalid ktm_ssh_port")
            options.extend(["-p", port])
        return Destination(_checked_host(variables["ktm_ssh_host"]), tuple(options))

    destinations = []
    for process in window.get("foreground_processes") or []:
        arguments = process.get("cmdline") or []
        if isinstance(arguments, str):
            arguments = shlex.split(arguments)
        if not arguments:
            continue
        program = Path(arguments[0]).name.lstrip("-")
        if program == "ssh":
            destinations.append(_ssh_destination(arguments[1:]))
        elif program == "mosh-client":
            for argument in arguments[1:]:
                match = re.fullmatch(r"-#\s+(.+?)\s*\|", argument)
                if match:
                    destinations.append(Destination(_checked_host(match.group(1).strip())))
                    break
        elif program == "mosh":
            destinations.append(_mosh_destination(arguments[1:]))
    unique = set(destinations)
    if len(unique) == 1:
        return unique.pop()
    if unique or is_remote_session(window):
        raise ValueError("cannot identify SSH target; set kitty user variable ktm_ssh_host")
    return None


def find_window(rc: KittyRC, window_id: int) -> dict:
    for window in iter_windows(rc.ls()):
        if window["window_id"] == window_id:
            return window
    raise ValueError(f"kitty window {window_id} no longer exists")


def _connection_identity(window: dict) -> frozenset:
    processes = []
    for process in window.get("foreground_processes") or []:
        arguments = process.get("cmdline") or []
        if isinstance(arguments, str):
            arguments = shlex.split(arguments)
        processes.append((process.get("pid"), tuple(arguments)))
    # Cwd and enumeration order are bookkeeping, not a new terminal session.
    return frozenset(processes)


def _input_frame_identity(line: str, footer: bool = False) -> str:
    if _INPUT_FOOTER.match(line) and line.lstrip().startswith("["):
        # Keep tmux session/window labels, including the active-window marker.
        line = _TMUX_WORKING_TITLE_SPINNER.sub("<spinner>", line)
        return re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", "<clock>", line)
    activity = _WORKING_STATUS.fullmatch(line)
    if activity:
        return "<activity> " + activity.group("label").strip()
    activity = _CLAUDE_WORKING_STATUS.fullmatch(line)
    if activity:
        detail = _THINKING_ELAPSED.sub(r"\1<elapsed>", activity.group("detail") or "")
        return signature("<activity> " + activity.group("label").strip() + detail, 1)
    if footer:
        line = re.sub(r"(?i)\b\d+(?:\.\d+)?%\s+context\s+(?:left|used)\b",
                      "<context>", line)
    return signature(line, 1)


def input_identity(text: str, cursor: tuple | None) -> tuple:
    if cursor is None:
        raise ValueError("kitty did not report the input cursor")
    row, column = cursor
    physical = text.splitlines(keepends=True)
    lines = [line.rstrip("\r\n") for line in physical]
    if not 1 <= row <= len(lines) or column < 1:
        raise ValueError("cannot identify the agent input line")
    wraps = {index for index, line in enumerate(physical)
             if line.endswith("\r")}
    prompts = [(index, match) for index, line in enumerate(lines)
               if (match := _PROMPT.match(line)) is not None]
    footers = {index for index, line in enumerate(lines) if _INPUT_FOOTER.match(line)}
    # Codex's model/status line precedes its shortcuts footer in one compact block.
    for index in tuple(footers):
        if lines[index].lstrip().startswith("?"):
            while index > 0 and lines[index - 1].strip() and not _PROMPT.match(lines[index - 1]):
                index -= 1
            footers.add(index)
    for start, match in prompts:
        if start > row - 1 or _OPTION.match(match.group(1)) or looks_like_password(lines[start]):
            continue
        indent = len(lines[start]) - len(lines[start].lstrip(" \t"))
        end = start + 1
        while end < len(lines):
            if end - 1 in wraps:
                end += 1
                continue
            if end in footers or looks_like_password(lines[end]):
                break
            if lines[end].strip() and not lines[end].startswith(" " * (indent + 2)):
                break
            end += 1
        if not start <= row - 1 < end:
            continue
        if any(index >= end for index, _match in prompts):
            continue  # A newer input supersedes transcript prompts.
        if row - 1 == start and column - 1 <= indent:
            continue
        # Normalize only the surrounding UI; never normalize the user's draft.
        # Soft-wrap markers authorize unindented wrapped rows, not arbitrary output.
        frame = []
        if start:
            before = start - 1
            # A longer activity timer can wrap onto another physical row.
            while before > 0 and before - 1 in wraps:
                before -= 1
            frame.append(_input_frame_identity("".join(lines[before:start])))
        frame.extend(lines[start:end])
        if end < len(lines):
            frame.append(_input_frame_identity(lines[end], footer=end in footers))
        return (tuple(frame), row - 1 - start, column)
    raise ValueError("focus the agent's text input, then try the shortcut again")


def claude_input_box(text: str, cursor: tuple | None) -> bool:
    """Whether the cursor is in Claude Code's input: a `❯` row under a rule, closed by another rule."""
    if cursor is None:
        return False
    lines = [line.rstrip("\r\n") for line in text.splitlines(keepends=True)]
    row = cursor[0] - 1
    if not 0 <= row < len(lines):
        return False
    top = next((i for i in range(row - 1, -1, -1) if _RULE_LINE.match(lines[i])), None)
    bottom = next((i for i in range(row + 1, len(lines)) if _RULE_LINE.match(lines[i])), None)
    if top is None or bottom is None:
        return False
    prompt = _PROMPT.match(lines[top + 1])
    return (prompt is not None and lines[top + 1].lstrip().startswith("\u276f")
            and not _OPTION.match(prompt.group(1)))


def _latest_image(text: str) -> int:
    return max((int(number) for number in _IMAGE_TOKEN.findall(text)), default=0)


def attach_clipboard_image(rc: KittyRC, window_id: int, text: str) -> bool:
    """Have local Claude Code attach the clipboard image itself; confirm a new image appeared.

    Claude Code also attaches the macOS clipboard image on every paste, so pasting the
    uploaded path would add the same picture twice. Its own Ctrl+V adds it once.
    """
    latest = _latest_image(text)
    if not rc.send_key(window_id, "ctrl+v"):
        return False
    deadline = time.monotonic() + _ATTACH_SECONDS
    while time.monotonic() < deadline:
        time.sleep(_ATTACH_POLL_SECONDS)
        current, _cursor = rc.get_text_with_cursor(
            window_id, preserve_wrapped_lines=True, preserve_wrap_markers=True)
        if _latest_image(current) > latest:
            return True
    return False


def _run(command: list, **kwargs):
    result = subprocess.run(command, capture_output=True, **kwargs)
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(detail or f"{Path(command[0]).name} exited {result.returncode}")
    return result.stdout


def clipboard_files() -> list:
    """Read file references, never ordinary clipboard text or image previews."""
    if sys.platform != "darwin":
        return []
    output = _run(["/usr/bin/osascript", "-l", "JavaScript", "-e",
                   _CLIPBOARD_FILES_SCRIPT], timeout=15)
    try:
        urls = json.loads(output)
    except (ValueError, UnicodeError) as error:
        raise ValueError("could not read copied files from the macOS clipboard") from error
    if not isinstance(urls, list) or any(not isinstance(url, str) for url in urls):
        raise ValueError("invalid clipboard file references")
    paths = []
    for url in urls:
        parts = urlsplit(url)
        if (parts.scheme != "file" or parts.netloc not in ("", "localhost")
                or parts.query or parts.fragment):
            raise ValueError("clipboard contains a non-local file reference")
        path = Path(unquote(parts.path, errors="strict"))
        if not path.is_absolute():
            raise ValueError("clipboard file reference is not an absolute path")
        if path.parts[1:2] == (".file",):
            raise ValueError("a copied file could not be located; copy it again in Finder")
        if path not in paths:
            paths.append(path)
    return paths


def _checked_filename(filename: str) -> str:
    if (not filename or filename in (".", "..") or "/" in filename
            or any(ord(character) < 32 or 127 <= ord(character) < 160 for character in filename)):
        raise ValueError("file names must not contain path separators or control characters")
    return filename


def _check_source(source: Path) -> None:
    _checked_filename(source.name)
    if not stat.S_ISREG(source.stat().st_mode):
        raise ValueError(f"not a regular file: {source}; zip folders before copying them")


def capture_png(output: Path, clip2png: str) -> None:
    _run([clip2png, str(output)], timeout=15)
    with output.open("rb") as image:
        if image.read(8) != _PNG_HEADER:
            raise ValueError("clipboard capture did not produce a PNG image")
    output.chmod(0o600)


def remote_upload_command(size: int, filename: str = "snapshot.png",
                          prefix: str = "image-") -> str:
    filename = _checked_filename(filename)
    if prefix not in ("image-", "file-") or not isinstance(size, int) or size < 0:
        raise ValueError("invalid upload layout or file size")
    # Quote user filenames as data. The exclusive private directory prevents
    # existing files/symlinks from becoming upload destinations.
    return (
        "set -eu; umask 077; "
        f"root={shlex.quote(REMOTE_ROOT)}; "
        "if [ -L \"$root\" ]; then echo 'Upload root is a symlink' >&2; exit 1; fi; "
        "mkdir -p \"$root\"; "
        "[ -O \"$root\" ] || { echo 'Upload root belongs to another user' >&2; exit 1; }; "
        "chmod 700 \"$root\"; "
        f"name={shlex.quote(filename)}; "
        f"dir=$(mktemp -d \"$root/{prefix}XXXXXXXXXX\"); "
        "part=$(mktemp \"$dir/.part-XXXXXXXXXX\"); "
        "cat > \"$part\"; "
        f"[ \"$(wc -c < \"$part\" | tr -d ' ')\" = {size} ]; "
        "mv \"$part\" \"$dir/$name\"; "
        "printf '%s\\n' \"$dir/$name\""
    )


def upload_file(source: Path, destination: Destination, ssh: str = "ssh",
                filename: str | None = None, prefix: str = "file-") -> str:
    _check_source(source)
    filename = _checked_filename(filename if filename is not None else source.name)
    with source.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        output = _run([
            ssh, "-T", *destination.options,
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3",
            "--", destination.host, remote_upload_command(size, filename, prefix),
        ], stdin=stream, timeout=300)
    # Login banners may precede stdout; require the last line to be our exact
    # generated file layout before allowing it into an agent input.
    lines = output.decode().split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    path = lines[-1] if lines else ""
    expected = re.escape(REMOTE_ROOT + "/" + prefix) + r"[A-Za-z0-9]+/" + re.escape(filename)
    if not re.fullmatch(expected, path):
        raise RuntimeError("SSH upload did not return the expected file path")
    return path


def upload_png(image: Path, destination: Destination, ssh: str = "ssh") -> str:
    return upload_file(image, destination, ssh, "snapshot.png", "image-")


def _save_local(source: Path, prefix: str) -> str:
    _check_source(source)
    root = Path(REMOTE_ROOT)
    if root.is_symlink():
        raise ValueError("upload root is a symlink")
    root.mkdir(mode=0o700, exist_ok=True)
    if root.stat().st_uid != os.getuid():
        raise ValueError("upload root belongs to another user")
    root.chmod(0o700)
    directory = Path(tempfile.mkdtemp(prefix=prefix, dir=str(root)))
    part = directory / ".part"
    shutil.copyfile(str(source), str(part))
    part.chmod(0o600)
    target = directory / source.name
    part.replace(target)
    return str(target)


def upload_to_window(rc: KittyRC, window_id: int, clip2png: str,
                     source: Path | list | None = None, paste: bool = True,
                     ssh: str = "ssh", host: str = "", *, preview: bool = False) -> dict:
    window = find_window(rc, window_id)
    destination = Destination(_checked_host(host)) if host else resolve_destination(window)
    connection = _connection_identity(window)
    initial_input = input_identity(*rc.get_text_with_cursor(
        window_id, preserve_wrapped_lines=True, preserve_wrap_markers=True)) if paste else None
    paths = []
    with tempfile.TemporaryDirectory(prefix="ktm-clipboard-") as temporary:
        if source is None:
            files = clipboard_files()
        else:
            files = [source] if isinstance(source, Path) else list(source)
            if not files:
                raise ValueError("no files selected")
        copied_files = bool(files)
        if not copied_files:
            image = Path(temporary) / "snapshot.png"
            capture_png(image, clip2png)
            files = [image]
        for file in files:
            _check_source(file)
        try:
            for file in files:
                if destination is None:
                    path = _save_local(file, "file-" if copied_files else "image-")
                elif copied_files:
                    path = upload_file(file, destination, ssh)
                else:
                    path = upload_png(file, destination, ssh)
                paths.append(path)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            if paths:
                raise PartialUploadError(error, paths) from error
            raise

        result = {"window_id": window_id, "host": destination.host if destination else "local",
                  "path": paths[0], "paths": paths, "pasted": False}
        if not paste:
            return result
        try:
            current = find_window(rc, window_id)
            current_destination = Destination(_checked_host(host)) if host else resolve_destination(current)
            if current_destination != destination:
                raise ValueError("target connection changed during upload (SSH destination)")
            if _connection_identity(current) != connection:
                raise ValueError("target connection changed during upload (foreground session)")
            screen = rc.get_text_with_cursor(
                window_id, preserve_wrapped_lines=True, preserve_wrap_markers=True)
            if input_identity(*screen) != initial_input:
                raise ValueError("agent draft, cursor, or input context changed during upload")
            if (destination is None and not copied_files and claude_input_box(*screen)
                    and attach_clipboard_image(rc, window_id, screen[0])):
                result["attached"] = "clipboard"
            else:
                text = " ".join(shlex.quote(path) for path in paths) + " "
                if not rc.paste_text(window_id, text):
                    raise RuntimeError("kitty rejected the paste")
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            result["reason"] = str(error)
            return result
        result["pasted"] = True
        if preview:
            try:
                result["previewed"] = show_preview(rc, window_id, files, paths, Path(temporary))
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                result["previewed"] = False
        return result


def notify(message: str) -> None:
    if sys.platform == "darwin":
        script = ('on run argv\n'
                  'display notification (item 1 of argv) with title "Kitty clipboard upload"\n'
                  'end run')
        try:
            subprocess.run(["/usr/bin/osascript", "-e", script, message],
                           capture_output=True, timeout=8)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _default_clip2png() -> str:
    return (os.environ.get("KTM_CLIP2PNG") or shutil.which("clip2png")
            or str(Path.home() / "App/bin/clip2png"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--window-id", type=int, default=os.environ.get("KITTY_WINDOW_ID"))
    parser.add_argument("--socket", default=os.environ.get("KTM_SOCKET") or os.environ.get("KITTY_LISTEN_ON", ""))
    parser.add_argument("--kitty-bin", default=shutil.which("kitty") or "kitty")
    parser.add_argument("--clip2png", default=_default_clip2png())
    parser.add_argument("--ssh", default=shutil.which("ssh") or "ssh")
    parser.add_argument("--host", default="", help="explicit SSH destination override")
    parser.add_argument("--file", type=Path, action="append",
                        help="upload any existing regular file instead of the clipboard; repeat for multiple files")
    parser.add_argument("--no-paste", action="store_true", help="upload and print the path without typing it")
    parser.add_argument("--preview", action="store_true", help="preview the uploaded batch after a successful paste")
    parser.add_argument("--no-preview", dest="preview", action="store_false", help="skip the preview overlay")
    parser.add_argument("--notify", action="store_true", help="show a macOS completion/error notification")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not args.window_id or args.window_id <= 0:
        raise SystemExit("run from kitty or pass --window-id")
    try:
        rc = KittyRC(socket=args.socket, kitty_bin=args.kitty_bin,
                     password=os.environ.get("KITTY_RC_PASSWORD", ""))
        result = upload_to_window(rc, args.window_id, args.clip2png,
                                  args.file, not args.no_paste, args.ssh, args.host, preview=args.preview)
        paths = ", ".join(result["paths"])
        message = (f"{result['host']}: {paths}" if result["pasted"] or args.no_paste
                   else f"Uploaded, but not pasted: {paths} ({result['reason']})")
        code = 0 if result["pasted"] or args.no_paste else 2
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        result = {"window_id": args.window_id, "error": str(error)}
        if isinstance(error, PartialUploadError):
            result["paths"] = error.paths
        message = str(error)
        code = 1
    print(json.dumps(result, ensure_ascii=True), flush=True)
    if args.notify:
        log = Path.home() / ".local/share/kitty-tab-monitor/clipboard-upload.log"
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a") as output:
                output.write(datetime.now().isoformat(timespec="seconds") + " " + json.dumps(result) + "\n")
        except OSError:
            pass
        if not result.get("previewed"):
            notify(message)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
