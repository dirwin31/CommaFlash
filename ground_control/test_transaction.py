import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from .release import PARTITIONS, Image, Release
from .transaction import BootState, Phase, Transaction


class PowerCut(Exception):
    pass


class FixturePlatform:
    def __init__(self, root, cut=None, *, existing=False):
        self.root = root
        self.cut = cut
        self.boot = BootState("a", "a", "boot-1")
        self.ready = False
        self.launches = 0
        self.cleanups = 0
        self.userdata = root / "userdata"
        if not existing:
            self.userdata.mkdir()
            (self.userdata / "old").write_bytes(b"old")
            for name in PARTITIONS:
                (root / f"{name}_a").write_bytes(b"original OS")

    def interrupt(self, point):
        if self.cut == point:
            self.cut = None
            raise PowerCut(point)

    def model(self):
        return "comma mici"

    def filesystem_id(self):
        return "disk-id"

    def boot_state(self):
        return self.boot

    def preflight(self, release, journal):
        assert journal.target == "b"

    def prepare_write(self, release, journal):
        pass

    def make_unbootable(self, target):
        assert target == "b"
        self.interrupt("disable")

    def verify_unbootable(self, target):
        assert target == "b" and target != self.boot.selected

    def verify_activation_retry(self, target):
        self.verify_unbootable(target)

    def image_matches(self, slot, image):
        path = self.root / f"{image.name}_{slot}"
        return path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == image.raw_sha256

    def write_image(self, slot, image):
        path = self.root / f"{image.name}_{slot}"
        path.write_bytes(image.name.encode()[:1])
        self.interrupt("partial-write")
        path.write_bytes(image.name.encode())
        self.interrupt("full-write")

    def clean(self):
        self.cleanups += 1
        (self.userdata / "old").unlink(missing_ok=True)
        self.interrupt("cleanup")

    def install_checkout(self, release):
        (self.userdata / "openpilot").write_text(release.revision)
        self.interrupt("promotion")

    def select(self, target):
        self.interrupt("before-selection")
        self.boot = replace(self.boot, selected=target)
        self.interrupt("selection")

    def verify_selection(self, target):
        assert self.boot.selected == target

    def launch_trial(self, release, target):
        self.launches += 1
        self.interrupt("launch")

    def healthy(self, release):
        return self.ready

    def slot_successful(self, target):
        assert target == "b"
        return (self.root / "success").exists()

    def mark_successful(self, target):
        assert self.ready and target == "b"
        self.interrupt("before-success")
        (self.root / "success").touch()
        self.interrupt("success")

    def finish(self):
        self.interrupt("finish")


def fixture_release():
    images = tuple(Image(name, None, False, "", len(name), hashlib.sha256(name.encode()).hexdigest())
                   for name in PARTITIONS)
    return Release("a" * 64, "stable", "b" * 40, "1.2", None, 0, 0, images, model="comma mici")


