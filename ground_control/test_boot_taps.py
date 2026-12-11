"""Time early init's wait for the recovery taps."""

import subprocess
import tempfile
import time
import unittest
from pathlib import Path

INIT = Path(__file__).with_name("recovery") / "init"


class RecoveryTapTests(unittest.TestCase):
    def taps(self, count):
        source = INIT.read_text()
        function = source[source.index("recovery_taps() {"):source.index("normal_root_ready() {")]
        with tempfile.TemporaryDirectory() as work:
            if count is not None:
                counter = Path(work, "input0/device/touch_count")
                counter.parent.mkdir(parents=True)
                counter.write_text(f"{count}\n")
            script = function.replace("/sys/class/input", work) + "recovery_taps 40\n"
            started = time.monotonic()
            result = subprocess.run(["sh", "-c", script], timeout=30)
            return result.returncode == 0, time.monotonic() - started

    def test_only_a_touched_screen_delays_the_boot(self):
        for count, opens, shortest, longest in ((None, False, 0, 0.4), (0, False, 0.4, 2), (1, False, 3.5, 8),
                                                (5, True, 0, 0.4)):
            with self.subTest(count=count):
                opened, seconds = self.taps(count)
                self.assertEqual(opened, opens)
                self.assertTrue(shortest <= seconds < longest, seconds)
