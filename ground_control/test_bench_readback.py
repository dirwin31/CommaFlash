import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from . import bench_readback
from .transaction import BootState, Journal, Phase, Transaction


class BenchReadbackTests(unittest.TestCase):
    def test_requires_the_original_boot_and_current_trial_before_reading(self):
        release = SimpleNamespace(model="comma mici", descriptor_sha256="b" * 64)
        with tempfile.TemporaryDirectory() as work:
            transaction = Transaction(Path(work), release, None)
            for phase, boot in (
                (Phase.ACTIVATION_READY, BootState("a", "a", "original")),
                (Phase.TRIAL, BootState("a", "a", "original")),
                (Phase.TRIAL, BootState("a", "b", "restarted-original")),
                (Phase.TRIAL, BootState("b", "b", "trial")),
            ):
                with self.subTest(phase=phase, boot=boot):
                    transaction.save(Journal("a" * 32, release.descriptor_sha256, release.model, "fixture-fs",
                                             "a", "b", "original", phase))
                    with (
                        patch.object(bench_readback, "hardware_model", return_value=release.model),
                        patch.object(bench_readback.slots, "boot_state", return_value=boot),
                        patch.object(bench_readback, "InactivePartitions") as layout,
                        patch.object(bench_readback.slots, "verify_selection") as selection,
                    ):
                        with self.assertRaisesRegex(ValueError, "scheduled trial on the original boot"):
                            bench_readback.capture_readback(release, "c" * 64, transaction.path)
                    layout.assert_not_called()
                    selection.assert_not_called()
