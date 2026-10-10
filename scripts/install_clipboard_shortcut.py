"""Install the kitty image-upload binding, preserving the rest of kitty.conf."""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
from pathlib import Path

BEGIN = "# BEGIN kitty-tab-monitor clipboard upload"
END = "# END kitty-tab-monitor clipboard upload"


def configuration_block(root: Path, hotkey: str, python: str, kitty: str, clip2png: str) -> str:
    # Kitty action arguments use shell-style quoted strings, not a shell.
    import shlex
    arguments = [str(root / "kittens/copy_clipboard_to_agent.py"), python,
                 "--kitty-bin", kitty, "--clip2png", clip2png]
    return "\n".join([
        BEGIN,
        "map " + hotkey + " kitten " + " ".join(shlex.quote(arg) for arg in arguments),
        END,
    ])


def update_configuration(content: str, block: str) -> str:
    if BEGIN in content:
        start = content.index(BEGIN)
        end = content.find(END, start)
        if end < 0:
            raise ValueError("incomplete managed clipboard-upload block in kitty.conf")
        return content[:start] + block + content[end + len(END):]
    return content.rstrip("\n") + "\n\n" + block + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-dir", type=Path, default=Path(
        os.environ.get("KITTY_CONFIG_DIRECTORY", str(Path.home() / ".config/kitty"))))
    parser.add_argument("--hotkey", default="ctrl+alt+cmd+v")
    parser.add_argument("--clip2png", default=shutil.which("clip2png") or str(Path.home() / "App/bin/clip2png"))
    args = parser.parse_args(argv)
    if any(character.isspace() for character in args.hotkey):
        parser.error("hotkey must be one kitty key combination")
    kitty = shutil.which("kitty")
    if not kitty:
        parser.error("kitty is not on PATH")
    if not Path(args.clip2png).is_file():
        parser.error("clip2png is missing; pass --clip2png /path/to/clip2png")
    root = Path(__file__).resolve().parents[1]
    block = configuration_block(root, args.hotkey, sys.executable, kitty, args.clip2png)
    directory = args.config_dir.expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    config = directory / "kitty.conf"
    original = config.read_text() if config.exists() else ""
    updated = update_configuration(original, block)
    if updated != original:
        if config.exists():
            backup = directory / f"kitty.conf.clipboard-backup.{time.time_ns()}"
            shutil.copy2(str(config), str(backup))
            print(f"Backup: {backup}")
        config.write_text(updated)
    print(f"Installed {args.hotkey} in {config}")
    print("Reload kitty configuration (Ctrl+Cmd+,) to activate the shortcut.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
