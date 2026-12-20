import errno
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cb_baton.history import HistoryError, HistoryStore, _lock_fd, _open_lock, _unlock_fd


class HistoryLockTests(unittest.TestCase):
    def test_bounded_writer_and_immediate_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "busy.lock"
            fd = _open_lock(path)
            try:
                self.assertTrue(_lock_fd(fd, blocking=False))
                child = """
import sys
from pathlib import Path
from cb_baton.history import HistoryError, _open_lock, _lock_fd, _unlock_fd
fd = _open_lock(Path(sys.argv[1]))
try:
    assert not _lock_fd(fd, blocking=False)
    try:
        _lock_fd(fd, blocking=True, timeout_s=0.08)
    except HistoryError as exc:
        assert "超时" in str(exc)
    else:
        raise AssertionError("contended lock reported successful")
finally:
    _unlock_fd(fd)
"""
                subprocess.run([sys.executable, "-B", "-c", child, str(path)],
                               cwd=Path(__file__).resolve().parents[1], timeout=5, check=True)
            finally:
                _unlock_fd(fd)
            fd = _open_lock(path)
            try:
                self.assertTrue(_lock_fd(fd, blocking=False))
            finally:
                _unlock_fd(fd)

    @unittest.skipUnless(os.name == "posix", "POSIX flock")
    def test_io_failure_is_not_reported_as_another_owner(self):
        with patch("fcntl.flock", side_effect=OSError(errno.EIO, "io")):
            with self.assertRaises(HistoryError):
                _lock_fd(1, blocking=False)

    @unittest.skipUnless(os.name == "posix", "POSIX links")
    def test_lock_aliases_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "unrelated"
            target.write_text("keep")
            store = HistoryStore(root)
            for make_link in (os.symlink, os.link):
                make_link(target, store.lock_path)
                with self.assertRaises(HistoryError):
                    with store._write_lock():
                        self.fail("unexpected lock")
                store.lock_path.unlink()
                self.assertEqual(target.read_text(), "keep")
