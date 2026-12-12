"""Open the assistant pane for the Kitty window that received the shortcut."""
from __future__ import annotations

from pathlib import Path

from kitty.constants import kitty_exe
from kittens.tui.handler import result_handler


def main(args):
    pass


@result_handler(no_ui=True)
def handle_result(args, answer, target_window_id, boss):
    window = boss.window_id_map.get(target_window_id)
    if window is None:
        return
    socket = boss.listening_on
    if not socket:
        return
    script = Path(args[0]).resolve().parents[1] / "scripts" / "explain_shell_command.py"
    python = args[1] if len(args) > 1 else "python3"
    boss.call_remote_control(window, (
        "launch", "--type=background", f"--source-window=id:{target_window_id}",
        python, str(script), "--socket", socket,
        "--window-id", str(target_window_id), "--kitty-bin", kitty_exe(), *args[2:],
    ))