class TransactionTests(unittest.TestCase):
    def test_rejects_other_model_variant_of_the_same_descriptor_before_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            platform = FixturePlatform(root, "disable")
            release = fixture_release()
            wrong_variant = replace(release, model="comma tici")
            transaction = Transaction(root, wrong_variant, platform)
            consent = (release.descriptor_sha256, platform.model(), platform.filesystem_id())
            with self.assertRaisesRegex(ValueError, "different comma model"):
                transaction.run(consent=consent)
            self.assertFalse(transaction.path.exists())

            transaction = Transaction(root, release, platform)
            with self.assertRaises(PowerCut):
                transaction.run(consent=consent)
            journal = transaction.path.read_bytes()
            with self.assertRaisesRegex(ValueError, "different comma model"):
                Transaction(root, wrong_variant, platform).run()
            self.assertEqual(transaction.path.read_bytes(), journal)
            self.assertEqual(list(root.glob("*_b")), [])

    def test_restarted_confirmation_requires_fresh_health_unless_slot_success_is_durable(self):
        for cut, trial_boot in (("before-success", "first-trial"), ("before-success", "second-trial"),
                                ("success", "first-trial"), ("success", "second-trial")):
            with self.subTest(cut=cut, trial_boot=trial_boot), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                platform = FixturePlatform(root, cut)
                release = fixture_release()
                worker = Transaction(root, release, platform)
                consent = (release.descriptor_sha256, platform.model(), platform.filesystem_id())
                self.assertEqual(worker.run(consent=consent), "reboot")
                platform.boot = BootState("b", "b", "first-trial")
                self.assertEqual(worker.run(), "waiting-for-health")
                platform.ready = True
                with self.assertRaises(PowerCut):
                    worker.run()
                self.assertEqual(worker.load().phase, Phase.CONFIRM)

                resumed = FixturePlatform(root, existing=True)
                resumed.boot = BootState("b", "b", trial_boot)
                worker = Transaction(root, release, resumed)
                if cut == "before-success":
                    self.assertEqual(worker.run(), "waiting-for-health")
                    self.assertEqual(resumed.launches, 1)
                    self.assertFalse(resumed.slot_successful("b"))
                    self.assertEqual(worker.load().trial_boot_id, trial_boot)
                    self.assertEqual(worker.load().attempts, 1 if trial_boot == "first-trial" else 2)
                    resumed.ready = True
                self.assertEqual(worker.run(), "complete")
                self.assertTrue(resumed.slot_successful("b"))
                if cut == "success":
                    self.assertEqual(resumed.launches, 0)
                    self.assertEqual(worker.load().attempts, 1)

    def test_cold_boot_can_retry_before_any_activation_attempt(self):
        class InterruptedTransaction(Transaction):
            def save(self, journal, **changes):
                saved = super().save(journal, **changes)
                if saved.phase == Phase.ACTIVATION_READY:
                    raise PowerCut("before activation was requested")
                return saved

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            platform = FixturePlatform(root)
            release = fixture_release()
            worker = InterruptedTransaction(root, release, platform)
            consent = (release.descriptor_sha256, platform.model(), platform.filesystem_id())
            with self.assertRaises(PowerCut):
                worker.run(consent=consent)
            saved = worker.load()
            self.assertEqual(saved.phase, Phase.ACTIVATION_READY)
            self.assertEqual(platform.boot.selected, "a")

            resumed = FixturePlatform(root, existing=True)
            resumed.boot = BootState("a", "a", "boot-after-cut")
            worker = Transaction(root, release, resumed)
            target = root / "boot_b"
            target.write_bytes(b"changed since preparation")
            with self.assertRaisesRegex(ValueError, "Inactive slot changed before activation"):
                worker.run()
            self.assertEqual(worker.load(), saved)
            self.assertEqual(resumed.boot.selected, "a")

            target.write_bytes(b"boot")
            self.assertEqual(worker.run(), "reboot")
            self.assertEqual(resumed.boot.selected, "b")
            self.assertEqual(resumed.cleanups, 0)
            self.assertEqual(worker.load().transaction_id, saved.transaction_id)
            self.assertEqual(worker.load().boot_id, "boot-after-cut")

    def test_power_cut_during_activation_disables_the_target_and_activates_again(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            platform = FixturePlatform(root, "before-selection")
            release = fixture_release()
            worker = Transaction(root, release, platform)
            consent = (release.descriptor_sha256, platform.model(), platform.filesystem_id())
            with self.assertRaises(PowerCut):
                worker.run(consent=consent)
            saved = worker.load()
            self.assertEqual(saved.phase, Phase.ACTIVATE)

            platform.boot = BootState("a", "a", "boot-after-cut")
            target = root / "boot_b"
            target.write_bytes(b"changed since preparation")
            with self.assertRaisesRegex(ValueError, "Inactive slot changed before activation"):
                worker.run()
            self.assertEqual(worker.load(), saved)
            self.assertEqual(platform.boot.selected, "a")

            target.write_bytes(b"boot")
            self.assertEqual(worker.run(), "reboot")
            self.assertEqual(platform.boot.selected, "b")
            self.assertEqual(platform.cleanups, 1)
            self.assertEqual((worker.load().phase, worker.load().retries), (Phase.TRIAL, 1))

    def test_activation_that_keeps_failing_stops_for_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            platform = FixturePlatform(root, "before-selection")
            release = fixture_release()
            worker = Transaction(root, release, platform)
            consent = (release.descriptor_sha256, platform.model(), platform.filesystem_id())
            with self.assertRaises(PowerCut):
                worker.run(consent=consent)
            for boot in range(3):
                platform.boot = BootState("a", "a", f"boot-after-cut-{boot}")
                platform.cut = "before-selection"
                with self.assertRaises(PowerCut):
                    worker.run()
            platform.boot = BootState("a", "a", "boot-after-the-last-cut")
            with self.assertRaisesRegex(ValueError, "interrupted too many times"):
                worker.run()
            self.assertEqual(platform.boot.selected, "a")

    def test_new_process_rewrites_partial_image_with_durable_intent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            code = """
import os
import sys
from pathlib import Path
from ground_control.test_transaction import FixturePlatform, fixture_release
from ground_control.transaction import Transaction

class Cut(FixturePlatform):
    def interrupt(self, point):
        if point == "partial-write":
            os._exit(31)

root = Path(sys.argv[1])
platform = Cut(root)
release = fixture_release()
consent = (release.descriptor_sha256, platform.model(), platform.filesystem_id())
Transaction(root, release, platform).run(consent=consent)
"""
            result = subprocess.run([sys.executable, "-c", code, directory], check=False, timeout=10)
            self.assertEqual(result.returncode, 31)
            self.assertEqual((root / "xbl_b").read_bytes(), b"x")
            self.assertTrue((root / "userdata/old").is_file())

            recovered = FixturePlatform(root, existing=True)
            recovered.boot = BootState("a", "a", "boot-after-cut")
            release = fixture_release()
            worker = Transaction(root, release, recovered)
            self.assertEqual(worker.load().phase, Phase.WRITE)
            self.assertEqual(worker.run(), "reboot")
            self.assertEqual((root / "xbl_b").read_bytes(), b"xbl")
            self.assertEqual(recovered.boot_state().selected, "b")
            self.assertFalse((root / "userdata/old").exists())
            for name in PARTITIONS:
                self.assertEqual((root / f"{name}_a").read_bytes(), b"original OS")

    def test_power_cuts_and_resume(self):
        for cut in ("disable", "partial-write", "full-write", "cleanup", "promotion", "selection", "launch",
                    "success", "finish"):
            with self.subTest(cut=cut), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                platform = FixturePlatform(root, cut)
                release = fixture_release()
                worker = Transaction(root, release, platform)
                calls = [0]

                def run(**kwargs):
                    try:
                        return worker.run(**kwargs)
                    except PowerCut:
                        calls[0] += 1
                        return worker.run()

                consent = (release.descriptor_sha256, platform.model(), platform.filesystem_id())
                self.assertEqual(run(consent=consent), "reboot")
                self.assertEqual(platform.boot_state().selected, "b")
                self.assertEqual(run(), "reboot")
                platform.boot = BootState("b", "b", "boot-2")
                self.assertEqual(run(), "waiting-for-health")
                self.assertFalse((root / "success").exists())
                platform.ready = True
                self.assertEqual(run(), "complete")
                self.assertEqual(run(), "complete")
                self.assertEqual(calls[0], 1)
                self.assertTrue((root / "success").exists())
                self.assertEqual(worker.load().phase, Phase.DONE)
                self.assertEqual((platform.userdata / "openpilot").read_text(), release.revision)
                self.assertFalse((platform.userdata / "old").exists())
                for name in PARTITIONS:
                    self.assertEqual((root / f"{name}_a").read_bytes(), b"original OS")

    def test_fallback_and_invalid_journal_hold_for_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            platform = FixturePlatform(root)
            release = fixture_release()
            worker = Transaction(root, release, platform)
            with self.assertRaisesRegex(ValueError, "Consent"):
                worker.run(consent=("wrong", platform.model(), platform.filesystem_id()))
            self.assertFalse(worker.path.exists())
            worker.run(consent=(release.descriptor_sha256, platform.model(), platform.filesystem_id()))
            platform.boot = BootState("a", "a", "boot-2")
            with self.assertRaisesRegex(ValueError, "Recovery required"):
                worker.run()
            self.assertEqual(worker.load().phase, Phase.TRIAL)
            worker.path.write_text(json.dumps({"phase": "unrecognized"}))
            with self.assertRaises(ValueError):
                worker.run()
            self.assertEqual(platform.launches, 0)
