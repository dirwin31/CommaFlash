"""Bring up firmware and signed release selection from the recovery root."""

import argparse
import subprocess
import tarfile
import tempfile
from pathlib import Path

from ground_control.partitions import hardware_model, running_slot
from ground_control.release import fetch_release, require
from ground_control.recovery import modem, wifi_cache
from ground_control.recovery.clock import set_clock
from ground_control.recovery.install import RecoveryInstaller, cached_release, profile_for
from ground_control.recovery.provision import PinnedRelease
from ground_control.recovery.storage import recoverable_cache
from ground_control.recovery.network import BUSYBOX, WiFi
from ground_control.recovery.display import Display
from ground_control.recovery.ui import Screen, hold

BOOT_ROOT = Path("/recovery")


def partitions():
    result = {}
    for entry in Path("/sys/class/block").glob("*/uevent"):
        fields = dict(line.split("=", 1) for line in entry.read_text().splitlines())
        label = fields.get("PARTNAME")
        if label:
            require(label not in result, f"Ambiguous recovery partition label {label}")
            result[label] = Path("/dev", fields["DEVNAME"])
    return result


def setup_firmware(parts):
    # As AGNOS's boot.sh does, whichever slot is running: updates never write the _b copies.
    for label, directory, filesystem, options in (
        ("modem_a", "/firmware", "vfat", "ro,nosuid,nodev,noexec"),
        ("dsp_a", "/dsp", "ext4", "ro,noload,nosuid,nodev,noexec"),
    ):
        require(label in parts, f"Recovery firmware partition {label} is missing")
        subprocess.run([BUSYBOX, "mount", "-t", filesystem, "-o", options, parts[label], directory],
                       check=True, timeout=15)
    firmware_path = Path("/sys/module/firmware_class/parameters/path")
    if (Path("/firmware/image").is_dir() and firmware_path.is_file()):
        firmware_path.write_text("/firmware/image")


class Recovery:
    def __init__(self, model):
        self.model = model
        self.wifi = WiFi()
        self.release = None
        self.profile = None
        self.installer = RecoveryInstaller(model)
        self.offline = False

    def cached_stack(self):
        try:
            with recoverable_cache(readonly=True) as cache:
                stack = wifi_cache.load(cache.parent, BOOT_ROOT / "release.pub.pem", self.model)
            with tempfile.TemporaryDirectory(dir=modem.STACK.parent) as work:
                candidate = Path(work) / "stack"
                wifi_cache.unpack(stack, candidate)
                candidate.rename(modem.STACK)
            return True
        except (OSError, ValueError, KeyError, TypeError, EOFError, tarfile.TarError, subprocess.SubprocessError) as error:
            print(f"Using installed Wi-Fi software. Cache unavailable ({error})", flush=True)
            return False

    def start(self):
        parts = partitions()
        setup_firmware(parts)
        running = running_slot()
        if not self.cached_stack():
            modem.collect(parts, (running, "b" if running == "a" else "a"))
        modem.start(parts)
        self.wifi.start()

    def connect(self, network, password):
        secret = self.wifi.connect(network, password)
        self.profile = profile_for(network.ssid, secret)

    def review_options(self, options):
        from ground_control import direct
        if not options.factory_reset:
            require(self.profile is not None, "Connect to Wi-Fi first")
            set_clock(int((BOOT_ROOT / "build-epoch").read_text()))
        return direct.review(options, self.model, independent=True)

    def install_options(self, plan, progress, cancellation):
        from ground_control import direct
        return direct.run(plan, progress, cancellation, independent=True)

    def select(self, channel):
        self.offline = False
        build_epoch = int((BOOT_ROOT / "build-epoch").read_text().strip())
        set_clock(build_epoch)
        base = (BOOT_ROOT / "release-url").read_text().strip()
        key = BOOT_ROOT / "release.pub.pem"
        with recoverable_cache(readonly=True) as cache:
            pinned = cached_release(cache, key, self.model)
        if pinned is None:
            release, descriptor, signature = fetch_release(base, key, channel, self.model)
            pinned = PinnedRelease(release, descriptor, signature)
        require(pinned.release.recovery, "The selected release does not include the recovery environment")
        self.release = pinned
        try:
            return pinned.release, self.installer.review(pinned), ""
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return pinned.release, None, str(error)

    def saved_install(self):
        saved = self.installer.saved_install(BOOT_ROOT / "release.pub.pem")
        if saved is None:
            return None
        self.release, review, error = saved
        self.offline = True
        return self.release.release, review, error

    def install(self, review, progress, cancellation):
        require(self.release is not None and (self.offline or self.profile is not None),
                "Select a release and connect Wi-Fi first")
        profile = None if self.offline else self.profile
        result = self.installer.run(self.release, review, profile, progress, cancellation)
        require(result == "reboot", "Installation did not reach its reboot boundary")
        return result

    def reboot(self):
        import os
        os.sync()
        subprocess.run([BUSYBOX, "reboot", "-f"], check=True, timeout=15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reason")
    arguments = parser.parse_args()
    print(f"Ground Control recovery ({arguments.reason})", flush=True)
    try:
        recovery = Recovery(hardware_model())
        display = Display(BOOT_ROOT)
        Screen(display, recovery, arguments.reason).run()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Recovery startup stopped. {error}", flush=True)
    hold()


if __name__ == "__main__":
    main()
