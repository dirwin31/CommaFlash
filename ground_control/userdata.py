"""Filesystem operations for the shared userdata phase."""

import os
import re
import stat
import subprocess
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from .partitions import partition_named
from .release import require

DATA = Path("/data")
MEDIA = DATA / "media"
RECORDINGS = Path("/dev/nvme0n1")
WORKER = ".ground-control"
LAUNCHER = "continue.sh"
UPDATE_OVERLAY = DATA / "safe_staging/merged"
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@dataclass(frozen=True)
class Mount:
    mount_id: int
    device: str
    fs_type: str
    source: str


def mount_path(value):
    return Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value))


def release_update_overlay(mountinfo=Path("/proc/self/mountinfo")):
    """Unmount the overlay StarPilot's updater leaves behind. The updater rebuilds it when it next runs."""
    for line in mountinfo.read_text().splitlines():
        left, right = line.split(" - ", 1)
        if mount_path(left.split()[4]) == UPDATE_OVERLAY and right.split()[0] == "overlay":
            subprocess.run(["/usr/bin/umount", "-l", str(UPDATE_OVERLAY)], check=True, timeout=30)
            return


def mounts_at_userdata(*, allow_update_overlay=False, mountinfo=Path("/proc/self/mountinfo")):
    mounts = {}
    for line in mountinfo.read_text().splitlines():
        left, right = line.split(" - ", 1)
        identity, _, device, root, target, *_ = left.split()
        path = mount_path(target)
        if path != DATA and DATA not in path.parents:
            continue
        filesystem, source, _ = right.split()
        if allow_update_overlay and path == UPDATE_OVERLAY and filesystem == "overlay" and root == "/":
            continue
        require(path in (DATA, MEDIA) and path not in mounts and root == "/", "Unexpected mount in userdata")
        mounts[path] = Mount(int(identity), device, filesystem, source)
    require(DATA in mounts and mounts[DATA].fs_type == "ext4", "No mounted ext4 userdata filesystem")
    source = partition_named("userdata")
    require(mounts[DATA].device == f"{os.major(source.device)}:{os.minor(source.device)}",
            "Mounted userdata differs from its partition label")
    try:
        recordings = RECORDINGS.stat()
    except FileNotFoundError:
        require(MEDIA not in mounts and not Path("/sys/class/block", RECORDINGS.name).exists(),
                "Recording drive is unavailable. Use USB recovery.")
    else:
        require(MEDIA in mounts, "Recording drive is present but not mounted. Use USB recovery.")
        require(stat.S_ISBLK(recordings.st_mode) and mounts[MEDIA].source == str(RECORDINGS)
                and mounts[MEDIA].device == f"{os.major(recordings.st_rdev)}:{os.minor(recordings.st_rdev)}"
                and mounts[MEDIA].device != mounts[DATA].device,
                "Unexpected recording volume")
    return mounts


def fd_mount(fd):
    for entry in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        key, _, value = entry.partition(":")
        if key == "mnt_id":
            return int(value.strip())
    raise ValueError("Missing filesystem identity")


def empty_tree(fd, mount_id, preserve=(), check=lambda: None, *, filesystem_id=fd_mount):
    require(filesystem_id(fd) == mount_id, "Directory crossed a mount boundary")
    for name in os.listdir(fd):
        if name in preserve:
            continue
        check()
        status = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(status.st_mode):
            child = os.open(name, DIRECTORY, dir_fd=fd)
            try:
                opened = os.fstat(child)
                require((opened.st_dev, opened.st_ino) == (status.st_dev, status.st_ino),
                        "Userdata directory changed during cleanup")
                empty_tree(child, mount_id, check=check, filesystem_id=filesystem_id)
            finally:
                os.close(child)
            os.rmdir(name, dir_fd=fd)
        else:
            os.unlink(name, dir_fd=fd)
    os.fsync(fd)


def clean_userdata(expected_mounts, interlock, *, keep_launcher=True, keep_recordings=False):
    """Clean verified volumes while services that write to userdata are stopped."""
    next_check = 0

    def check():
        nonlocal next_check
        if time.monotonic() >= next_check:
            interlock()
            next_check = time.monotonic() + 2

    check()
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
        require(stat.S_ISDIR(worker.st_mode) and worker.st_uid == 0 and worker.st_mode & 0o077 == 0,
                "Ground Control staging is unsafe")
        preserve = (WORKER,)
        if keep_launcher:
            launcher = os.stat(LAUNCHER, dir_fd=data_fd, follow_symlinks=False)
            require(stat.S_ISREG(launcher.st_mode) and launcher.st_uid == 0 and launcher.st_mode & 0o022 == 0,
                    "Ground Control launcher is unsafe")
            preserve += (LAUNCHER,)
        if MEDIA in volumes:
            # A nonrecursive bind exposes the userdata directory beneath the mounted recording volume.
            private = Path(tempfile.mkdtemp(prefix="ground-control-userdata-", dir="/run"))
            stack.callback(private.rmdir)
            view = private / "userdata"
            view.mkdir()
            stack.callback(view.rmdir)
            subprocess.run(["/bin/mount", "--bind", DATA, view], check=True, timeout=15)
            stack.callback(subprocess.run, ["/bin/umount", view], check=True, timeout=15)
            subprocess.run(["/bin/mount", "--make-private", view], check=True, timeout=15)
            view_fd = os.open(view, DIRECTORY)
            stack.callback(os.close, view_fd)
            view_mount = fd_mount(view_fd)
            original, bound = os.fstat(data_fd), os.fstat(view_fd)
            require((original.st_dev, original.st_ino) == (bound.st_dev, bound.st_ino)
                    and view_mount != expected_mounts[DATA].mount_id, "Could not verify the userdata bind mount")
            underlying = os.open(MEDIA.name, DIRECTORY, dir_fd=view_fd)
            stack.callback(os.close, underlying)
            empty_tree(underlying, view_mount, check=check)
            if not keep_recordings:
                empty_tree(volumes[MEDIA], expected_mounts[MEDIA].mount_id, check=check)
            preserve += ("media",)
        empty_tree(data_fd, expected_mounts[DATA].mount_id, preserve, check)
