import io
import json
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kitty_tab_monitor import lightbox
from kitty_tab_monitor.lightbox import (
    _audio_details, _draw, _file_description, _filename_label, _format_size, _text_excerpt,
    _thumbnail, _zip_excerpt, show_preview,
)


class PreviewOwnershipTests(unittest.TestCase):
    def test_preview_opens_without_waiting_and_owns_its_copy(self):
        # kitty never answers `launch --wait-for-child-to-exit`, which left uploaders blocked.
        rc = Mock(kitty="kitty")
        rc.launch_focused_overlay.return_value = True
        with tempfile.TemporaryDirectory() as temporary, tempfile.TemporaryDirectory() as kept:
            snapshot = Path(temporary) / "snapshot.png"
            snapshot.write_bytes(b"PNG test")
            original = Path(kept) / "report.pdf"
            original.write_bytes(b"pdf")
            self.assertTrue(show_preview(rc, 7, [snapshot, original], ["/remote/a.png", "/remote/b.pdf"],
                                         Path(temporary)))
        args, kwargs = rc.launch_focused_overlay.call_args
        self.assertEqual(kwargs, {"title": "tab-monitor lightbox"})
        manifest = Path(args[1][-1])
        self.addCleanup(shutil.rmtree, str(manifest.parent), True)
        entries = json.loads(manifest.read_text())
        copy = Path(entries[0]["source"])
        self.assertEqual((copy.name, copy.read_bytes()), ("snapshot.png", b"PNG test"))
        self.assertIn(manifest.parent, copy.parents)
        self.assertEqual(entries[1]["source"], str(original.absolute()))

        with patch.object(lightbox, "_browse") as browse:
            lightbox.main("kitty", str(manifest))
        browse.assert_called_once()
        self.assertFalse(manifest.parent.exists())

    def test_failed_launch_removes_the_copy_and_other_manifests_are_kept(self):
        rc = Mock(kitty="kitty")
        rc.launch_focused_overlay.return_value = False
        with tempfile.TemporaryDirectory() as temporary:
            snapshot = Path(temporary) / "snapshot.png"
            snapshot.write_bytes(b"PNG test")
            before = set(Path(tempfile.gettempdir()).glob("ktm-preview-*"))
            self.assertFalse(show_preview(rc, 7, [snapshot], ["/remote/a.png"], Path(temporary)))
            self.assertEqual(set(Path(tempfile.gettempdir()).glob("ktm-preview-*")), before)
            manifest = Path(temporary) / "preview.json"
            manifest.write_text("[]")
            with patch.object(lightbox, "_browse"):
                lightbox.main("kitty", str(manifest))
            self.assertTrue(manifest.exists())


