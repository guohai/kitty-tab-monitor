"""Render one uploaded batch in a local Kitty overlay."""
from __future__ import annotations

import io
import json
import math
import mimetypes
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import textwrap
import unicodedata
import zipfile
from functools import lru_cache
from pathlib import Path


_TEXT_TYPES = {"application/json", "application/xml", "application/x-sh", "application/yaml"}
_VIDEO_TYPES = {"video/mp4", "video/quicktime", "video/x-m4v"}
_ZIP_DIRECTORY_LIMIT = 512 * 1024
_CARD_GAP = 2
_CARD_MAX_WIDTH = 26
_CARD_MIN_WIDTH = 18
_ROW_GAP = 1
_FOOTER_GAP = 2
_DIM = "\x1b[2m"
_BOLD = "\x1b[1m"
_NORMAL = "\x1b[22m"
_GRAPHICS_START = re.compile(rb"(\r?\x1b\[)(\d+)(;\d+H\x1b_G)([^;\x1b]+);")


_PREVIEW_PREFIX = "ktm-preview-"


def show_preview(rc, window_id: int, files: list, paths: list, temporary: Path) -> bool:
    """Open the lightbox over the window without waiting for it to close.

    The uploader deletes `temporary` when it returns, so the lightbox gets its own copy of
    files from there and removes that copy when it exits.
    """
    directory = Path(tempfile.mkdtemp(prefix=_PREVIEW_PREFIX))
    launched = False
    try:
        entries = []
        for index, (source, path) in enumerate(zip(files, paths)):
            if Path(temporary) in source.absolute().parents:
                copy = directory / str(index) / source.name
                copy.parent.mkdir()
                shutil.copy2(str(source), str(copy))
                source = copy
            kind = mimetypes.guess_type(source.name)[0] or "file"
            try:
                size = source.stat().st_size
            except OSError:
                size = None
            entries.append({"source": str(source.absolute()), "path": path, "type": kind, "size": size})
        manifest = directory / "preview.json"
        manifest.write_text(json.dumps(entries), encoding="utf-8")
        launched = rc.launch_focused_overlay(
            window_id, [sys.executable, str(Path(__file__).resolve()), rc.kitty, str(manifest)],
            title="tab-monitor lightbox",
        )
        return launched
    finally:
        if not launched:
            shutil.rmtree(str(directory), ignore_errors=True)


def _screen_size(fd: int) -> tuple:
    import fcntl
    import termios

    rows, cols, width, height = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))
    cols, rows = cols or 80, rows or 24
    return cols, rows, width or cols * 8, height or rows * 16


