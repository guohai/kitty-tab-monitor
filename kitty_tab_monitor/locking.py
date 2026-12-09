"""Non-blocking process locks for monitor and keep-awake ownership."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path


def monitor_lock_path(socket: str) -> Path:
    if socket.startswith("unix:") and not socket.startswith("unix:@"):
        socket = "unix:" + os.path.realpath(os.path.expanduser(socket[5:]))
    identity = hashlib.sha256(socket.encode()).hexdigest()[:24]
    return Path("~/.local/share/kitty-tab-monitor").expanduser() / f"monitor-{identity}.lock"


class FileLock:
    """Own a lock until release or process exit; never wait for another owner."""

    def __init__(self, path: str):
        self.path = Path(path).expanduser()
        self.handle = None

    def acquire(self) -> bool:
        if self.handle is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (ImportError, OSError):
            handle.close()
            return False
        self.handle = handle
        return True

    def release(self) -> None:
        if self.handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        except (ImportError, OSError):
            pass
        self.handle.close()
        self.handle = None
