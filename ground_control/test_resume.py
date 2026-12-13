import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from . import build_resume, install, resume
from .recovery import assets, install as recovery_install
from .testing import file_owner
from .transaction import BootState, Journal, Phase, Transaction


def journal(stage, phase):
    return Transaction(stage, None, None).save(
        Journal("id", "b" * 64, "comma mici", "fs", "a", "b", "boot", phase))


class ResumeTests(unittest.TestCase):
    def test_capsule_assembles_an_importable_screen_from_recovery_files(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            public_key = root / "release.pub.pem"
            public_key.write_bytes(b"fixture key")
            bare = root / install.RESUME_CAPSULE
            with patch.object(build_resume.subprocess, "run"):
                build_resume.build(bare, public_key)

            modules = root / "ground_control/recovery"
            modules.mkdir(parents=True)
            for name in ("assets.py", *assets.UI_MODULES):
                shutil.copyfile(assets.RECOVERY / name, modules / name)
            for name in (*assets.FONTS, "Inter-LICENSE.txt", "openpilot-LICENSE.txt", "screen.so"):
                (root / name).write_bytes(b"fixture screen asset")
            libraries = root / "resume-libraries"
            libraries.mkdir()
            for name, package in assets.LIBRARIES.items():
                (libraries / name).write_bytes(b"fixture screen library")
                (libraries / f"{package}-LICENSE.txt").write_bytes(b"fixture license")
            # The initramfs packer gives every file a zero mtime.
            for path in root.rglob("*"):
                if path.is_file():
                    os.utime(path, (0, 0))

            with patch.object(recovery_install, "trusted_file", return_value=bare.read_bytes()):
                capsule = root / "with-screen.pyz"
                capsule.write_bytes(recovery_install.resume_capsule(root))
            subprocess.run([sys.executable, "-I", "-c",
                            "import sys; sys.path.insert(0, sys.argv[1]); import ground_control.recovery.ui",
                            capsule], check=True)

    def test_only_an_unfinished_write_gets_the_progress_screen(self):
        for phase, running, screens in ((Phase.WRITE, "a", ["ResumeInstall"]), (Phase.ACTIVATE, "a", ["ResumeInstall"]),
                                        (Phase.TRIAL, "b", []), (Phase.ACTIVATE, "b", [])):
            with self.subTest(phase=phase, running=running), tempfile.TemporaryDirectory() as work:
                stage, shown = Path(work), []
                journal(stage, phase)
                with (
                    patch.object(resume.slots, "boot_state", return_value=BootState(running, running, "boot")),
                    patch.object(resume, "show_screen", side_effect=lambda job: shown.append(type(job).__name__) or True),
                    patch.object(resume, "resume_install") as headless,
                ):
                    resume.resume(stage, None, None)
                self.assertEqual(shown, screens)
                self.assertEqual(headless.called, not screens)

    def test_a_failed_first_boot_is_shown_or_left_paused(self):
        with tempfile.TemporaryDirectory() as work:
            stage = Path(work)
            journal(stage, Phase.TRIAL)
            failure = ValueError("StarPilot first boot did not reach a healthy offroad UI")
            with patch.object(resume, "resume_install", side_effect=failure):
                with patch.object(resume, "show_screen", return_value=True) as screen:
                    resume.resume(stage, None, None)
                self.assertIs(screen.call_args.args[0].error, failure)
                with patch.object(resume, "show_screen", return_value=False), self.assertRaises(ValueError):
                    resume.resume(stage, None, None)

    def test_resume_holds_the_staging_lock_while_writing(self):
        with tempfile.TemporaryDirectory() as work, file_owner(install):
            stage = Path(work)
            job = resume.ResumeInstall(stage, None, SimpleNamespace(abort=lambda: None))
            job.reboot = lambda: None
            with install.staging_lock(stage), self.assertRaises(BlockingIOError):
                job.abort()
            job.abort()

    def test_staging_lock_rejects_untrusted_owner(self):
        with tempfile.TemporaryDirectory() as work, file_owner(install, uid=1001):
            with self.assertRaisesRegex(ValueError, "Unsafe staging lock"), install.staging_lock(Path(work)):
                self.fail("Acquired an untrusted lock")
