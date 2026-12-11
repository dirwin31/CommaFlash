import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from .userdata import fd_mount, empty_tree, release_update_overlay


class UpdateOverlayTests(unittest.TestCase):
    def released(self, target, filesystem):
        with tempfile.TemporaryDirectory() as directory:
            mountinfo = Path(directory, "mountinfo")
            mountinfo.write_text(f"30 1 8:1 / /data rw - ext4 /dev/sda12 rw\n"
                                 f"41 30 0:50 / {target} rw shared:9 - {filesystem} none rw\n")
            with patch("ground_control.userdata.subprocess.run") as run:
                release_update_overlay(mountinfo)
            return [call.args[0] for call in run.call_args_list]

    def test_only_the_updater_overlay_is_unmounted(self):
        self.assertEqual(self.released("/data/safe_staging/merged", "overlay"),
                         [["/usr/bin/umount", "-l", "/data/safe_staging/merged"]])
        self.assertEqual(self.released("/data/safe_staging/merged", "ext4"), [])
        self.assertEqual(self.released("/data/other", "overlay"), [])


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
