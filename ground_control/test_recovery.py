import tempfile
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ground_control.recovery import install as recovery_install
from ground_control.recovery import service, storage as recovery_storage
from ground_control.recovery.ui import Screen, Slide
from ground_control.recovery.install import Cancellation, InstallCancelled
from ground_control.recovery.network import parse_scan, psk_for
from ground_control.recovery.provision import Phase, Plan, RecoveryPreparation, PinnedRelease
from ground_control.test_transaction import fixture_release
from ground_control.transaction import BootState, Journal, Phase as InstallPhase, Transaction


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
    def test_signed_stack_can_start_networking_without_either_system(self):
        recovery = service.Recovery("comma mici")
        with (
            patch.object(service, "partitions", return_value={}),
            patch.object(service, "setup_firmware"),
            patch.object(service, "running_slot", return_value="a"),
            patch.object(service.modem, "collect") as collect,
            patch.object(service.modem, "start") as start,
            patch.object(recovery.wifi, "start") as wifi,
            patch.object(recovery, "cached_stack", side_effect=[True, False]),
        ):
            recovery.start()
            collect.assert_not_called()
            start.assert_called_once_with({})
            wifi.assert_called_once_with()
            recovery.start()
            collect.assert_called_once_with({}, ("a", "b"))

    def test_invalid_cache_does_not_replace_an_existing_runtime(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            stack = root / "existing"
            stack.mkdir()
            (stack / "keep").touch()
            with (
                patch.object(service.modem, "STACK", stack),
                patch.object(service, "recoverable_cache", return_value=nullcontext(root / "ground-control")),
                patch.object(service.wifi_cache, "load", return_value=b"bad archive"),
            ):
                self.assertFalse(service.Recovery("comma mici").cached_stack())
            self.assertTrue((stack / "keep").exists())
            self.assertEqual(list(root.iterdir()), [stack])

    def test_a_new_writer_prevents_writable_userdata_mount(self):
        fs_id = "a8856110-928f-4a6c-acdd-b67f4ad155f2"
        partition = SimpleNamespace(path=Path("/dev/userdata"), start=512, size=8192)
        guard = Mock(side_effect=ValueError("Something started writing"))
        with (
            tempfile.TemporaryDirectory() as work,
            patch.object(recovery_storage, "partition_named", return_value=partition),
            patch.object(recovery_storage, "blkid", return_value=fs_id),
            patch.object(recovery_storage.os, "geteuid", return_value=0),
            patch.object(recovery_storage, "independent_recovery", return_value=True),
            patch.object(recovery_storage.subprocess, "run") as mount,
        ):
            storage = recovery_storage.RecoveryStorage("comma mici", guard, Path(work))
            storage.live_mount = Path(work, "data")
            with self.assertRaisesRegex(ValueError, "Something started writing"):
                storage.mount(fs_id)
            guard.assert_called_once_with()
            mount.assert_not_called()

    def test_a_new_writer_prevents_creating_and_mounting_recording_path(self):
        guard = Mock(side_effect=ValueError("Something started writing"))
        with (
            tempfile.TemporaryDirectory() as work,
            patch.object(recovery_storage, "recording_identity", return_value="recording-id"),
            patch.object(recovery_storage.subprocess, "run") as mount,
        ):
            root = Path(work)
            with self.assertRaisesRegex(ValueError, "Something started writing"):
                recovery_storage.mount_recordings(root, "recording-id", guard)
            self.assertFalse((root / "media").exists())
            mount.assert_not_called()

    def test_startup_offers_saved_install_before_wifi(self):
        for saved in ((fixture_release(), "review", ""), None):
            with self.subTest(saved=saved is not None):
                backend = Mock()
                backend.saved_install.return_value = saved
                backend.wifi.scan.return_value = []
                screen = Screen(SimpleNamespace(width=536, height=240), backend, "interrupted-install")
                self.addCleanup(screen.executor.shutdown)
                screen.begin()
                screen.task.result(timeout=3)
                screen.poll_job()
                if saved is not None:
                    self.assertEqual(screen.stage, "review")
                    self.assertTrue(screen.offline)
                    backend.start.assert_not_called()
                    backend.wifi.scan.assert_not_called()
                    backend.install.assert_not_called()
                else:
                    screen.task.result(timeout=3)
                    screen.poll_job()
                    self.assertEqual(screen.stage, "networks")
                    backend.start.assert_called_once_with()
                    backend.wifi.scan.assert_called_once_with()

    def test_offline_resume_requires_committed_staging_and_the_same_signed_release(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            cache = root / "cache"
            cache.mkdir()
            stage = root / ".ground-control"
            stage.mkdir()
            release = fixture_release()
            pinned = PinnedRelease(release, b"descriptor", b"s" * 64)
            pinned.save(stage / "pinned-release")
            (stage / "wifi.nmconnection").write_bytes(b"test profile")
            model = "comma mici"
            filesystem = "a8856110-928f-4a6c-acdd-b67f4ad155f2"
            storage = SimpleNamespace(probe_userdata=lambda: nullcontext(root), partition_identity=lambda: "userdata-guid",
                                      partition=SimpleNamespace(path=Path("/dev/test")))
            installer = recovery_install.RecoveryInstaller(model)
            prepare = RecoveryPreparation(cache, storage, None)
            incomplete = Plan(release.descriptor_sha256, release.channel, model, "userdata-guid", filesystem, Phase.PREPARE)
            with (
                patch.object(recovery_install, "RecoveryStorage", return_value=storage),
                patch.object(recovery_install, "private_stage", return_value=stage),
                patch.object(recovery_install, "trusted_file", side_effect=lambda path, _: path.read_bytes()),
                patch.object(recovery_install, "blkid", return_value=filesystem),
            ):
                self.assertFalse(installer.can_resume_offline(pinned, cache))
                prepare.save(incomplete)
                self.assertFalse(installer.can_resume_offline(pinned, cache))
                prepare.save(replace(incomplete, phase=Phase.READY))
                self.assertTrue(installer.can_resume_offline(pinned, cache))
                prepare.path.unlink()
                transaction = Transaction(stage, release, None)
                transaction.save(Journal("id", release.descriptor_sha256, model, "fs", "a", "b", "boot", InstallPhase.WRITE))
                self.assertTrue(installer.can_resume_offline(pinned, cache))
                (stage / "pinned-release").write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "pin different releases"):
                    installer.can_resume_offline(pinned, cache)

    def test_trial_review_allows_only_same_boot_activation_retry_on_the_original_slot(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            cache = root / "cache"
            cache.mkdir()
            stage = root / ".ground-control"
            stage.mkdir()
            (cache / "pending").write_bytes(b"trial-a\n")
            (cache / "recording-volume").write_bytes(b"\n")
            release = fixture_release()
            pinned = PinnedRelease(release, b"descriptor", b"s" * 64)
            model = "comma mici"
            storage = SimpleNamespace(probe_userdata=lambda: nullcontext(root), partition_identity=lambda: "userdata-guid",
                                      cannot_mount_userdata=lambda: False)
            installer = recovery_install.RecoveryInstaller(model)
            transaction = Transaction(stage, release, None)
            journal = Journal("id", release.descriptor_sha256, model, "fs", "b", "a", "boot", InstallPhase.ACTIVATE)
            with (
                patch.object(recovery_install, "RecoveryStorage", return_value=storage),
                patch.object(recovery_install, "private_stage", return_value=stage),
                patch.object(recovery_install, "trusted_file", side_effect=lambda path, _: path.read_bytes()),
                patch.object(recovery_install, "recording_identity", return_value=""),
                patch.object(recovery_install, "verify_recording_mount"),
                patch.object(recovery_install, "InactivePartitions"),
                patch.object(recovery_install.slots, "boot_state") as boot,
            ):
                transaction.save(journal)
                boot.return_value = BootState("b", "b", "boot")
                self.assertEqual(installer.inspect(pinned, cache).target, "a")
                for invalid in (b"trial-a", b"trial-a\ninvalid\n", b"trial-a\n\n", b"prepare\x00\n"):
                    (cache / "pending").write_bytes(invalid)
                    with self.assertRaisesRegex(ValueError, "Invalid recovery marker"):
                        installer.inspect(pinned, cache)
                (cache / "pending").write_bytes(b"trial-a\n")
                boot.return_value = BootState("b", "b", "next-boot")
                with self.assertRaisesRegex(ValueError, "trial slot is no longer selected"):
                    installer.inspect(pinned, cache)
                transaction.save(journal, phase=InstallPhase.TRIAL)
                boot.return_value = BootState("b", "b", "boot")
                with self.assertRaisesRegex(ValueError, "trial slot is no longer selected"):
                    installer.inspect(pinned, cache)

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
        self.assertFalse(slider.update(2, 195, 60, track))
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
