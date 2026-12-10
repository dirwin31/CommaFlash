"""Mount recovery state and provision the separately verified userdata device."""

import os
import re
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path

from ground_control.partitions import Partition, mount_devices
from ground_control.release import atomic_file, require

BUSYBOX = "/bin/busybox"
RUNTIME = Path("/run/ground-control")
BLKID = "/usr/sbin/blkid"
MKFS = "/usr/sbin/mke2fs"
FSCK = "/usr/sbin/e2fsck"


def partition_named(label):
    expected = "PARTNAME=" + label
    names = [entry.parent.name for entry in Path("/sys/class/block").glob("*/uevent")
             if expected in entry.read_text().splitlines()]
    require(len(names) == 1, f"Missing or ambiguous {label} partition")
    partition = Partition.from_device(Path("/dev", names[0]))
    require(partition.label == label, "Recovery partition label changed")
    return partition


def blkid(path, field):
    command = subprocess.run([BLKID, "-p", "-s", field, "-o", "value", path], text=True, capture_output=True,
                             timeout=10, check=False)
    return command.stdout.strip() if command.returncode == 0 else ""


@contextmanager
def mounted(volume, target, options):
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    subprocess.run([BUSYBOX, "mount", "-t", "ext4", "-o", options, volume, target], check=True, timeout=15)
    try:
        yield target
    finally:
        subprocess.run([BUSYBOX, "umount", target], check=True, timeout=15)


@contextmanager
def recoverable_cache():
    cache = partition_named("cache")
    require(cache.size >= 8 * 1024**2 and cache.size <= 512 * 1024**2, "Unexpected recovery cache geometry")
    require(blkid(cache.path, "TYPE") == "ext4", "Recovery cache is unavailable")
    with mounted(cache.path, RUNTIME / "cache", "rw,nosuid,nodev,noexec") as root:
        directory = root / "ground-control"
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and info.st_mode & 0o077 == 0,
                "Unsafe recovery journal directory")
        yield directory


def make_filesystem(path, filesystem):
    subprocess.run([MKFS, "-F", "-t", "ext4", "-b", "4096", "-m", "0",
                    "-O", "^orphan_file,^metadata_csum_seed", "-E", "root_owner=1000:1000",
                    "-U", filesystem, path], check=True, timeout=240)


class RecoveryStorage:
    def __init__(self, model, interlock, journal_directory):
        self.model_name = model
        self.interlock = interlock
        self.journal_directory = journal_directory
        self.partition = partition_named("userdata")
        self.live_mount = RUNTIME / "userdata"

    def model(self):
        return self.model_name

    def partition_identity(self):
        current = partition_named("userdata")
        require(current == self.partition, "Userdata partition changed")
        guid = blkid(current.path, "PART_ENTRY_UUID")
        require(re.fullmatch(r"[a-fA-F0-9-]{36}", guid), "Userdata partition UUID unavailable")
        return f"{guid}:{current.start}:{current.size}"

    def preflight(self):
        require(os.geteuid() == 0 and Path("/init").is_file() and not Path("/AGNOS").exists(),
                "Userdata formatting requires independent recovery boot")
        self.partition_identity()
        self.interlock()

    def already_formatted(self, filesystem):
        if blkid(self.partition.path, "UUID") != filesystem:
            return False
        result = subprocess.run([FSCK, "-fn", self.partition.path], capture_output=True, timeout=240)
        return result.returncode == 0

    def cannot_mount_userdata(self):
        try:
            with mounted(self.partition.path, RUNTIME / "userdata-probe", "ro,noload,nosuid,nodev,noexec"):
                return False
        except subprocess.CalledProcessError:
            return True

    def format(self, filesystem):
        self.preflight()
        device = f"{os.major(self.partition.device)}:{os.minor(self.partition.device)}"
        require(device not in mount_devices(), "Userdata is mounted")
        # This recovery process is the only mount manager. Validate the
        # target just before passing the fixed ext4 parameters to mke2fs.
        make_filesystem(self.partition.path, filesystem)

    def mount(self, filesystem):
        self.partition_identity()
        require(blkid(self.partition.path, "UUID") == filesystem, "Userdata filesystem UUID changed")
        if not self.live_mount.is_mount():
            self.live_mount.mkdir(mode=0o700, parents=True, exist_ok=True)
            subprocess.run([BUSYBOX, "mount", "-t", "ext4", "-o", "rw,nosuid,nodev",
                            self.partition.path, self.live_mount], check=True, timeout=15)
        info = self.live_mount.stat()
        require(info.st_dev == self.partition.device, "Recovery mounted the wrong userdata device")
        return self.live_mount

    def retain_in_recovery(self):
        atomic_file(self.journal_directory / "pending", lambda target: target.write(b"prepare\n"))
