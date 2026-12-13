"""Ground Control's factory-setup entry point on a running AGNOS system."""

import argparse
import configparser
import contextlib
import importlib.resources
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import slots, userdata, wifi
from .install import (
    INSTALLER_LOCK, MAX_RESUME_CAPSULE, RESUME_CAPSULE, InstallFiles, NativePlatform, check_resume_capsule,
    discard_uncommitted_stage, keep_awake, private_stage, staging_lock, trusted_file,
)
from .partitions import InactivePartitions, hardware_model
from .release import MAX_DESCRIPTOR, atomic_file, fetch_release, require, stage_release, verify_descriptor
from .recovery import wifi_cache
from .recovery.cancel import InstallCancelled
from .recovery.network import Network
from .recovery.provision import PinnedRelease
from .recovery.storage import cache_partition
from .recovery.assets import extract
from .recovery.display import Display, leave_background_group
from .recovery.ui import Screen
from .transaction import JOURNAL_FILE, Transaction
from .trial import verify_trial_support


class ActiveWiFi:
    def __init__(self):
        self.profile = None

    def scan(self):
        self.profile = wifi.active_profile()
        config = configparser.ConfigParser(interpolation=None)
        config.read_string(self.profile.decode())
        label = config["connection"].get("id", "Current Wi-Fi").encode("utf-8")
        return [Network(label, "Saved", 0)]

    def stop(self):
        self.profile = None


@dataclass(frozen=True)
class MountedReview:
    model: str
    original: str
    target: str
    filesystem: str
    media: bool
    reformat: bool = False


