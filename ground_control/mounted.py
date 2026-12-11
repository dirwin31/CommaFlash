"""Ground Control's factory-setup entry point on a running AGNOS system."""

import argparse
import configparser
import importlib.resources
import os
import subprocess
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import slots, userdata, wifi
from .install import (
    RESUME_CAPSULE, InstallFiles, NativePlatform, discard_uncommitted_stage, prepare_resume_capsule,
    private_stage, staging_lock, trusted_file,
)
from .partitions import InactivePartitions, hardware_model
from .release import MAX_DESCRIPTOR, atomic_file, fetch_release, require, stage_release, verify_descriptor
from .recovery.network import Network
from .recovery.provision import PinnedRelease
from .recovery.ui import Display, Screen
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
        self.rebooting = False
        provider = self.assets / "admission"
        self.admission = provider if provider.is_file() else None
        if self.admission:
            self.admission.chmod(0o700)

    def start(self):
        require(os.geteuid() == 0 and Path("/AGNOS").exists(), "Start Ground Control from AGNOS setup or StarPilot")

    def connect(self, network, password):
        require(self.wifi.scan() == [network], "The active Wi-Fi network changed")
        self.profile = self.wifi.profile

    def inspect(self, worker):
        worker.check_admission(operation="--protocol")
        worker.check_admission()
        mounts = userdata.mounts_at_userdata()
        boot = slots.boot_state()
        require(boot.running == boot.selected, "A different AGNOS slot is already scheduled to boot")
        target = "b" if boot.running == "a" else "a"
        InactivePartitions(self.pinned.release.images, target)
        return MountedReview(self.model, boot.running, target, worker.filesystem_id(), userdata.MEDIA in mounts)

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
            worker = NativePlatform(InstallFiles(root, existing), admission=self.admission)
            return release, self.inspect(worker), ""
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return release, None, str(error)

    def install(self, review, progress, cancellation):
        require(self.pinned is not None and self.profile is not None, "Select a release and connect Wi-Fi first")
        require(self.pinned.release.model == hardware_model(), "Release is selected for a different comma model")
        root = userdata.DATA
        require(wifi.active_profile() == self.profile, "The active Wi-Fi profile changed")
        userdata.mounts_at_userdata()
        stage = private_stage(root)
        with staging_lock(stage):
            return self.run_install(root, stage, review, progress, cancellation)

    def run_install(self, root, stage, review, progress, cancellation):
        files = InstallFiles(root, stage)
        worker = NativePlatform(files, progress=progress, admission=self.admission)
        require(review == self.inspect(worker), "The reviewed install target changed")
        release = self.pinned.release
        transaction = Transaction(stage, release, worker)
        if files.completed_handoff():
            files.cleanup_completed()
        if os.path.lexists(transaction.path):
            cancellation.commit()
            return transaction.run()
        pin_file = stage / "pinned-release"
        if os.path.lexists(pin_file):
            previous = trusted_file(pin_file, MAX_DESCRIPTOR + 64)
            if previous != self.pinned.signature + self.pinned.descriptor:
                discard_uncommitted_stage(stage)
        self.pinned.save(pin_file)
        atomic_file(stage / "channel", lambda target: target.write((release.channel + "\n").encode()))
        capsule = prepare_resume_capsule(self.assets / RESUME_CAPSULE, self.admission)
        atomic_file(files.capsule, lambda target: target.write(capsule))
        atomic_file(stage / "wifi.nmconnection", lambda target: target.write(self.profile))

        def downloaded(name, done, total):
            cancellation.check()
            progress(f"Downloading {name}", done, total)

        stage_release(stage, release, downloaded)
        verify_trial_support(stage / "checkout", release)
        cancellation.commit()
        consent = (release.descriptor_sha256, self.model, review.filesystem)
        return transaction.run(consent=consent)

    def reboot(self):
        os.sync()
        subprocess.run(["/usr/bin/systemctl", "reboot"], check=True, timeout=15)
        self.rebooting = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-settings", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="ground-control-ui-") as directory:
        assets = Path(directory)
        package = importlib.resources.files("ground_control") / "assets"
        for resource in package.iterdir():
            with resource.open("rb") as source, (assets / resource.name).open("wb") as target:
                shutil.copyfileobj(source, target)
        installer = None
        try:
            installer = MountedInstaller(assets)
            display = Display(assets, use_agnos_display=True)
            screen = Screen(display, installer, "agnos")
            screen.run()
        finally:
            if args.from_settings and (installer is None or not installer.rebooting):
                subprocess.run(["/usr/bin/systemctl", "--no-block", "start", "comma.service"], check=False,
                               timeout=15)
