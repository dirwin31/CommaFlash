import contextlib
import hashlib
import os
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from . import install, mounted, userdata
from .install import InstallFiles, NativePlatform
from .recovery import install as recovery_install
from .recovery.install import Cancellation
from .release import PARTITIONS, Image, Release, atomic_file, git
from .transaction import BootState, Journal, Phase, Transaction


def fixture_capsule(path):
    with zipfile.ZipFile(path, "w") as capsule:
        for name in install.RESUME_MEMBERS:
            capsule.writestr(name, b"fixture")


class FixturePartitions:
    def __init__(self, directory, target):
        self.directory = directory
        self.target = target

    def check(self):
        pass

    def image_matches(self, slot, image):
        assert slot == self.target
        return (self.directory / f"{slot}-{image.name}").read_bytes() == image.name.encode()

    def write_image(self, slot, image, path, guard):
        assert slot == self.target
        guard()
        (self.directory / f"{slot}-{image.name}").write_bytes(path.read_bytes())


@unittest.skipUnless(sys.platform == "linux" and os.geteuid() == 0, "Linux root ownership and mount boundary checks")
class InstallTests(unittest.TestCase):
    def test_recovery_rejects_another_model_before_opening_writable_storage(self):
        pinned = SimpleNamespace(release=SimpleNamespace(recovery=True, trial_protocol=1, model="comma tici"))
        worker = recovery_install.RecoveryInstaller("comma mici")
        with patch.object(recovery_install, "recoverable_cache") as cache:
            with self.assertRaisesRegex(ValueError, "different comma model"):
                worker.review(pinned)
            with self.assertRaisesRegex(ValueError, "different comma model"):
                worker.run(pinned, None, None, None, Cancellation())
            cache.assert_not_called()

    def test_a_new_writer_after_input_verification_preserves_the_launcher_and_marker(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            files = InstallFiles(root, install.private_stage(root))
            files.launcher.write_bytes(install.NORMAL_LAUNCHER)
            marker = root / "pending"
            worker = NativePlatform(files, marker)
            admitted = True

            def verify(_):
                nonlocal admitted
                admitted = False

            def check():
                if not admitted:
                    raise ValueError("Something started writing")

            with patch.object(files, "verify_staged", side_effect=verify), patch.object(worker, "check_writers", check):
                with self.assertRaisesRegex(ValueError, "Something started writing"):
                    worker.prepare_write(None, None)
            self.assertEqual(files.launcher.read_bytes(), install.NORMAL_LAUNCHER)
            self.assertFalse(marker.exists())

    def test_promotion_stops_on_a_new_writer_and_resumes_from_the_same_stage(self):
        for boundary in ("ownership walk", "rename", "profile restoration"):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                stage = install.private_stage(root)
                files = InstallFiles(root, stage)
                files.staged_checkout.mkdir()
                (files.staged_checkout / "fixture").write_text("checkout fixture")
                files.profile.write_bytes(b"profile fixture")
                worker = NativePlatform(files)
                allowed_checks = 2 if boundary == "profile restoration" else 1
                checks = [None] * allowed_checks + [ValueError("Something started writing")]
                clock = [0, 3] if boundary == "ownership walk" else [0, 0]
                with (
                    patch.object(install, "verify_trial_support"),
                    patch.object(install.time, "monotonic", side_effect=clock),
                    patch.object(worker, "check_writers", side_effect=checks) as guard,
                ):
                    with self.assertRaisesRegex(ValueError, "Something started writing"):
                        worker.install_checkout(None)
                    self.assertEqual(guard.call_count, allowed_checks + 1)
                self.assertEqual(files.checkout.exists(), boundary == "profile restoration")
                self.assertEqual(files.staged_checkout.exists(), boundary != "profile restoration")
                profile = root / "etc/NetworkManager/system-connections/ground-control.nmconnection"
                self.assertFalse(profile.exists())
                private = os.umask(0o077)
                try:
                    with patch.object(install, "verify_trial_support"), patch.object(worker, "check_writers"):
                        worker.install_checkout(None)
                finally:
                    os.umask(private)
                for parent, mode in (("etc", 0o755), ("etc/NetworkManager", 0o755),
                                     ("etc/NetworkManager/system-connections", 0o700)):
                    self.assertEqual((root / parent).stat().st_mode & 0o777, mode)
                self.assertFalse(files.staged_checkout.exists())
                self.assertEqual((files.checkout / "fixture").read_text(), "checkout fixture")
                self.assertEqual(profile.read_bytes(), b"profile fixture")

    def test_trial_confirmation_requires_the_private_restored_profile(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            files = InstallFiles(root, install.private_stage(root))
            expected = b"staged profile"
            atomic_file(files.profile, lambda output: output.write(expected))
            restored = files.installed_profile
            restored.parent.mkdir(parents=True)
            worker = NativePlatform(files)
            with patch.object(install.slots, "mark_successful") as mark:
                with self.assertRaisesRegex(ValueError, "Could not read"):
                    worker.mark_successful("b")
                restored.symlink_to(files.profile)
                with self.assertRaisesRegex(ValueError, "Could not read"):
                    worker.mark_successful("b")
                atomic_file(restored, lambda output: output.write(b"changed profile"))
                with self.assertRaisesRegex(ValueError, "Retained Wi-Fi profile changed"):
                    worker.mark_successful("b")
                atomic_file(restored, lambda output: output.write(expected))
                restored.chmod(0o644)
                with self.assertRaisesRegex(ValueError, "permissions are unsafe"):
                    worker.mark_successful("b")
                restored.chmod(0o600)
                worker.trial = SimpleNamespace(healthy=lambda: False)
                with self.assertRaisesRegex(ValueError, "trial UI is no longer healthy"):
                    worker.mark_successful("b")
                mark.assert_not_called()
                worker.trial.healthy = lambda: True
                worker.mark_successful("b")
                mark.assert_called_once_with("b")

    def test_completed_install_can_resume_each_side_of_launcher_handoff(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            stage = install.private_stage(root)
            files = InstallFiles(root, stage)
            transaction = Transaction(stage, None, None)
            transaction.save(Journal("completed", "b" * 64, "comma mici", "fixture-fs", "a", "b", "fixture-boot",
                                     Phase.DONE))
            for name in ("resume.pyz", "pinned-release", "channel", "wifi.nmconnection", "system"):
                (stage / name).write_bytes(b"fixture")
            files.install_handoff()
            with install.staging_lock(stage), patch.object(files, "finish_handoff", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    files.finalize()
            self.assertEqual(files.launcher.read_bytes(), install.STAGE_LAUNCHER)
            self.assertTrue((stage / "resume.pyz").is_file())
            self.assertTrue((stage / "pinned-release").is_file())
            self.assertFalse((stage / "wifi.nmconnection").exists())
            self.assertFalse((stage / "system").exists())

            with install.staging_lock(stage), patch.object(files, "cleanup_completed", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    files.finalize()
            self.assertTrue(files.completed_handoff())
            (stage / "channel").unlink()
            (stage / "pinned-release").unlink()

            assets = root / "assets"
            assets.mkdir()
            (assets / "release-url").write_text("https://example.org/ground-control\n")
            fixture_capsule(assets / "resume.pyz")
            selected = SimpleNamespace(trial_protocol=1, channel="testing")
            with (
                patch.object(userdata, "DATA", root),
                patch.object(mounted, "hardware_model", return_value="comma mici"),
                patch.object(mounted, "fetch_release", return_value=(selected, b"new release", b"signature")) as fetch,
                patch.object(mounted.MountedInstaller, "inspect", return_value="review"),
                patch.object(mounted, "stage_release", side_effect=InterruptedError),
            ):
                worker = mounted.MountedInstaller(assets)
                self.assertEqual(worker.select("testing"), (selected, "review", ""))
                self.assertEqual(fetch.call_args.args[2:], ("testing", "comma mici"))
                worker.profile = b"new profile"
                with install.staging_lock(stage), self.assertRaises(InterruptedError):
                    worker.run_install(root, stage, "review", lambda *_: None, Cancellation())
            self.assertFalse(transaction.path.exists())
            self.assertEqual((stage / "pinned-release").read_bytes(), b"signaturenew release")
            self.assertEqual((stage / "channel").read_text(), "testing\n")
            self.assertEqual(files.launcher.read_bytes(), install.NORMAL_LAUNCHER)

    def test_giving_up_restores_the_launcher_only_while_userdata_is_untouched(self):
        for original in (b"#!/bin/sh\nexec old-software\n", None):
            with self.subTest(original=original), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                stage = install.private_stage(root)
                files = InstallFiles(root, stage)
                if original is not None:
                    install.executable(files.launcher, original)
                (stage / "system").write_bytes(b"download")
                files.install_handoff()
                files.install_handoff()  # Resuming repeats this and must keep the first copy.
                transaction = Transaction(stage, None, None)
                journal = transaction.save(Journal("id", "b" * 64, "comma mici", "fs", "a", "b", "boot", Phase.CLEAN))
                with self.assertRaisesRegex(ValueError, "has to finish"):
                    files.abort()
                self.assertEqual(files.launcher.read_bytes(), install.STAGE_LAUNCHER)

                transaction.save(journal, phase=Phase.WRITE)
                files.abort()
                self.assertEqual(files.launcher.read_bytes() if original else files.launcher.exists(),
                                 original or False)
                self.assertFalse((stage / "system").exists())
                self.assertFalse(transaction.path.exists())

    def test_leaving_the_installer_discards_downloads_that_never_started(self):
        with tempfile.TemporaryDirectory() as work:
            stage = install.private_stage(Path(work))
            (stage / "system").write_bytes(b"download")
            installer = mounted.MountedInstaller.__new__(mounted.MountedInstaller)
            installer.locks, installer.stage = contextlib.ExitStack(), stage
            installer.locks.enter_context(install.staging_lock(stage, install.INSTALLER_LOCK))
            with self.assertRaises(BlockingIOError), install.staging_lock(stage, install.INSTALLER_LOCK):
                self.fail("A resume worker did not wait for the installer")
            installer.close()
            self.assertFalse((stage / "system").exists())
            with install.staging_lock(stage, install.INSTALLER_LOCK):
                (stage / "system").write_bytes(b"started")
                (stage / "transaction.json").write_bytes(b"{}")
            installer.close()
            self.assertTrue((stage / "system").exists())

    def test_busy_installer_keeps_agnos_awake(self):
        with tempfile.TemporaryDirectory() as work:
            watchdog = Path(work, "power_watchdog")
            before = time.monotonic()
            with install.keep_awake(watchdog):
                pass
            self.assertGreaterEqual(float(watchdog.read_text()), before)
            self.assertEqual(watchdog.stat().st_mode & 0o777, 0o666)
            watchdog.write_text("0" * 40)
            with install.keep_awake(watchdog):
                pass
            self.assertGreaterEqual(float(watchdog.read_text()), before)

    def test_staging_lock_blocks_competing_preparation(self):
        with tempfile.TemporaryDirectory() as work:
            stage = Path(work)
            with install.staging_lock(stage):
                install.discard_uncommitted_stage(stage)
                with self.assertRaises(BlockingIOError), install.staging_lock(stage):
                    self.fail("Concurrent preparation was allowed")
            with install.staging_lock(stage):
                self.assertTrue((stage / install.STAGING_LOCK).is_file())
    def test_native_adapter_closes_a_resumable_file_backed_install(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work, "data")
            root.mkdir()
            stage = install.private_stage(root)
            checkout = stage / "checkout"
            checkout.mkdir()
            git(checkout, "init", "--template=", "-q", "-b", "stable")
            (checkout / "launch_openpilot.sh").write_text("#!/bin/sh\n")
            (checkout / "launch_openpilot.sh").chmod(0o755)
            (checkout / "launch_chffrplus.sh").write_text("function ground_control_trial { :; }\n")
            ui = checkout / "openpilot/selfdrive/ui/ui.py"
            ui.parent.mkdir(parents=True)
            ui.write_text("def after_trial_frame(): pass\n")
            git(checkout, "add", ".")
            git(checkout, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "Fixture")
            revision = git(checkout, "rev-parse", "HEAD").strip().decode()
            images = tuple(Image(name, None, False, "", len(name), hashlib.sha256(name.encode()).hexdigest())
                           for name in PARTITIONS)
            for name in PARTITIONS:
                (stage / name).write_bytes(name.encode())
                (Path(work) / f"a-{name}").write_bytes(b"active OS")
                (Path(work) / f"b-{name}").write_bytes(b"old")
            release = Release("b" * 64, "stable", revision, "20.8.3", None, 0, 0, images, True, 1, model="comma mici")
            (root / "old-recording").write_text("erase")
            fixture_capsule(stage / "resume.pyz")
            (stage / "wifi.nmconnection").write_bytes(b"profile fixture")
            other = Path(work, "persist")
            other.write_bytes(b"identity")
            (root / "symlink").symlink_to(other)
            fd = os.open(root, userdata.DIRECTORY)
            try:
                actual_mount = userdata.fd_mount(fd)
            finally:
                os.close(fd)
            mounts = {root: userdata.Mount(actual_mount, "1:1", "ext4", "/dev/userdata")}
            volume = SimpleNamespace(path=Path("/dev/userdata"), start=4096, size=4096)
            files = InstallFiles(root, stage)
            marker = Path(work, "pending")
            slot = {"running": "a", "selected": "a", "boot_id": "boot-1"}

            class FakeTrial:
                process = SimpleNamespace(poll=lambda: None)

                def start(self):
                    self.ready = True

                def healthy(self):
                    return self.ready

            with (
                patch.object(userdata, "DATA", root),
                patch.object(userdata, "mounts_at_userdata", return_value=mounts),
                patch.object(install, "partition_named", return_value=volume),
                patch.object(install, "blkid", return_value="aaa0-bbb0"),
                patch.object(install, "hardware_model", return_value="comma mici"),
                patch.object(install.writers, "require_writers_stopped"),
                patch.object(install, "InactivePartitions", side_effect=lambda _, target: FixturePartitions(Path(work), target)),
                patch.object(install, "TrialBoot", side_effect=lambda *_: FakeTrial()),
                patch.object(install.slots, "boot_state", side_effect=lambda: BootState(**slot)),
                patch.object(install.slots, "make_unbootable") as disable,
                patch.object(install.slots, "verify_unbootable") as verify_disabled,
                patch.object(install.slots, "select", side_effect=lambda target, guard: slot.update(selected=target)),
                patch.object(install.slots, "verify_selection"),
                patch.object(install.slots, "mark_successful") as mark,
                patch.object(install.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=1000, pw_gid=1000)),
            ):
                worker = NativePlatform(files, marker)
                transaction = Transaction(stage, release, worker)
                consent = (release.descriptor_sha256, "comma mici", worker.filesystem_id())
                self.assertEqual(transaction.run(consent=consent), "reboot")
                disable.assert_called_once_with("b", worker.check_writers)
                verify_disabled.assert_called_once_with("b")
                self.assertEqual(slot["running"], "a")
                self.assertFalse((root / "old-recording").exists())
                self.assertFalse((root / "symlink").exists())
                self.assertEqual(other.read_bytes(), b"identity")
                self.assertEqual(marker.read_text(), "trial-b\n")
                self.assertEqual(files.launcher.read_bytes(), install.STAGE_LAUNCHER)
                self.assertEqual((root / "etc/NetworkManager/system-connections/ground-control.nmconnection").read_bytes(),
                                 b"profile fixture")
                for name in PARTITIONS:
                    self.assertEqual((Path(work) / f"a-{name}").read_bytes(), b"active OS")
                    self.assertEqual((Path(work) / f"b-{name}").read_bytes(), name.encode())
                mark.assert_not_called()
                slot.update(running="b", boot_id="boot-2")
                resumed = Transaction(stage, release, NativePlatform(files, marker))
                self.assertEqual(resumed.run(), "waiting-for-health")
                mark.assert_not_called()
                self.assertEqual(resumed.run(), "complete")
                self.assertEqual(resumed.load().phase, Phase.DONE)
                mark.assert_called_once_with("b")
                self.assertFalse(marker.exists())
                files.finish_handoff()
                self.assertEqual(files.launcher.read_bytes(), install.NORMAL_LAUNCHER)
