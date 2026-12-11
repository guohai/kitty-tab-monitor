"""Entry point for Kitty's local shell help shortcut and overlay."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kitty_tab_monitor.shell_help import main

if __name__ == "__main__":
    raise SystemExit(main())