class LightboxTests(unittest.TestCase):
    @patch("kitty_tab_monitor.lightbox.subprocess.run")
    def test_thumbnail_is_centered_in_both_axes(self, run):
        run.return_value = SimpleNamespace(
            returncode=0, stdout=b"\r\x1b[3;10H\x1b_Ga=T,s=260,v=97;data\x1b\\",
        )
        self.assertEqual(_thumbnail("kitty", "/local/page.png", (100, 24, 1000, 480), (26, 8, 9, 2)),
                         b"\r\x1b[4;10H\x1b_Ga=T,s=260,v=97,Y=11;data\x1b\\")
        self.assertIn("--align=center", run.call_args.args[0])
        self.assertIn("--place=26x8@9x2", run.call_args.args[0])

    @patch("kitty_tab_monitor.lightbox._thumbnail", return_value=b"graphics")
    @patch("kitty_tab_monitor.lightbox._audio_details", return_value=())
    def test_mixed_batch_uses_uniform_slots_with_captions_below(self, _audio, thumbnail):
        entries = [
            {"source": "/local/screenshot.png", "path": "/uploaded/screenshot.png",
             "type": "image/png", "size": 37567},
            {"source": "/local/report.pdf", "path": "/uploaded/report.pdf",
             "type": "application/pdf", "size": 37567},
            {"source": "/local/recording.wav",
             "path": "/uploaded/recording_1_20261208_035057_888807.wav",
             "type": "audio/x-wav", "size": 37567},
        ]
        output = io.BytesIO()
        with patch("kitty_tab_monitor.lightbox.sys.stdout", SimpleNamespace(buffer=output)):
            _draw("kitty", entries, (180, 30, 1800, 600), 0, lambda path, _: path)
        self.assertEqual([call.args[3] for call in thumbnail.call_args_list],
                         [(26, 8, 49, 8), (26, 8, 77, 8)])
        text = output.getvalue()
        self.assertIn(b"\x1b[17;56H\x1b[1mscreenshot.png", text)
        self.assertIn(b"\x1b[17;86H\x1b[1mreport.pdf", text)
        self.assertIn(_filename_label("recording_1_20261208_035057_888807.wav", 26).encode(), text)
        self.assertIn("\x1b[2m36.7 K · WAV\x1b[22m".encode(), text)
        self.assertNotIn("↑/↓".encode(), text)

    @patch("kitty_tab_monitor.lightbox._thumbnail", return_value=b"graphics")
    def test_partial_row_keeps_first_column_and_footer_stays_pinned(self, thumbnail):
        entries = [
            {"source": f"/local/{index}.png", "path": f"/uploaded/{index}.png",
             "type": "image/png", "size": 1024}
            for index in range(4)
        ]
        output = io.BytesIO()
        with patch("kitty_tab_monitor.lightbox.sys.stdout", SimpleNamespace(buffer=output)):
            _draw("kitty", entries, (100, 30, 1000, 600), 0, Mock())
        self.assertEqual([call.args[3] for call in thumbnail.call_args_list],
                         [(26, 8, 9, 2), (26, 8, 37, 2), (26, 8, 65, 2), (26, 8, 9, 13)])
        text = output.getvalue()
        self.assertIn("\x1b[23;18H\x1b[2m1 K · PNG".encode(), text)
        self.assertIn("\x1b[29;37HUploaded 4\x1b[2m  ·  Enter: close\x1b[22m".encode(), text)
        self.assertNotIn(b"\x1b[30;", text)
        self.assertEqual(text.count(b"Uploaded 4"), 1)

        single_output = io.BytesIO()
        with patch("kitty_tab_monitor.lightbox.sys.stdout", SimpleNamespace(buffer=single_output)):
            _draw("kitty", entries[:1], (100, 30, 1000, 600), 0, Mock())
        self.assertIn("\x1b[29;37HUploaded 1\x1b[2m  ·  Enter: close".encode(), single_output.getvalue())

        tight_output = io.BytesIO()
        with patch("kitty_tab_monitor.lightbox.sys.stdout", SimpleNamespace(buffer=tight_output)):
            _draw("kitty", entries, (100, 25, 1000, 500), 0, Mock())
        tight_text = tight_output.getvalue()
        self.assertIn("\x1b[21;18H\x1b[2m1 K · PNG".encode(), tight_text)
        self.assertNotIn(b"\x1b[22;", tight_text)
        self.assertNotIn(b"\x1b[23;", tight_text)
        self.assertIn(b"\x1b[24;37HUploaded 4", tight_text)

    def test_short_overlay_reserves_space_between_caption_and_footer(self):
        entry = {"source": "/local/report.pdf", "path": "/uploaded/report.pdf",
                 "type": "application/pdf", "size": 37567}
        for rows, footer_row in ((2, 2), (3, 3), (4, 3), (5, 4)):
            with self.subTest(rows=rows):
                output = io.BytesIO()
                render = Mock()
                with patch("kitty_tab_monitor.lightbox.sys.stdout", SimpleNamespace(buffer=output)):
                    _draw("kitty", [entry], (20, rows, 200, 20 * rows), 0, render)
                render.assert_not_called()
                text = output.getvalue()
                self.assertIn(b"\x1b[1;5H\x1b[1mreport.pdf", text)
                self.assertIn(f"\x1b[{footer_row};3HUploaded 1\x1b[2m  ·  ↵".encode(), text)
                for blank_row in range(2, footer_row):
                    self.assertNotIn(f"\x1b[{blank_row};".encode(), text)

    def test_filename_shortening_preserves_extension_and_cell_budget(self):
        self.assertEqual(_filename_label("short.pdf", 18), "short.pdf")
        name = _filename_label("報告書の最終版と資料.pdf", 16)
        self.assertTrue(name.endswith(".pdf"))
        self.assertIn("\u2026", name)
        from kitty_tab_monitor.lightbox import _label
        self.assertEqual(_label(name, 16), name)

    @patch("kitty_tab_monitor.lightbox._file_description", return_value="xar archive compressed TOC")
    def test_generic_file_shows_a_dim_rounded_box_with_type_and_summary(self, describe):
        entry = {"source": "/local/setup.pkg", "path": "/uploaded/setup.pkg",
                 "type": "application/octet-stream", "size": 1024}
        output = io.BytesIO()
        with patch("kitty_tab_monitor.lightbox.sys.stdout", SimpleNamespace(buffer=output)):
            _draw("kitty", [entry], (100, 24, 1000, 480), 0, Mock())
        describe.assert_called_once_with(entry["source"])
        text = output.getvalue()
        self.assertIn(("\x1b[6;38H\x1b[2m╭" + "─" * 24 + "╮\x1b[22m").encode(), text)
        self.assertIn(b"\x1b[8;49HPKG", text)
        self.assertIn(b"\x1b[9;40Hxar archive compressed", text)
        self.assertIn(b"\x1b[13;46H\x1b[1msetup.pkg", text)
        self.assertIn("\x1b[14;46H\x1b[2m1 K · PKG".encode(), text)
        self.assertNotIn(b"[File]", text)
        self.assertNotIn(b"application/octet-stream", text)

    @patch("kitty_tab_monitor.lightbox.shutil.which", return_value="/usr/bin/file")
    @patch("kitty_tab_monitor.lightbox.subprocess.run")
    def test_file_description_is_brief_and_uses_local_path(self, run, _which):
        _file_description.cache_clear()
        self.addCleanup(_file_description.cache_clear)
        run.return_value.stdout = b"xar archive\n"
        self.assertEqual(_file_description("/local/setup.pkg"), "xar archive")
        self.assertEqual(run.call_args.args[0], ["/usr/bin/file", "-b", "-E", "-L", "--", "/local/setup.pkg"])
        self.assertEqual(run.call_args.kwargs["timeout"], 1)

    def test_file_sizes_use_compact_units(self):
        for size, expected in (
            (0, "0 B"),
            (1023, "1023 B"),
            (1024, "1 K"),
            (37567, "36.7 K"),
            (1024 ** 2 - 1, "1 M"),
            (3 * 1024 ** 2 // 2, "1.5 M"),
            (1024 ** 3, "1 G"),
            (1024 ** 4, "1 T"),
            (1024 ** 5, "1 P"),
            (1024 ** 6, "1 E"),
        ):
            with self.subTest(size=size):
                self.assertEqual(_format_size(size), expected)

    @patch("kitty_tab_monitor.lightbox._thumbnail", return_value=b"SYNTHETIC_GRAPHICS")
    def test_pdf_card_renders_its_first_page_with_compact_size(self, thumbnail):
        entry = {"source": "/local/report.pdf", "path": "/uploaded/report.pdf",
                 "type": "application/pdf", "size": 37567}
        pdf_source = Mock(return_value="/tmp/page.png")
        size = (100, 24, 1000, 480)
        output = io.BytesIO()
        with patch("kitty_tab_monitor.lightbox.sys.stdout", SimpleNamespace(buffer=output)):
            _draw("kitty", [entry], size, 0, pdf_source)
        pdf_source.assert_called_once_with(entry["source"], "application/pdf")
        self.assertEqual(thumbnail.call_args.args, ("kitty", "/tmp/page.png", size, (26, 7, 37, 5)))
        self.assertIn(b"SYNTHETIC_GRAPHICS", output.getvalue())
        self.assertIn("36.7 K · PDF".encode(), output.getvalue())

    @patch("kitty_tab_monitor.lightbox._thumbnail")
    def test_unrenderable_pdf_still_shows_file_card(self, thumbnail):
        entry = {"source": "/local/report.pdf", "path": "/uploaded/report.pdf",
                 "type": "application/pdf", "size": 37567}
        output = io.BytesIO()
        with patch("kitty_tab_monitor.lightbox.sys.stdout", SimpleNamespace(buffer=output)):
            _draw("kitty", [entry], (80, 24, 800, 480), 0, lambda *_: "")
        thumbnail.assert_not_called()
        self.assertIn(b"Preview unavailable", output.getvalue())
        self.assertIn(b"report.pdf", output.getvalue())

    @patch("kitty_tab_monitor.lightbox._thumbnail", return_value=b"VIDEO_FRAME")
    def test_video_and_text_render_together(self, thumbnail):
        output = io.BytesIO()
        with tempfile.TemporaryDirectory() as temporary:
            text = Path(temporary) / "notes.txt"
            text.write_bytes(b"First line\n\x1b[31mSecond line\n")
            entries = [
                {"source": str(text), "path": "/uploaded/notes.txt",
                 "type": "text/plain", "size": text.stat().st_size},
                {"source": "/local/clip.mov", "path": "/uploaded/clip.mov",
                 "type": "video/quicktime", "size": 1024},
            ]
            render = Mock(return_value="/tmp/frame.png")
            with patch("kitty_tab_monitor.lightbox.sys.stdout", SimpleNamespace(buffer=output)):
                _draw("kitty", entries, (100, 24, 1000, 480), 0, render)
        render.assert_called_once_with("/local/clip.mov", "video/quicktime")
        thumbnail.assert_called_once()
        self.assertIn(b"First line", output.getvalue())
        self.assertIn(b"?[31mSecond line", output.getvalue())
        self.assertNotIn(b"\x1b[31m", output.getvalue())
        self.assertIn(b"VIDEO_FRAME", output.getvalue())

    def test_text_excerpt_bounds_reads_and_rejects_binary(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "notes.txt"
            source.write_bytes(b"x" * 5000 + b"\nMore text")
            self.assertEqual(_text_excerpt(str(source), 2), ["x" * 4096])
            source.write_bytes(b"some\0data")
            self.assertEqual(_text_excerpt(str(source), 2), [])

    def test_zip_preview_lists_entries_without_extracting(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "files.zip"
            with zipfile.ZipFile(source, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for index in range(9):
                    archive.writestr(f"folder/file{index}.txt", "contents")
            with patch.object(zipfile.ZipFile, "open", side_effect=AssertionError("opened ZIP payload")):
                lines = _zip_excerpt(str(source))
            self.assertEqual(lines, ("9 entries", *(f"folder/file{i}.txt" for i in range(7))))

    def test_zip_preview_skips_oversized_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "large.zip"
            with zipfile.ZipFile(source, "w") as archive:
                for index in range(10):
                    archive.writestr(f"{index:02}" + "x" * 32, "")
            with patch("kitty_tab_monitor.lightbox._ZIP_DIRECTORY_LIMIT", 128):
                self.assertEqual(_zip_excerpt(str(source)), ())

    @patch("kitty_tab_monitor.lightbox.shutil.which", return_value="/usr/bin/ffprobe")
    @patch("kitty_tab_monitor.lightbox.subprocess.run")
    def test_audio_probe_reads_bounded_metadata_and_handles_timeout(self, run, _which):
        run.return_value.stdout = b'{"streams":[{"codec_name":"aac","duration":"N/A"}],"format":{"duration":"85.2"}}'
        _audio_details.cache_clear()
        self.addCleanup(_audio_details.cache_clear)
        self.assertEqual(_audio_details("/tmp/test.m4a"), ("Codec: aac", "Duration: 1:25"))
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("-protocol_whitelist") + 1], "file")
        self.assertEqual(run.call_args.kwargs["timeout"], 2)
        run.side_effect = subprocess.TimeoutExpired(args, 2)
        self.assertEqual(_audio_details("/tmp/timeout.wav"), ())

    @patch("kitty_tab_monitor.lightbox._audio_details", return_value=("Codec: mp3", "Duration: 0.5 s"))
    @patch("kitty_tab_monitor.lightbox._zip_excerpt", return_value=("2 entries", "notes.txt"))
    def test_audio_and_zip_metadata_show_in_the_same_batch(self, _zip, _audio):
        entries = [
            {"source": "/local/clip.mp3", "path": "/uploaded/clip.mp3", "type": "audio/mpeg", "size": 1200},
            {"source": "/local/files.zip", "path": "/uploaded/files.zip", "type": "application/zip", "size": 500},
        ]
        output = io.BytesIO()
        with patch("kitty_tab_monitor.lightbox.sys.stdout", SimpleNamespace(buffer=output)):
            _draw("kitty", entries, (100, 24, 1000, 480), 0, lambda *_: "")
        for label in (b"clip.mp3", b"Codec: mp3", b"Duration: 0.5 s", b"files.zip", b"2 entries", b"notes.txt"):
            self.assertIn(label, output.getvalue())
