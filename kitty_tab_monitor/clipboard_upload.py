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
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .kitty_rc import KittyRC, iter_windows, is_remote_session

REMOTE_ROOT = "/tmp/ktm_coding_agent"
_PNG_HEADER = b"\x89PNG\r\n\x1a\n"
_HOST = re.compile(r"^(?:[\w.-]+@)?[\w.:[\]-]+$", re.ASCII)
_PROMPT = re.compile(r"^[ \t]*[>\u276f\u203a\u25b6\u2794\u27a4][ \t]*(.*)$")
_OPTION = re.compile(r"^\(?\d+[.)]\s+")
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
            if (value && !value.isNil()) urls.push(ObjC.unwrap(value));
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


def input_identity(text: str, cursor: tuple | None) -> tuple:
    if cursor is None:
        raise ValueError("kitty did not report the input cursor")
    row, column = cursor
    lines = text.splitlines()
    if not 1 <= row <= len(lines):
        raise ValueError("cannot identify the agent input line")
    line = lines[row - 1]
    match = _PROMPT.match(line)
    if match is None or _OPTION.match(match.group(1)):
        raise ValueError("focus the agent's text input, then try the shortcut again")
    # Include the neighboring prompt frame so switching tmux panes or input modes
    # during a transfer cannot silently redirect the paste.
    return (tuple(lines[max(0, row - 2):row + 1]), column)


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


def capture_png(output: Path, clip2png: str, source: Path | None = None) -> None:
    if source is None:
        _run([clip2png, str(output)], timeout=15)
    else:
        shutil.copyfile(str(source), str(output))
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
                     ssh: str = "ssh", host: str = "") -> dict:
    window = find_window(rc, window_id)
    destination = Destination(_checked_host(host)) if host else resolve_destination(window)
    connection = window.get("foreground_processes") or []
    initial_input = input_identity(*rc.get_text_with_cursor(
        window_id, preserve_wrapped_lines=True)) if paste else None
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
    if paste:
        try:
            current = find_window(rc, window_id)
            current_destination = Destination(_checked_host(host)) if host else resolve_destination(current)
            if (current_destination != destination
                    or current.get("foreground_processes") != connection
                    or input_identity(*rc.get_text_with_cursor(
                        window_id, preserve_wrapped_lines=True)) != initial_input):
                raise ValueError("target connection or input changed during upload")
            text = " ".join(shlex.quote(path) for path in paths) + " "
            if not rc.paste_text(window_id, text):
                raise RuntimeError("kitty rejected the paste")
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            result["reason"] = str(error)
        else:
            result["pasted"] = True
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
                                  args.file, not args.no_paste, args.ssh, args.host)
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
        notify(message)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
