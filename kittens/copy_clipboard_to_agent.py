"""Kitty-native shortcut: launch the uploader for the originating window."""
from __future__ import annotations

import os
from pathlib import Path

from kittens.tui.handler import result_handler


def main(args):
    pass


@result_handler(no_ui=True)
def handle_result(args, answer, target_window_id, boss):
    window = boss.window_id_map.get(target_window_id)
    if window is None:
        return
    # Kitty's custom-kitten loader does not define __file__. The installer
    # supplies the absolute kitten filename as the first argument instead.
    root = Path(args[0]).resolve().parents[1]
    python = args[1] if len(args) > 1 else "python3"
    command = (
        "launch", "--type=background", f"--source-window=id:{target_window_id}",
        f"--env=KITTY_PID={os.getpid()}",
        f"--env=KITTY_WINDOW_ID={target_window_id}",
        python, str(root / "scripts/copy_clipboard_to_agent.py"),
        "--window-id", str(target_window_id), "--notify", "--preview", *args[2:],
    )
    boss.call_remote_control(window, command)
