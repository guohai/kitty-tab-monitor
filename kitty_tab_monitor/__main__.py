"""Command-line entry point for kitty-tab-monitor."""
from __future__ import annotations

import argparse
import sys
import threading
import time
from pathlib import Path

from .config import Config, monitor_key_problem
from .locking import FileLock, monitor_lock_path
from .monitor import Monitor
from .shell_help import FailureHelp


def _positive_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError("must be a number") from e
    if seconds <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return seconds


def build_parser(default_config: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kitty-tab-monitor",
        description="Monitor kitty tabs and automatically answer safe approval prompts.",
    )
    parser.add_argument(
        "-c", "--config", default=default_config,
        help="path to config.json (default: alongside the package)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="log decisions but never type anything",
    )
    parser.add_argument(
        "--once", action="store_true",
        help="run a single pass and exit (useful for testing)",
    )
    parser.add_argument(
        "--shell-failure-help", action="store_true",
        help="explain failed shell commands in the assistant pane beside the shell",
    )
    parser.add_argument(
        "--auto-mode-fallback-seconds",
        type=_positive_seconds,
        metavar="SECONDS",
        help="send Shift+Tab after this long auto-mode model/classifier outage (default: 120)",
    )
    auto_mode = parser.add_mutually_exclusive_group()
    auto_mode.add_argument(
        "--auto-mode",
        dest="auto_mode",
        action="store_true",
        default=None,
        help="prefer safe approval choices that switch the agent to auto mode",
    )
    auto_mode.add_argument(
        "--no-auto-mode",
        dest="auto_mode",
        action="store_false",
        default=None,
        help="prefer safe non-auto approval choices (default)",
    )
    keep_awake = parser.add_mutually_exclusive_group()
    keep_awake.add_argument(
        "--keep-awake", dest="keep_awake", action="store_true", default=None,
        help="prevent idle system sleep while tabs are active (default: disabled)",
    )
    keep_awake.add_argument(
        "--no-keep-awake", dest="keep_awake", action="store_false", default=None,
        help="disable an inhibitor enabled by config or environment",
    )
    parser.add_argument(
        "--keep-awake-lease-seconds",
        type=_positive_seconds,
        metavar="SECONDS",
        help="idle grace after pending work clears (default: config value, 600)",
    )
    return parser


def make_logger(cfg: Config):
    path = cfg.log_path()

    def log(msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
        print(line, end="\n\n", flush=True)
        try:
            with open(path, "a") as f:
                f.write(line + "\n")
        except Exception:
            pass

    return log


def main() -> None:
    default_cfg = Path(__file__).resolve().parent.parent / "config.json"
    parser = build_parser(str(default_cfg))
    args = parser.parse_args()

    cfg = Config.load(args.config)
    if args.dry_run:
        cfg.dry_run = True
    if args.shell_failure_help:
        cfg.shell_failure_help = True
    if args.auto_mode_fallback_seconds is not None:
        cfg.auto_mode_fallback_seconds = args.auto_mode_fallback_seconds
    if args.auto_mode is not None:
        cfg.auto_mode = args.auto_mode
    if args.keep_awake is not None:
        cfg.keep_awake = args.keep_awake
    if args.keep_awake_lease_seconds is not None:
        cfg.keep_awake_lease_seconds = args.keep_awake_lease_seconds

    log = make_logger(cfg)
    problem = monitor_key_problem(cfg)
    if problem:
        log(f"ERROR: {problem}. Exiting.")
        sys.exit(2)

    mon = Monitor(cfg, log)
    lock = None
    stop_shell_help = threading.Event()
    try:
        if not cfg.dry_run:
            socket = mon.rc.socket or mon.rc._discover_socket()
            mon.rc.socket = cfg.kitty_socket = socket
            lock = FileLock(str(monitor_lock_path(socket)))
            if not lock.acquire():
                log(f"already running: another monitor owns {socket}; "
                    "exiting without sending any keys")
                return
        if args.once:
            mon.tick()
        else:
            if cfg.shell_failure_help and not cfg.dry_run:
                shell_help = FailureHelp(cfg, mon.rc, log, mon._title_ok, mon.self_window_id)
                threading.Thread(target=shell_help.run, args=(stop_shell_help,), daemon=True).start()
            mon.run()
    except KeyboardInterrupt:
        log("stopped")
    finally:
        stop_shell_help.set()
        mon.awake.close()
        if lock is not None:
            lock.release()


if __name__ == "__main__":
    main()