class MountedInstaller:
    def __init__(self, assets):
        self.assets = assets
        self.model = hardware_model()
        self.wifi = ActiveWiFi()
        self.pinned = None
        self.profile = None
        self.locks = contextlib.ExitStack()
        self.stage = None

    def close(self):
        """Leaving without a started install frees the downloads, which can be several gigabytes."""
        try:
            if self.stage is not None and not os.path.lexists(self.stage / JOURNAL_FILE):
                with staging_lock(self.stage):
                    discard_uncommitted_stage(self.stage)
        finally:
            self.locks.close()

    def start(self):
        require(os.geteuid() == 0 and Path("/AGNOS").exists(), "Start Ground Control from AGNOS setup or StarPilot")

    def connect(self, network, password):
        require(self.wifi.scan() == [network], "The active Wi-Fi network changed")
        self.profile = self.wifi.profile

    def inspect(self, worker):
        worker.check_writers()
        mounts = userdata.mounts_at_userdata(allow_update_overlay=True)
        if self.pinned.release.recovery:
            cache = Path("/cache")
            require(cache.is_mount() and cache.stat().st_dev == cache_partition().device,
                    "Recovery cache is unavailable. Use USB recovery.")
            require(not os.path.lexists(cache / "ground-control/pending"),
                    "An independent recovery install is pending. Restart to continue it.")
        boot = slots.boot_state()
        require(boot.running == boot.selected, "A different AGNOS slot is already scheduled to boot")
        target = "b" if boot.running == "a" else "a"
        InactivePartitions(self.pinned.release.images, target)
        return MountedReview(self.model, boot.running, target, worker.filesystem_id(mounts=mounts),
                             userdata.MEDIA in mounts)

    def review_options(self, options):
        from ground_control import direct
        if not options.factory_reset:
            require(self.profile is not None, "Connect to Wi-Fi first")
        else:
            self.start()
        return direct.review(options, self.model, independent=False)

    def install_options(self, plan, progress, cancellation):
        from ground_control import direct
        return direct.run(plan, progress, cancellation, independent=False)

    def select(self, channel):
        base = (self.assets / "release-url").read_text().strip()
        key = self.assets / "release.pub.pem"
        root = userdata.DATA
        existing = root / userdata.WORKER
        pinned = None
        if os.path.lexists(existing / JOURNAL_FILE):
            stage = private_stage(root)
            with staging_lock(stage):
                if os.path.lexists(stage / JOURNAL_FILE) and not InstallFiles(root, stage).completed_handoff():
                    pinned = trusted_file(stage / "pinned-release", MAX_DESCRIPTOR + 64)
                    channel = trusted_file(stage / "channel", 16).strip().decode()
        if pinned is not None:
            release = verify_descriptor(pinned[64:], pinned[:64], key, channel, self.model)
            self.pinned = PinnedRelease(release, pinned[64:], pinned[:64])
        else:
            release, descriptor, signature = fetch_release(base, key, channel, self.model)
            self.pinned = PinnedRelease(release, descriptor, signature)
        try:
            require(release.trial_protocol == 1, "This release lacks the StarPilot first-boot handoff. Use USB recovery.")
            worker = NativePlatform(InstallFiles(root, existing))
            return release, self.inspect(worker), ""
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return release, None, str(error)

    def install(self, review, progress, cancellation):
        require(self.pinned is not None and self.profile is not None, "Select a release and connect Wi-Fi first")
        require(self.pinned.release.model == hardware_model(), "Release is selected for a different comma model")
        root = userdata.DATA
        require(wifi.active_profile() == self.profile, "The active Wi-Fi profile changed")
        userdata.mounts_at_userdata(allow_update_overlay=True)
        stage = private_stage(root)
        if self.stage is None:
            # Held until this process exits: factory setup runs the resume worker while we are still open.
            self.locks.enter_context(staging_lock(stage, INSTALLER_LOCK))
            self.stage = stage
        with staging_lock(stage), keep_awake():
            try:
                return self.run_install(root, stage, review, progress, cancellation)
            except InstallCancelled:
                if not os.path.lexists(stage / JOURNAL_FILE):
                    discard_uncommitted_stage(stage)
                raise

    def run_install(self, root, stage, review, progress, cancellation):
        files = InstallFiles(root, stage)
        worker = NativePlatform(files, progress=progress)
        require(review == self.inspect(worker), "The reviewed install target changed")
        release = self.pinned.release
        transaction = Transaction(stage, release, worker)
        if files.completed_handoff():
            files.cleanup_completed()
        if not os.path.lexists(transaction.path):
            self.stage_install(files, release, progress, cancellation)
        require(review == self.inspect(worker), "The reviewed install target changed")
        cancellation.commit()
        if release.recovery and not os.path.lexists(transaction.path):
            wifi_cache.store(Path("/cache"), files.staged_checkout, self.pinned)
        userdata.release_update_overlay()
        consent = (release.descriptor_sha256, self.model, review.filesystem)
        return transaction.run(consent=consent)

    def stage_install(self, files, release, progress, cancellation):
        stage = files.directory
        pin_file = stage / "pinned-release"
        if os.path.lexists(pin_file):
            previous = trusted_file(pin_file, MAX_DESCRIPTOR + 64)
            if previous != self.pinned.signature + self.pinned.descriptor:
                discard_uncommitted_stage(stage)
        self.pinned.save(pin_file)
        atomic_file(stage / "channel", lambda target: target.write((release.channel + "\n").encode()))
        capsule = check_resume_capsule(trusted_file(self.assets / RESUME_CAPSULE, MAX_RESUME_CAPSULE))
        atomic_file(files.capsule, lambda target: target.write(capsule))
        atomic_file(stage / "wifi.nmconnection", lambda target: target.write(self.profile))

        def downloaded(name, done, total):
            cancellation.check()
            progress(f"Downloading {name}", done, total)

        stage_release(stage, release, downloaded)
        verify_trial_support(stage / "checkout", release)

    def reboot(self):
        os.sync()
        subprocess.run(["/usr/bin/systemctl", "reboot"], check=True, timeout=15)


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    leave_background_group()
    with tempfile.TemporaryDirectory(prefix="ground-control-ui-") as directory:
        assets = Path(directory)
        extract(importlib.resources.files("ground_control") / "assets", assets)
        installer = MountedInstaller(assets)
        display = Display(assets, use_agnos_display=True)
        try:
            Screen(display, installer, "agnos").run()
        finally:
            installer.close()
