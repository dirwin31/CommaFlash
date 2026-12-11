"""Resolve and verify the inactive AGNOS partitions through Linux block devices."""

import fcntl
import hashlib
import os
import stat
import struct
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .release import CHUNK, MODELS, PARTITIONS, file_matches, require

SYS_BLOCK = Path("/sys/dev/block")
MODEL_PATH = Path("/sys/firmware/devicetree/base/model")
BLKGETSIZE64 = 0x80081272


@dataclass(frozen=True)
class Partition:
    path: Path
    device: int
    parent: Path
    label: str
    start: int
    size: int

    @classmethod
    def from_device(cls, path):
        status = path.stat()
        require(stat.S_ISBLK(status.st_mode), "Expected a partition block device")
        sysfs = SYS_BLOCK / f"{os.major(status.st_rdev)}:{os.minor(status.st_rdev)}"
        entry = sysfs.resolve(strict=True)
        require((entry / "partition").is_file(), "Expected a partition, not a whole disk")
        # The sysfs start and size attributes are in 512-byte sectors.
        start = int((entry / "start").read_text()) * 512
        size = int((entry / "size").read_text()) * 512
        require(start > 0 and size > 0, "Invalid Linux partition geometry")
        attrs = dict(line.split("=", 1) for line in (entry / "uevent").read_text().splitlines())
        return cls(path, status.st_rdev, entry.parent, attrs.get("PARTNAME", ""), start, size)

    def open(self, flags):
        fd = os.open(self.path, flags | os.O_CLOEXEC)
        try:
            current = os.fstat(fd)
            require(stat.S_ISBLK(current.st_mode) and current.st_rdev == self.device,
                    "Partition device changed during open")
            size, = struct.unpack("=Q", fcntl.ioctl(fd, BLKGETSIZE64, bytes(8)))
            require(size == self.size, "Partition capacity changed during open")
        except BaseException:
            os.close(fd)
            raise
        return fd


def hardware_model():
    model = MODEL_PATH.read_text().rstrip("\0\n")
    require(model in MODELS, "Unsupported AGNOS hardware")
    return model


def independent_recovery():
    return Path("/init").is_file() and Path("/recovery/start").is_file() and not Path("/AGNOS").exists()


def running_slot():
    hardware_model()
    arguments = Path("/proc/cmdline").read_text().split()
    slots = [arg for arg in arguments if arg.startswith("androidboot.slot_suffix=")]
    require(slots in (["androidboot.slot_suffix=_a"], ["androidboot.slot_suffix=_b"]),
            "Could not identify the running slot")
    slot = slots[0][-1]
    if not independent_recovery():
        require(Path("/AGNOS").exists(), "Expected AGNOS or independent recovery")
        reported = subprocess.check_output(["/usr/sbin/abctl", "--boot_slot"], text=True, timeout=10).strip()
        require(reported == "_" + slot, "AGNOS slot disagrees with the kernel")
    return slot


def partition_named(label, table=None):
    entries = partition_table() if table is None else table
    candidates = [entry for entry in entries if entry.label == label]
    require(len(candidates) == 1, f"Missing or ambiguous {label} partition")
    return candidates[0]


def mount_devices():
    return {fields[2] for line in Path("/proc/self/mountinfo").read_text().splitlines() if (fields := line.split())}


def partition_table():
    return [Partition.from_device(Path("/dev", entry.name)) for entry in Path("/sys/class/block").iterdir()
            if (entry / "partition").is_file()]


def validate_extent(target, table, mounts):
    require(f"{os.major(target.device)}:{os.minor(target.device)}" not in mounts,
            f"The {target.label} partition is mounted")
    matches = [entry for entry in table if entry.device == target.device]
    require(len(matches) == 1 and matches[0].parent == target.parent and
            matches[0].start == target.start and matches[0].size == target.size and matches[0].label == target.label, "Target geometry changed")
    for entry in table:
        require(entry.device == target.device or entry.parent != target.parent
                or entry.start + entry.size <= target.start or target.start + target.size <= entry.start,
                f"The {target.label} partition overlaps another volume")


def validate_target(target, image, table, mounts):
    require(target.size >= image.raw_size, f"Insufficient partition capacity for {image.name}")
    validate_extent(target, table, mounts)


def partition_digest(source, size):
    hasher = hashlib.sha256()
    remaining = size
    while remaining:
        block = source.read(min(CHUNK, remaining))
        if not block:
            return None
        hasher.update(block)
        remaining -= len(block)
    return hasher.hexdigest()


class InactivePartitions:
    def __init__(self, images, target):
        original = running_slot()
        require(target in ("a", "b") and target != original, "Selected slot is running")
        require(tuple(image.name for image in images) == PARTITIONS, "Unexpected image set")
        self.original = original
        self.target = target
        table = partition_table()
        self.entries = {image.name: (image, partition_named(f"{image.name}_{target}", table))
                        for image in images}
        self.check()

    def check(self):
        require(running_slot() == self.original, "Running AGNOS slot changed")
        table = partition_table()
        mounts = mount_devices()
        devices = set()
        active = [partition_named(f"{name}_{self.original}", table) for name in PARTITIONS]
        active_devices = {partition.device for partition in active}
        require(len(active_devices) == len(PARTITIONS), "Aliased running slot mapping")
        for name, (image, target) in self.entries.items():
            current = partition_named(f"{name}_{self.target}", table)
            require(target == current
                    and target.device not in devices and target.device not in active_devices,
                    f"Invalid A/B mapping for {name}")
            devices.add(target.device)
            validate_target(target, image, table, mounts)

    def image_digest(self, slot, image):
        require(slot == self.target and self.entries[image.name][0] == image, "Unexpected read-back request")
        partition = self.entries[image.name][1]
        with os.fdopen(partition.open(os.O_RDONLY | os.O_EXCL), "rb") as source:
            return partition_digest(source, image.raw_size)

    def image_matches(self, slot, image):
        return self.image_digest(slot, image) == image.raw_sha256

    def write_image(self, slot, image, raw, guard=lambda: None):
        require(slot == self.target and self.entries[image.name][0] == image, "Unexpected image write request")
        require(file_matches(raw, image.raw_size, image.raw_sha256), "Staged raw image changed")
        self.check()
        guard()
        partition = self.entries[image.name][1]
        with raw.open("rb") as source, os.fdopen(partition.open(os.O_WRONLY | os.O_EXCL), "wb") as output:
            count = 0
            checked = time.monotonic()
            while count < image.raw_size:
                if time.monotonic() - checked >= 2:
                    guard()
                    checked = time.monotonic()
                block = source.read(min(CHUNK, image.raw_size - count))
                require(block, "Truncated staged image")
                output.write(block)
                count += len(block)
            output.flush()
            os.fsync(output.fileno())
            os.posix_fadvise(output.fileno(), 0, image.raw_size, os.POSIX_FADV_DONTNEED)
