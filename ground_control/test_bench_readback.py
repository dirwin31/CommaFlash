import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from . import bench_readback
from .bench import qualification_preservation
from .release import PARTITIONS
from .transaction import BootState, Journal, Phase, Transaction


class BenchReadbackTests(unittest.TestCase):
    def test_requires_the_original_boot_and_current_trial_before_reading(self):
        release = SimpleNamespace(model="comma mici", descriptor_sha256="b" * 64, channel="stable", revision="a" * 40)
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

    def test_preservation_requires_recovery_and_an_original_slot_baseline(self):
        release = SimpleNamespace(model="comma mici", descriptor_sha256="b" * 64, channel="stable", revision="a" * 40)
        for recovery, selected, message in (
            (False, "a", "requires independent recovery"),
            (True, "b", "requires the original slot to be selected"),
        ):
            with (
                self.subTest(recovery=recovery, selected=selected),
                patch.object(bench_readback, "independent_recovery", return_value=recovery),
                patch.object(bench_readback, "hardware_model", return_value=release.model),
                patch.object(bench_readback.slots, "boot_state", return_value=BootState("a", selected, "fixture")),
                patch.object(bench_readback, "protected_layout") as layout,
            ):
                with self.assertRaisesRegex(ValueError, message):
                    bench_readback.capture_preservation(release, "c" * 64)
                layout.assert_not_called()

    def test_comparison_requires_same_boot_with_complete_unchanged_partitions(self):
        pointer = {"revision": "a" * 40, "descriptor_sha256": "b" * 64, "installer_sha256": "c" * 64}
        publication = SimpleNamespace(pointer=pointer, recovery=True, variants={"comma mici": SimpleNamespace(channel="stable")})
        labels = (*(f"{name}_b" for name in PARTITIONS), "persist")
        baseline = {
            **pointer, "schema": 1, "model": "comma mici", "channel": "stable",
            "boot_id": "150e5c80-e741-4d34-9113-3d518c7d153b", "running_slot": "b", "selected_slot": "b",
            "transaction_id": None,
            "partitions": {label: {"parent": "sda", "start_bytes": position * 512, "bytes": 512, "sha256": "d" * 64}
                           for position, label in enumerate(labels, 1)},
        }
        trial = {**baseline, "selected_slot": "a", "transaction_id": "e" * 32}
        with tempfile.TemporaryDirectory() as work:
            before, after = Path(work, "baseline.json"), Path(work, "trial.json")
            before.write_text(json.dumps(baseline))
            after.write_text(json.dumps(trial))
            verified = qualification_preservation(publication, before, after)
            self.assertEqual(verified["baseline_sha256"], hashlib.sha256(before.read_bytes()).hexdigest())
            self.assertEqual(verified["trial_capture_sha256"], hashlib.sha256(after.read_bytes()).hexdigest())
            for fields, value, message in (
                (("boot_id",), "250e5c80-e741-4d34-9113-3d518c7d153b", "same recovery boot"),
                (("selected_slot",), "b", "scheduled inactive trial"),
                (("installer_sha256",), "f" * 64, "exact signed release and installer"),
                (("transaction_id",), None, "Invalid partition preservation transaction"),
                (("partitions", "persist", "sha256"), "e" * 64, "persist changed"),
                (("partitions", "system_b", "start_bytes"), 512, "system_b changed"),
                (("partitions", "system_b", "bytes"), True, "Invalid geometry"),
            ):
                with self.subTest(fields=fields):
                    changed = copy.deepcopy(trial)
                    entry = changed
                    for key in fields[:-1]:
                        entry = entry[key]
                    entry[fields[-1]] = value
                    after.write_text(json.dumps(changed))
                    with self.assertRaisesRegex(ValueError, message):
                        qualification_preservation(publication, before, after)
            incomplete = copy.deepcopy(trial)
            del incomplete["partitions"]["persist"]
            after.write_text(json.dumps(incomplete))
            with self.assertRaisesRegex(ValueError, "entire original slot and persist"):
                qualification_preservation(publication, before, after)
