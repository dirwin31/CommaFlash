import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from ground_control.recovery.ui import Slide
from ground_control.recovery.install import Cancellation, InstallCancelled
from ground_control.recovery.network import parse_scan, psk_for
from ground_control.recovery.provision import Phase, RecoveryPreparation, PinnedRelease
from ground_control.test_transaction import fixture_release


class FixtureStorage:
    def __init__(self, directory, interrupt):
        self.root = directory
        self.interrupt = interrupt
        self.format_count = 0

    def model(self):
        return "comma mici"

    def partition_identity(self):
        return "userdata-guid"

    def preflight(self):
        pass

    def retain_in_recovery(self):
        (self.root / "pending").touch()

    def cannot_mount_userdata(self):
        return not (self.root / "filesystem").exists()

    def already_formatted(self, filesystem):
        return not self.cannot_mount_userdata() and (self.root / "filesystem").read_text() == filesystem

    def format(self, filesystem):
        self.format_count += 1
        (self.root / "filesystem").write_text(filesystem)
        if self.interrupt:
            self.interrupt = False
            raise InterruptedError("power cut after format")

    def mount(self, filesystem):
        assert self.already_formatted(filesystem)
        return self.root


class RecoveryTests(unittest.TestCase):
    def test_cancellation_closes_at_the_commit_boundary(self):
        aborted = Cancellation()
        aborted.cancel()
        with self.assertRaises(InstallCancelled):
            aborted.commit()
        committed = Cancellation()
        committed.commit()
        self.assertFalse(committed.available())
        committed.cancel()
        committed.check()
    def test_consent_requires_a_continuous_full_slide(self):
        track = (10, 100, 230, 140)
        slider = Slide()
        self.assertFalse(slider.update(1, 210, 120, track))
        self.assertFalse(slider.update(3, 220, 120, track))
        self.assertFalse(slider.update(1, 15, 120, track))
        self.assertFalse(slider.update(3, 220, 120, track))
        self.assertFalse(slider.update(1, 15, 120, track))
        self.assertFalse(slider.update(2, 195, 98, track))
        self.assertFalse(slider.update(3, 220, 120, track))
        self.assertFalse(slider.update(1, 15, 120, track))
        self.assertFalse(slider.update(2, 200, 120, track))
        self.assertTrue(slider.update(3, 220, 120, track))
        self.assertFalse(slider.update(3, 220, 120, track))

    def test_parse_scan_with_binary_names_duplicate_signals_and_unsupported_modes(self):
        scan = (b"bssid\tfrequency\tsignal level\tflags\tssid\n"
                b"a\t2437\t-31\t[WPA2-PSK-CCMP][ESS]\tMy\\x20Network\n"
                b"b\t2437\t-51\t[WPA2-PSK-CCMP][ESS]\tMy Network\n"
                b"c\t2437\t-55\t[RSN-EAP-CCMP][ESS]\tBusiness\n"
                b"d\t2437\t-52\t[ESS]\tGuest\\xff\n")
        result = parse_scan(scan)
        self.assertEqual([(item.ssid, item.security, item.signal) for item in result],
                         [(b"My Network", "WPA2 Personal", -31), (b"Guest\xff", "Open", -52)])
        self.assertEqual(psk_for(b"IEEE", "password"),
                         "f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e")

    def test_reformat_resume_and_artifact_retry_keep_release_and_uuid(self):
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            storage = FixtureStorage(directory, interrupt=True)
            prepared = []
            release = replace(fixture_release(), recovery=True)
            pinned = PinnedRelease(release, b"descriptor", b"s" * 64)

            def prepare(mount, pinned):
                prepared.append(pinned.revision)
                if len(prepared) == 1:
                    raise TimeoutError("Wi-Fi interrupted")
                (mount / "prepared").write_text(pinned.revision)

            transaction = RecoveryPreparation(directory, storage, prepare)
            with self.assertRaisesRegex(ValueError, "Missing consent"):
                transaction.run(pinned)
            consent = (release.descriptor_sha256, storage.model(), storage.partition_identity(), "reformat-userdata")
            with self.assertRaises(InterruptedError):
                transaction.run(pinned, consent=consent)
            self.assertEqual((directory / "pinned-release").read_bytes(), b"s" * 64 + b"descriptor")
            original = transaction.load()
            self.assertEqual(original.phase, Phase.FORMAT)

            with self.assertRaisesRegex(ValueError, "release or partition changed"):
                transaction.run(replace(pinned, release=replace(release, descriptor_sha256="c" * 64)))
            with self.assertRaises(TimeoutError):
                transaction.run(pinned)
            self.assertEqual(transaction.load().phase, Phase.PREPARE)
            self.assertEqual(transaction.run(pinned), directory)
            self.assertEqual(transaction.load().phase, Phase.READY)
            self.assertEqual(transaction.load().filesystem, original.filesystem)
            self.assertEqual(storage.format_count, 1)
            self.assertEqual((directory / "prepared").read_text(), release.revision)
