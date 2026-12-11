"""Mount recovery state and provision the separately verified userdata device."""

import ctypes
import errno
import os
import re
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path

from ground_control.install import blkid
from ground_control.partitions import independent_recovery, mount_devices, partition_named
from ground_control.release import atomic_file, require
from ground_control.userdata import RECORDINGS

BUSYBOX = "/bin/busybox"
RUNTIME = Path("/run/ground-control")
MKFS = "/usr/sbin/mke2fs"
FSCK = "/usr/sbin/e2fsck"


@contextmanager
def mounted(volume, target, options):
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    subprocess.run([BUSYBOX, "mount", "-t", "ext4", "-o", options, volume, target], check=True, timeout=15)
    try:
        yield target
    finally:
        subprocess.run([BUSYBOX, "umount", target], check=True, timeout=15)


def cache_partition():
    cache = partition_named("cache")
    require(cache.size >= 8 * 1024**2 and cache.size <= 512 * 1024**2, "Unexpected recovery cache geometry")
    require(blkid(cache.path, "TYPE") == "ext4", "Recovery cache is unavailable")
    return cache


@contextmanager
def recoverable_cache(readonly=False):
    cache = cache_partition()
    # Replay committed journal records even for inspection of the pending install.
    options = ("ro" if readonly else "rw") + ",nosuid,nodev,noexec"
    with mounted(cache.path, RUNTIME / "cache", options) as root:
        require(root.stat().st_dev == cache.device, "Recovery mounted the wrong cache")
        directory = root / "ground-control"
        if readonly and not os.path.lexists(directory):
            yield directory
            return
        if not readonly:
            directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and info.st_mode & 0o077 == 0,
                "Unsafe recovery journal directory")
        yield directory


def recording_identity():
    if not os.path.lexists(RECORDINGS):
        return ""
    status = RECORDINGS.stat()
    sysfs = Path("/sys/class/block", RECORDINGS.name)
    require(stat.S_ISBLK(status.st_mode) and not RECORDINGS.is_symlink()
            and not (sysfs / "partition").exists() and not any(sysfs.glob(f"{RECORDINGS.name}p*")),
            "Unknown recording volume geometry. Use USB recovery.")
    uuid = blkid(RECORDINGS, "UUID")
    require(re.fullmatch(r"[a-fA-F0-9-]{36}", uuid) and blkid(RECORDINGS, "TYPE") == "ext4",
            "Unknown recording filesystem. Use USB recovery.")
    return uuid


def verify_recording_mount(uuid):
    if not uuid:
        return
    destination = Path("/data/media")
    if destination.is_mount():
        require(destination.stat().st_dev == RECORDINGS.stat().st_rdev, "Recording mount changed")
        return
    with mounted(RECORDINGS, RUNTIME / "recording-probe", "ro,noload,nosuid,nodev,noexec") as root:
        require(root.stat().st_dev == RECORDINGS.stat().st_rdev, "Recording mount changed")


def mount_recordings(root, expected, guard):
    require(recording_identity() == expected, "The reviewed recording volume changed")
    if not expected:
        return
    destination = root / "media"
    if not destination.is_mount():
        guard()
        destination.mkdir(exist_ok=True)
        require(destination.resolve(strict=True) == destination, "Unsafe recording mount point")
        subprocess.run([BUSYBOX, "mount", "-t", "ext4", "-o", "rw,nosuid,nodev,noexec", RECORDINGS, destination],
                       check=True, timeout=15)
    require(destination.stat().st_dev == RECORDINGS.stat().st_rdev, "Recovery mounted the wrong recording volume")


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
        self.live_mount = Path("/data")

    def model(self):
        return self.model_name

    def partition_identity(self):
        current = partition_named("userdata")
        require(current == self.partition, "Userdata partition changed")
        guid = blkid(current.path, "PART_ENTRY_UUID")
        require(re.fullmatch(r"[a-fA-F0-9-]{36}", guid), "Userdata partition UUID unavailable")
        return f"{guid}:{current.start}:{current.size}"

    def preflight(self):
        require(os.geteuid() == 0 and independent_recovery(),
                "Userdata formatting requires independent recovery boot")
        self.partition_identity()
        self.interlock()

    def already_formatted(self, filesystem):
        if blkid(self.partition.path, "UUID") != filesystem:
            return False
        result = subprocess.run([FSCK, "-fn", self.partition.path], capture_output=True, timeout=240)
        return result.returncode == 0

    def cannot_mount_userdata(self):
        with self.probe_userdata() as mount:
            return mount is None

    @contextmanager
    def probe_userdata(self):
        if self.live_mount.is_mount():
            require(self.live_mount.stat().st_dev == self.partition.device, "Unexpected userdata mount")
            yield self.live_mount
            return
        target = RUNTIME / "userdata-probe"
        target.mkdir(mode=0o700, exist_ok=True)
        require(target.resolve(strict=True) == target and not target.is_mount(), "Unsafe userdata probe mount")
        filesystem = blkid(self.partition.path, "TYPE")
        require(filesystem in ("", "ext4"), "Unexpected userdata filesystem. Use USB recovery.")
        libc = ctypes.CDLL(None, use_errno=True)
        libc.mount.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_char_p)
        # MS_RDONLY | MS_NOSUID | MS_NODEV | MS_NOEXEC. Skip journal replay.
        if libc.mount(bytes(self.partition.path), bytes(target), b"ext4", 15, b"noload") != 0:
            failure = ctypes.get_errno()
            require(failure in (errno.EINVAL, errno.EUCLEAN),
                    f"Could not inspect userdata safely: {os.strerror(failure)}")
            yield None
            return
        try:
            require(target.stat().st_dev == self.partition.device, "Userdata probe mounted the wrong device")
            yield target
        finally:
            subprocess.run([BUSYBOX, "umount", target], check=True, timeout=15)

    def format(self, filesystem):
        self.preflight()
        device = f"{os.major(self.partition.device)}:{os.minor(self.partition.device)}"
        require(device not in mount_devices(), "Userdata is mounted")
        # This recovery process is the only mount manager. Validate the
        # target just before passing the fixed ext4 parameters to mke2fs.
        make_filesystem(self.partition.path, filesystem)

    def mount_existing(self):
        filesystem = blkid(self.partition.path, "UUID")
        require(re.fullmatch(r"[a-fA-F0-9-]{36}", filesystem) and blkid(self.partition.path, "TYPE") == "ext4",
                "Userdata is not a recognized ext4 filesystem")
        return self.mount(filesystem)

    def mount(self, filesystem):
        self.partition_identity()
        require(blkid(self.partition.path, "UUID") == filesystem, "Userdata filesystem UUID changed")
        if not self.live_mount.is_mount():
            self.live_mount.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.preflight()
            subprocess.run([BUSYBOX, "mount", "-t", "ext4", "-o", "rw,nosuid,nodev",
                            self.partition.path, self.live_mount], check=True, timeout=15)
        info = self.live_mount.stat()
        require(info.st_dev == self.partition.device, "Recovery mounted the wrong userdata device")
        return self.live_mount

    def retain_in_recovery(self):
        atomic_file(self.journal_directory / "pending", lambda target: target.write(b"prepare\n"))
