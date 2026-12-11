import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from . import userdata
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


class MountReviewTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.mountinfo = Path(directory.name, "mountinfo")
        self.mountinfo.write_text("30 1 8:1 / /data rw - ext4 /dev/sda1 rw\n")
        partition = patch.object(userdata, "partition_named", return_value=SimpleNamespace(device=os.makedev(8, 1)))
        partition.start()
        self.addCleanup(partition.stop)
        recordings = patch.object(userdata, "RECORDINGS")
        self.recordings = recordings.start()
        self.addCleanup(recordings.stop)
        self.recordings.name = "ground-control-fixture-recordings"
        self.recordings.__str__.return_value = "/dev/nvme0n1"
        self.recordings.stat.side_effect = FileNotFoundError

    def test_only_the_known_overlay_is_ignored_during_review(self):
        base = self.mountinfo.read_text()
        entry = "41 30 0:50 / /data/safe_staging/merged rw - overlay none rw\n"
        self.mountinfo.write_text(base + entry)
        self.assertEqual(set(userdata.mounts_at_userdata(allow_update_overlay=True, mountinfo=self.mountinfo)),
                         {userdata.DATA})
        with self.assertRaisesRegex(ValueError, "Unexpected mount"):
            userdata.mounts_at_userdata(mountinfo=self.mountinfo)
        self.mountinfo.write_text(base + entry.replace(" - overlay ", " - ext4 "))
        with self.assertRaisesRegex(ValueError, "Unexpected mount"):
            userdata.mounts_at_userdata(allow_update_overlay=True, mountinfo=self.mountinfo)

    def test_a_present_recording_drive_must_be_mounted_at_its_verified_device(self):
        self.recordings.stat.side_effect = None
        self.recordings.stat.return_value = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(259, 0))
        with self.assertRaisesRegex(ValueError, "present but not mounted"):
            userdata.mounts_at_userdata(mountinfo=self.mountinfo)
        base = self.mountinfo.read_text()
        entry = "42 30 259:0 / /data/media rw - ext4 /dev/nvme0n1 rw\n"
        self.mountinfo.write_text(base + entry)
        self.assertIn(userdata.MEDIA, userdata.mounts_at_userdata(mountinfo=self.mountinfo))
        self.mountinfo.write_text(base + entry.replace("259:0", "259:1"))
        with self.assertRaisesRegex(ValueError, "Unexpected recording volume"):
            userdata.mounts_at_userdata(mountinfo=self.mountinfo)


@unittest.skipUnless(sys.platform == "linux", "Linux mount ID guard")
class UserdataTests(unittest.TestCase):
    def test_cleanup_leaves_remaining_files_if_a_writer_appears(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("first", "second"):
                (root / name).write_text("recording")
            checks = 0

            def check():
                nonlocal checks
                checks += 1
                if checks == 2:
                    raise ValueError("Something started writing")

            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                mount = fd_mount(fd)
                with self.assertRaisesRegex(ValueError, "Something started writing"):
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
