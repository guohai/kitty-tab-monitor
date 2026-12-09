import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from kitty_tab_monitor.locking import FileLock, monitor_lock_path


class FileLockTests(unittest.TestCase):
    def test_only_one_owner_until_release(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "monitor.lock")
            first, second = FileLock(path), FileLock(path)
            try:
                self.assertTrue(first.acquire())
                self.assertTrue(first.acquire())
                self.assertFalse(second.acquire())
                first.release()
                self.assertTrue(second.acquire())
                self.assertFalse(first.acquire())
            finally:
                first.release()
                second.release()

    def test_other_process_cannot_acquire_owned_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "monitor.lock")
            owner = FileLock(path)
            self.assertTrue(owner.acquire())
            try:
                result = subprocess.run([
                    sys.executable, "-c",
                    "from kitty_tab_monitor.locking import FileLock; "
                    "import sys; print(FileLock(sys.argv[1]).acquire())",
                    path,
                ], capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "False")
            finally:
                owner.release()

    def test_process_exit_releases_lock_without_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "monitor.lock")
            result = subprocess.run([
                sys.executable, "-c",
                "from kitty_tab_monitor.locking import FileLock; "
                "import os,sys; lock=FileLock(sys.argv[1]); "
                "print(lock.acquire(), flush=True); os._exit(0)",
                path,
            ], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "True")
            replacement = FileLock(path)
            try:
                self.assertTrue(replacement.acquire())
            finally:
                replacement.release()

    def test_socket_aliases_share_one_monitor_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            socket = "unix:" + directory + "/kitty-test"
            alias = "unix:" + os.path.join(directory, ".", "kitty-test")
            self.assertEqual(monitor_lock_path(socket), monitor_lock_path(alias))

    def test_different_sockets_have_independent_monitor_locks(self):
        self.assertNotEqual(
            monitor_lock_path("unix:/tmp/kitty-one"),
            monitor_lock_path("unix:/tmp/kitty-two"),
        )


if __name__ == "__main__":
    unittest.main()
