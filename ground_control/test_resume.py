import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from . import install, resume
from .transaction import BootState, Journal, Phase, Transaction


def journal(stage, phase):
    return Transaction(stage, None, None).save(
        Journal("id", "b" * 64, "comma mici", "fs", "a", "b", "boot", phase))


class ResumeTests(unittest.TestCase):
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
        with tempfile.TemporaryDirectory() as work:
            stage = install.private_stage(Path(work))
            job = resume.ResumeInstall(stage, None, SimpleNamespace(abort=lambda: None))
            job.reboot = lambda: None
            with install.staging_lock(stage), self.assertRaises(BlockingIOError):
                job.abort()
            job.abort()