def _grid(cols: int, rows: int, count: int) -> tuple:
    available = max(1, cols - 1)
    columns = max(1, min(3, count, (available + _CARD_GAP) // (_CARD_MIN_WIDTH + _CARD_GAP)))
    width = max(1, min(_CARD_MAX_WIDTH, (available - (columns - 1) * _CARD_GAP) // columns))
    # Fit two rows of cards in a typical terminal before paging the batch.
    preferred_rows = max(3, (rows - 4 - _ROW_GAP) // 2)
    image_rows = min(8, rows - 2, preferred_rows) if rows >= 5 else 0
    card_rows = min(rows, 2) + image_rows
    return columns, width, image_rows, columns * ((rows + _ROW_GAP) // (card_rows + _ROW_GAP))


def _cell_width(char: str) -> int:
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _label(text: str, width: int) -> str:
    chars = []
    used = 0
    for char in text:
        if unicodedata.category(char).startswith("C"):
            char = "?"
        cells = _cell_width(char)
        if used + cells > width:
            break
        used += cells
        chars.append(char)
    return "".join(chars)


def _filename_label(name: str, width: int) -> str:
    if width <= 0:
        return ""
    if sum(map(_cell_width, name)) <= width:
        return name
    stem, extension = os.path.splitext(name)
    extension_width = sum(map(_cell_width, extension))
    if width < extension_width + 5:
        return _label(name, width - 1) + "\u2026"
    prefix_width = (width - extension_width - 1) * 2 // 3
    prefix = _label(stem, prefix_width)
    tail_width = width - extension_width - 1 - sum(map(_cell_width, prefix))
    suffix = _label(stem[::-1], tail_width)[::-1]
    return prefix + "\u2026" + suffix + extension


def _center_thumbnail(graphics: bytes, cell_height: int, height: int, top: int) -> bytes:
    # icat centers horizontally. Its first graphics command reports the scaled pixel height.
    match = _GRAPHICS_START.match(graphics)
    if not match or int(match[2]) != top + 1:
        return graphics
    fields = dict(field.split(b"=", 1) for field in match[4].split(b",") if b"=" in field)
    pixels = fields.get(b"v", b"")
    if fields.get(b"a") != b"T" or b"Y" in fields or not pixels.isdigit():
        return graphics
    padding = max(0, height * cell_height - int(pixels)) // 2
    rows, y = divmod(padding, cell_height)
    position = match[1] + str(top + 1 + rows).encode() + match[3]
    subcell = b",Y=" + str(y).encode() if y else b""
    return position + match[4] + subcell + graphics[match.end(4):]


def _thumbnail(kitty: str, source: str, size: tuple, box: tuple) -> bytes:
    width, height, left, top = box
    try:
        result = subprocess.run(
            [kitty, "+kitten", "icat", "--transfer-mode=stream", "--stdin=no",
             "--passthrough=none", "--align=center", "--scale-up",
             "--use-window-size=" + ",".join(map(str, size)),
             f"--place={width}x{height}@{left}x{top}", "--", source],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=4,
        )
        if result.returncode == 0:
            return _center_thumbnail(result.stdout, max(1, size[3] // size[1]), height, top)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return b""


def _pdf_thumbnail(source: Path, directory: Path) -> str:
    """Render the first PDF page on the machine running Kitty."""
    output = directory / "page.png"
    commands = []
    if sys.platform == "darwin":
        commands.append(["/usr/bin/sips", "-s", "format", "png", "-Z", "480",
                         str(source), "--out", str(output)])
    poppler = shutil.which("pdftoppm")
    if poppler:
        commands.append([poppler, "-f", "1", "-l", "1", "-singlefile", "-scale-to",
                         "480", "-png", str(source), str(output.with_suffix(""))])
    for command in commands:
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=5)
            if result.returncode == 0 and output.is_file():
                return str(output)
        except (OSError, subprocess.TimeoutExpired):
            continue
    return ""


def _video_thumbnail(source: Path, directory: Path) -> str:
    """Decode one frame from a local MP4 or MOV when FFmpeg is available."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return ""
    output = directory / "frame.png"
    try:
        result = subprocess.run(
            [ffmpeg, "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file",
             "-f", "mov", "-threads", "1", "-i", str(source), "-map", "0:V:0",
             "-frames:v", "1", "-filter_threads", "1",
             "-vf", "scale=480:480:force_original_aspect_ratio=decrease",
             "-threads", "1", str(output)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=3,
        )
        if result.returncode == 0 and output.is_file():
            return str(output)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def _text_excerpt(source: str, rows: int) -> list:
    try:
        with open(source, "rb") as stream:
            data = stream.read(4096)
    except OSError:
        return []
    if b"\0" in data:
        return []
    return data.decode("utf-8-sig", errors="replace").splitlines()[:rows]


@lru_cache(maxsize=128)
def _file_description(source: str) -> str:
    file_program = shutil.which("file")
    if not file_program:
        return ""
    try:
        result = subprocess.run(
            [file_program, "-b", "-E", "-L", "--", source],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=1, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return " ".join(result.stdout[:512].decode("utf-8", errors="replace").split())


class _ZipPreviewReader(io.BufferedReader):
    def read(self, size: int = -1) -> bytes:
        # ZipFile reads the central directory into memory in one call.
        if size > _ZIP_DIRECTORY_LIMIT:
            raise OSError("ZIP directory exceeds preview limit")
        data = super().read(_ZIP_DIRECTORY_LIMIT + 1 if size < 0 else size)
        if len(data) > _ZIP_DIRECTORY_LIMIT:
            raise OSError("ZIP directory exceeds preview limit")
        return data


@lru_cache(maxsize=128)
def _zip_excerpt(source: str) -> tuple:
    try:
        with _ZipPreviewReader(io.FileIO(source, "r")) as stream, zipfile.ZipFile(stream) as archive:
            entries = archive.infolist()
            return (f"{len(entries)} entries", *(entry.filename for entry in entries[:7]))
    except (OSError, ValueError, zipfile.BadZipFile, NotImplementedError):
        return ()


@lru_cache(maxsize=128)
def _audio_details(source: str) -> tuple:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return ()
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", "-protocol_whitelist", "file",
             "-format_whitelist", "mp3,mov,wav,flac,aac,ogg,aiff",
             "-probesize", "131072", "-analyzeduration", "1000000",
             "-select_streams", "a:0", "-show_entries",
             "stream=codec_name,duration:format=duration", "-of", "json", source],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=2, check=True,
        )
        data = json.loads(result.stdout)
        stream = (data.get("streams") or [{}])[0]
        details = []
        codec = stream.get("codec_name")
        if isinstance(codec, str) and codec:
            details.append("Codec: " + codec)
        for value in (stream.get("duration"), (data.get("format") or {}).get("duration")):
            try:
                seconds = float(value)
            except (ValueError, TypeError):
                continue
            if math.isfinite(seconds) and seconds >= 0:
                if seconds < 60:
                    details.append(f"Duration: {seconds:.1f} s")
                else:
                    hours, remainder = divmod(int(seconds), 3600)
                    minutes, seconds = divmod(remainder, 60)
                    duration = f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"
                    details.append("Duration: " + duration)
                break
        return tuple(details)
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        return ()


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    scaled = size
    units = ("K", "M", "G", "T", "P", "E")
    for unit in units:
        scaled /= 1024
        if round(scaled, 1) < 1024 or unit == units[-1]:
            return f"{scaled:.1f}".rstrip("0").rstrip(".") + " " + unit


def _card_summary(kind: str, source: str, width: int, rows: int) -> tuple:
    if rows <= 0 or width <= 0:
        return ()
    if kind.startswith(("image/", "video/")) or kind == "application/pdf":
        return ("Preview unavailable",)
    if kind.startswith("audio/"):
        return _audio_details(source)[:rows] or ("Audio file",)
    if kind == "application/zip":
        return _zip_excerpt(source)[:rows] or ("ZIP archive",)
    if kind.startswith("text/") or kind in _TEXT_TYPES:
        excerpt = _text_excerpt(source, rows)
        if excerpt:
            return tuple(excerpt)
    description = _file_description(source)
    return tuple(textwrap.wrap(description, width=width, max_lines=rows, placeholder="\u2026"))


def _draw(kitty: str, entries: list, size: tuple, offset: int, rendered_source) -> int:
    cols, rows, _, _ = size
    # Reserve a bottom margin when there is also room for a caption and a blank row.
    footer_row = rows - int(rows >= 4)
    footer_gap = min(_FOOTER_GAP, max(0, footer_row - 2))
    available_rows = footer_row - 1 - footer_gap if rows >= 2 else rows
    columns, width, image_rows, capacity = _grid(cols, available_rows, len(entries))
    end = min(offset + capacity, len(entries))
    row_count = (end - offset + columns - 1) // columns
    caption_rows = min(2, available_rows)
    stride = image_rows + caption_rows + _ROW_GAP
    grid_height = row_count * stride - _ROW_GAP * bool(row_count)
    top = 1 + (available_rows - grid_height) // 2
    grid_width = columns * (width + _CARD_GAP) - _CARD_GAP
    left = 1 + (cols - grid_width) // 2
    output = sys.stdout.buffer

    def write(row: int, column: int, label: str, style: str = "") -> None:
        reset = _NORMAL if style else ""
        output.write(f"\x1b[{row};{column}H{style}{label}{reset}".encode())

    def write_centered(row: int, column: int, span: int, text: str, style: str = "") -> None:
        label = _label(text, span)
        label_width = sum(map(_cell_width, label))
        write(row, column + (span - label_width) // 2, label, style)

    output.write(b"\x1b_Ga=d,d=A\x1b\\\x1b[2J")
    for index, item in enumerate(entries[offset:end]):
        row = top + (index // columns) * stride
        column = left + (index % columns) * (width + _CARD_GAP)
        name = Path(item["path"]).name
        kind, source = item["type"], item["source"]
        extension = Path(name).suffix[1:]
        file_type = extension.upper() if 1 <= len(extension) <= 5 and extension.isalnum() else ""

        if image_rows:
            thumbnail = source if kind.startswith("image/") else ""
            if kind == "application/pdf" or kind in _VIDEO_TYPES:
                thumbnail = rendered_source(source, kind)
            box = (width, image_rows, column - 1, row - 1)
            graphics = _thumbnail(kitty, thumbnail, size, box) if thumbnail else b""
            if graphics:
                output.write(graphics)
            elif width >= 3:
                category = kind.partition("/")[0]
                label = file_type or ("File" if category == "application" else category.title())
                padding = 1 if width >= 6 else 0
                inner_width = width - 2 - 2 * padding
                summary = _card_summary(kind, source, inner_width, image_rows - 3)
                lines = (label, *summary)
                start = row + 1 + (image_rows - 2 - len(lines)) // 2
                write(row, column, "╭" + "─" * (width - 2) + "╮", _DIM)
                for line_row in range(row + 1, row + image_rows - 1):
                    write(line_row, column, "│", _DIM)
                    if 0 <= line_row - start < len(lines):
                        write_centered(line_row, column + 1 + padding, inner_width,
                                       lines[line_row - start].expandtabs(4))
                    write(line_row, column + width - 1, "│", _DIM)
                write(row + image_rows - 1, column, "╰" + "─" * (width - 2) + "╯", _DIM)

        caption_row = row + image_rows
        write_centered(caption_row, column, width, _filename_label(name, width), _BOLD)
        detail = []
        if item["size"] is not None:
            detail.append(_format_size(item["size"]))
        if file_type:
            detail.append(file_type)
        if detail and caption_rows == 2:
            write_centered(caption_row + 1, column, width, " · ".join(detail), _DIM)

    if rows >= 2:
        count = f"Uploaded {len(entries)}"
        navigation = "  ·  ↑/↓" if end < len(entries) or offset else ""
        hint = "  ·  Enter: close" + navigation
        limit = max(1, cols - 1)
        if len(count + hint) > limit:
            hint = "  ·  ↵" + navigation
        count = _label(count, limit)
        hint = _label(hint, limit - len(count))
        footer_column = 1 + (cols - len(count + hint)) // 2
        output.write(f"\x1b[{footer_row};{footer_column}H{count}{_DIM}{hint}{_NORMAL}".encode())
    output.flush()
    return capacity


def main(kitty: str, manifest: str) -> None:
    try:
        _browse(kitty, manifest)
    finally:
        directory = Path(manifest).parent
        if directory.name.startswith(_PREVIEW_PREFIX):
            shutil.rmtree(str(directory), ignore_errors=True)


def _browse(kitty: str, manifest: str) -> None:
    import termios
    import tty

    entries = json.loads(Path(manifest).read_text(encoding="utf-8"))
    fd = sys.stdin.fileno()
    original = termios.tcgetattr(fd)
    sys.stdout.write("\x1b[?25l")
    sys.stdout.flush()
    try:
        tty.setcbreak(fd)
        with tempfile.TemporaryDirectory(prefix="thumbnails-", dir=Path(manifest).parent) as scratch:
            rendered = {}

            def rendered_source(source: str, kind: str) -> str:
                key = source, kind
                if key not in rendered:
                    directory = Path(scratch) / str(len(rendered))
                    directory.mkdir()
                    render = _pdf_thumbnail if kind == "application/pdf" else _video_thumbnail
                    rendered[key] = render(Path(source), directory)
                return rendered[key]

            size = _screen_size(fd)
            offset = 0
            capacity = _draw(kitty, entries, size, offset, rendered_source)
            while True:
                current_size = _screen_size(fd)
                if current_size != size:
                    size = current_size
                    capacity = _draw(kitty, entries, size, offset, rendered_source)
                if not select.select([fd], [], [], 0.2)[0]:
                    continue
                key = os.read(fd, 32)
                if not key or key in (b"\r", b"\n", b"q", b"\x1b"):
                    return
                previous = offset
                if key in (b"\x1b[B", b"\x1b[6~") and offset + capacity < len(entries):
                    offset += capacity
                elif key in (b"\x1b[A", b"\x1b[5~"):
                    offset = max(0, offset - capacity)
                if offset != previous:
                    capacity = _draw(kitty, entries, size, offset, rendered_source)
    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, original)
        sys.stdout.write("\x1b[?25h")
        sys.stdout.flush()


if __name__ == "__main__":
    main(*sys.argv[1:])
