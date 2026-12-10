"""Bring up firmware and signed release selection from the recovery root."""

import argparse
import subprocess
from pathlib import Path

from ground_control.release import MODELS, fetch_release, require
from ground_control.recovery.clock import set_clock
from ground_control.recovery.network import BUSYBOX, WiFi
from ground_control.recovery.ui import Display, Screen, hold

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


def setup_firmware():
    parts = partitions()
    slot = next((arg[-1] for arg in Path("/proc/cmdline").read_text().split()
                 if arg in ("androidboot.slot_suffix=_a", "androidboot.slot_suffix=_b")), None)
    require(slot in ("a", "b"), "Recovery could not identify its boot slot")
    # The surveyed comma four uses modem and DSP sibling partitions.
    for label, directory, filesystem, options in (
        (f"modem_{slot}", "/firmware", "vfat", "ro,nosuid,nodev,noexec"),
        (f"dsp_{slot}", "/dsp", "ext4", "ro,noload,nosuid,nodev,noexec"),
    ):
        require(label in parts, f"Recovery firmware partition {label} is missing")
        subprocess.run([BUSYBOX, "mount", "-t", filesystem, "-o", options, parts[label], directory],
                       check=True, timeout=15)
    firmware_path = Path("/sys/module/firmware_class/parameters/path")
    if (Path("/firmware/image").is_dir() and firmware_path.is_file()):
        firmware_path.write_text("/firmware/image")


class Recovery:
    def __init__(self):
        self.model = Path("/sys/firmware/devicetree/base/model").read_text().rstrip("\0\n")
        require(self.model in MODELS, "Unsupported AGNOS hardware")
        self.wifi = WiFi()
        self.release = None

    def start(self):
        self.wifi.start()

    def select(self, channel):
        build_epoch = int((BOOT_ROOT / "build-epoch").read_text().strip())
        set_clock(build_epoch)
        base = (BOOT_ROOT / "release-url").read_text().strip()
        release, _, _ = fetch_release(base, BOOT_ROOT / "release.pub.pem", channel, self.model)
        require(release.recovery, "The selected release does not include the recovery environment")
        self.release = release
        return release


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reason")
    arguments = parser.parse_args()
    print(f"Ground Control recovery ({arguments.reason})", flush=True)
    try:
        recovery = Recovery()
        setup_firmware()
        display = Display(BOOT_ROOT)
        Screen(display, recovery, arguments.reason).run()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Recovery startup stopped. {error}", flush=True)
    hold()


if __name__ == "__main__":
    main()
