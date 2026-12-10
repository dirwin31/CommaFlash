import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path

from .trial import TrialSignal


@unittest.skipUnless(sys.platform == "linux", "Linux Unix socket credentials")
class TrialTests(unittest.TestCase):
    def test_accepts_only_a_credentialed_matching_notification(self):
        with tempfile.TemporaryDirectory() as work, TrialSignal(os.geteuid(), os.getegid(), Path(work, "run")) as trial:
            self.assertFalse(trial.confirmed())
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as process:
                process.sendto(b"invalid" * 10, str(trial.path))
                self.assertFalse(trial.confirmed(1))
                process.sendto(trial.token, str(trial.path))
                self.assertTrue(trial.confirmed(1))
