import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from .writers import require_writers_stopped, userdata_writers


class WriterTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.proc, self.data = self.root / "proc", self.root / "data"
        for name in ("openpilot/selfdrive", ".ground-control", "media"):
            (self.data / name).mkdir(parents=True)
        self.proc.mkdir()

    def process(self, pid, name, parent=999, cwd="/", files=()):
        entry = self.proc / str(pid)
        (entry / "fd").mkdir(parents=True)
        (entry / "fdinfo").mkdir()
        (entry / "stat").write_text(f"{pid} ({name}) S {parent} 0")
        (entry / "comm").write_text(name + "\n")
        (entry / "cwd").symlink_to(cwd)
        for number, (target, flags) in enumerate(files):
            (entry / "fd" / str(number)).symlink_to(target)
            (entry / "fdinfo" / str(number)).write_text(f"pos:\t0\nflags:\t{flags:o}\n")

    def found(self):
        return userdata_writers(self.data, self.proc)

    def test_reports_starpilot_and_open_writes_but_not_readers_or_shells(self):
        self.process(10, "ui", cwd=self.data / "openpilot/selfdrive")
        self.process(11, "loggerd", files=[(self.data / "media/log", os.O_WRONLY)])
        self.process(12, "less", files=[(self.data / "media/log", os.O_RDONLY)])
        self.process(13, "bash", cwd=self.data / "openpilot")
        self.process(14, "other", files=[(self.root / "data-elsewhere", os.O_RDWR)])
        self.process(15, "helper", files=[(self.data / ".ground-control/system", os.O_RDWR)])
        self.assertEqual(self.found(), ["ui (10)", "loggerd (11)"])

    def test_its_own_family_is_not_another_writer(self):
        log = (self.data / "media/log", os.O_WRONLY)
        self.process(20, "resume", files=[log])
        self.process(os.getpid(), "installer", parent=20, files=[log])
        self.process(21, "git", parent=os.getpid(), files=[log])
        self.process(22, "git-remote", parent=21, files=[log])
        self.assertEqual(self.found(), [])
        self.process(23, "stranger", files=[log])
        self.assertEqual(self.found(), ["stranger (23)"])

    def test_a_closed_descriptor_does_not_hide_another_open_write(self):
        self.process(11, "loggerd", files=[(self.data / "media/closed", os.O_WRONLY),
                                          (self.data / "media/open", os.O_WRONLY)])
        (self.proc / "11/fdinfo/0").unlink()
        self.assertEqual(self.found(), ["loggerd (11)"])

    def test_names_what_to_stop(self):
        self.process(11, "loggerd", files=[(self.data / "media/log", os.O_WRONLY)])
        with patch("ground_control.writers.userdata_writers", return_value=self.found()):
            with self.assertRaisesRegex(ValueError, r"Stop what is still writing userdata: loggerd \(11\)"):
                require_writers_stopped(self.data)
