import os
import sys
import tempfile
import unittest
from pathlib import Path

from .userdata import fd_mount, empty_tree


@unittest.skipUnless(sys.platform == "linux", "Linux mount ID guard")
class UserdataTests(unittest.TestCase):
    def test_cleanup_leaves_remaining_files_if_live_admission_is_lost(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("first", "second"):
                (root / name).write_text("recording")
            checks = 0

            def check():
                nonlocal checks
                checks += 1
                if checks == 2:
                    raise ValueError("External power disconnected")

            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                mount = fd_mount(fd)
                with self.assertRaisesRegex(ValueError, "External power disconnected"):
                    empty_tree(fd, mount, check=check)
                self.assertEqual(len(list(root.iterdir())), 1)
                empty_tree(fd, mount)
            finally:
                os.close(fd)
            self.assertEqual(list(root.iterdir()), [])

    def test_remove_old_data_without_following_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            userdata = root / "userdata"
            userdata.mkdir()
            protected = root / "persist"
            protected.mkdir()
            (protected / "calibration").write_text("calibration")
            (userdata / "external").symlink_to(protected, target_is_directory=True)
            (userdata / "other").mkdir()
            (userdata / "other/settings").write_text("settings")
            (userdata / ".ground-control").mkdir()
            fd = os.open(userdata, os.O_RDONLY | os.O_DIRECTORY)
            try:
                mount = fd_mount(fd)
                with self.assertRaisesRegex(ValueError, "mount boundary"):
                    empty_tree(fd, mount + 1)
                self.assertTrue((userdata / "external").is_symlink())
                empty_tree(fd, mount, preserve=(".ground-control",))
                empty_tree(fd, mount, preserve=(".ground-control",))
            finally:
                os.close(fd)
            self.assertEqual([item.name for item in userdata.iterdir()], [".ground-control"])
            self.assertEqual((protected / "calibration").read_text(), "calibration")
