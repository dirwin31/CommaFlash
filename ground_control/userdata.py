"""Filesystem operations for the shared userdata phase."""

import os
import re
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from .release import require

DATA = Path("/data")
MEDIA = DATA / "media"
WORKER = ".ground-control"
LAUNCHER = "continue.sh"
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@dataclass(frozen=True)
class Mount:
    mount_id: int
    device: str
    fs_type: str
    source: str


def mount_path(value):
    return Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value))


def mounts_at_userdata():
    mounts = {}
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left, right = line.split(" - ", 1)
        identity, _, device, root, target, *_ = left.split()
        path = mount_path(target)
        if path != DATA and DATA not in path.parents:
            continue
        require(path in (DATA, MEDIA) and path not in mounts and root == "/", "Unexpected mount in userdata")
        filesystem, source, _ = right.split()
        mounts[path] = Mount(int(identity), device, filesystem, source)
    require(DATA in mounts and mounts[DATA].fs_type == "ext4", "No mounted ext4 userdata filesystem")
    source = Path("/dev/disk/by-partlabel/userdata").stat()
    require(stat.S_ISBLK(source.st_mode)
            and mounts[DATA].device == f"{os.major(source.st_rdev)}:{os.minor(source.st_rdev)}",
            "Mounted userdata differs from its partition label")
    if MEDIA in mounts:
        require(mounts[MEDIA].device != mounts[DATA].device and mounts[MEDIA].source == "/dev/nvme0n1",
                "Unexpected recording volume")
    return mounts


def fd_mount(fd):
    for entry in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        key, _, value = entry.partition(":")
        if key == "mnt_id":
            return int(value.strip())
    raise ValueError("Missing filesystem identity")


def empty_tree(fd, mount_id, preserve=()):
    require(fd_mount(fd) == mount_id, "Directory crossed a mount boundary")
    for name in os.listdir(fd):
        if name in preserve:
            continue
        status = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(status.st_mode):
            child = os.open(name, DIRECTORY, dir_fd=fd)
            try:
                opened = os.fstat(child)
                require((opened.st_dev, opened.st_ino) == (status.st_dev, status.st_ino),
                        "Userdata directory changed during cleanup")
                empty_tree(child, mount_id)
            finally:
                os.close(child)
            os.rmdir(name, dir_fd=fd)
        else:
            os.unlink(name, dir_fd=fd)
    os.fsync(fd)


def clean_userdata(expected_mounts):
    """Clean verified volumes while services that write to userdata are stopped."""
    require(mounts_at_userdata() == expected_mounts, "Userdata mount layout changed")
    with ExitStack() as stack:
        volumes = {}
        for path, mount in expected_mounts.items():
            fd = os.open(path, DIRECTORY)
            stack.callback(os.close, fd)
            require(fd_mount(fd) == mount.mount_id, "Userdata mount changed during open")
            volumes[path] = fd
        data_fd = volumes[DATA]
        worker = os.stat(WORKER, dir_fd=data_fd, follow_symlinks=False)
        launcher = os.stat(LAUNCHER, dir_fd=data_fd, follow_symlinks=False)
        require(stat.S_ISDIR(worker.st_mode) and worker.st_uid == 0 and worker.st_mode & 0o077 == 0
                and stat.S_ISREG(launcher.st_mode) and launcher.st_uid == 0 and launcher.st_mode & 0o022 == 0,
                "Ground Control staging or launcher is unsafe")
        preserve = (WORKER, LAUNCHER)
        if MEDIA in volumes:
            empty_tree(volumes[MEDIA], expected_mounts[MEDIA].mount_id)
            preserve += ("media",)
        empty_tree(data_fd, expected_mounts[DATA].mount_id, preserve)
