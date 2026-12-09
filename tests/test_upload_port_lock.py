"""Tests for process scoped upload destination locks."""
import errno
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


EDITOR_SRC = Path(__file__).resolve().parents[1] / "src" / "editor"
if str(EDITOR_SRC) not in sys.path:
    sys.path.insert(0, str(EDITOR_SRC))

import msvcrt  # noqa: E402
from port_service import UploadPortLock  # noqa: E402


class UploadPortLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.target = {"protocol": "serial", "address": "COM4"}

    def tearDown(self):
        self.temp.cleanup()

    def test_only_crt_lock_contention_is_reported_as_busy(self):
        error = OSError(errno.EACCES, "lock held")
        with mock.patch("port_service.msvcrt.locking", side_effect=error):
            with self.assertRaisesRegex(ValueError, "COM4.*уже используется"):
                UploadPortLock(self.folder, self.target).__enter__()

        self.assertTrue((self.folder / "COM4.lock").is_file())

    def test_other_windows_error_is_preserved_even_with_eacces_errno(self):
        error = OSError(errno.EACCES, "access denied")
        error.winerror = 5
        with mock.patch("port_service.msvcrt.locking", side_effect=error):
            with self.assertRaises(OSError) as raised:
                UploadPortLock(self.folder, self.target).__enter__()
        self.assertIs(raised.exception, error)

    def test_native_lock_violation_is_reported_as_busy(self):
        error = OSError(errno.EACCES, "lock violation")
        error.winerror = 33
        with mock.patch("port_service.msvcrt.locking", side_effect=error):
            with self.assertRaisesRegex(ValueError, "COM4.*уже используется"):
                UploadPortLock(self.folder, self.target).__enter__()

    def test_stale_lock_file_name_does_not_mean_lock_is_held(self):
        (self.folder / "COM4.lock").write_bytes(b"left by a previous run")
        with mock.patch("port_service.msvcrt.locking") as locking:
            with UploadPortLock(self.folder, self.target):
                self.assertEqual(locking.call_args_list[0].args[1:], (msvcrt.LK_NBLCK, 1))
        self.assertEqual([call.args[1] for call in locking.call_args_list],
                         [msvcrt.LK_NBLCK, msvcrt.LK_UNLCK])

    def test_lock_is_released_when_upload_context_raises(self):
        with mock.patch("port_service.msvcrt.locking") as locking:
            with self.assertRaisesRegex(RuntimeError, "upload failed"):
                with UploadPortLock(self.folder, self.target):
                    raise RuntimeError("upload failed")
        self.assertEqual([call.args[1] for call in locking.call_args_list],
                         [msvcrt.LK_NBLCK, msvcrt.LK_UNLCK])


if __name__ == "__main__":
    unittest.main()
