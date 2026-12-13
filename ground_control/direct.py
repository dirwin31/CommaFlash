"""Explicit GitHub recovery. Never resume unsigned content through the signed installer."""

import contextlib
import os
import pwd
import re
import shutil
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import github_source, slots, userdata, writers
from .download_check import check_image
from .install import (
    INSTALLER_LOCK, LOCKS, InstallFiles, NativePlatform, executable, keep_awake, private_stage,
    staging_lock, sync_directory,
)
from .partitions import InactivePartitions, hardware_model
from .recovery.install import profile_for
from .recovery.options import Options
from .recovery.storage import RecoveryStorage, cache_partition, mount_recordings, recording_identity, recoverable_cache
from .release import HTTPSRedirect, atomic_file, file_matches, require
from .transaction import BootState, JOURNAL_FILE


@dataclass(frozen=True)
class Plan:
    options: Options
    source: github_source.Source
    model: str
    boot: BootState
    filesystem: str
    media: bool
    cache_device: int

    @property
    def target(self):
        return "b" if self.boot.running == "a" else "a"


def check_cache(cache, device):
    require(cache.is_mount() and cache.stat().st_dev == device, "Unexpected cache device")
    directory = cache / "ground-control"
    require(not directory.is_symlink() and not any(os.path.lexists(directory / name)
            for name in ("pending", "recovery.json")), "Finish the pending recovery first")


@contextlib.contextmanager
def volumes(independent, model):
    writers.require_writers_stopped()
    with contextlib.ExitStack() as stack:
        cache = Path("/cache")
        if independent:
            cache = stack.enter_context(recoverable_cache()).parent
        check_cache(cache, cache_partition().device)
        if independent:
            storage = RecoveryStorage(model, writers.require_writers_stopped, cache / "ground-control")
            mount_recordings(storage.mount_existing(), recording_identity(), storage.preflight)
        userdata.mounts_at_userdata(allow_update_overlay=True)
        yield cache


def inspect(options, source, model, cache):
    options.validate()
    require(hardware_model() == model and bool(source.images) == options.flash
            and bool(source.keys) == bool(options.ssh), "Recovery selection changed")
    root = userdata.DATA
    stage = root / userdata.WORKER
    worker = NativePlatform(InstallFiles(root, stage))
    worker.check_writers()
    device = cache_partition().device
    check_cache(cache, device)
    if options.erase and not options.factory_reset:
        writers.require_writers_stopped(cache)
    if os.path.lexists(stage):
        private_stage(root, create=False)
        require(not os.path.lexists(stage / JOURNAL_FILE), "Finish the signed installation first")
    mounts = userdata.mounts_at_userdata(allow_update_overlay=True)
    boot = slots.boot_state()
    require(boot.running == boot.selected, "Another slot is scheduled to boot")
    plan = Plan(options, source, model, boot, worker.filesystem_id(mounts=mounts), userdata.MEDIA in mounts, device)
    if options.flash:
        InactivePartitions(source.images, plan.target)
    return plan


def review(options, model, independent):
    options.validate()
    source = (github_source.Source() if options.factory_reset else
              github_source.resolve(urllib.request.build_opener(HTTPSRedirect()), options, model))
    with volumes(independent, model) as cache:
        return inspect(options, source, model, cache)


def seed_settings(seed, plan):
    options = plan.options
    if options.ssh:
        params = seed / "params/recovery"
        params.mkdir(parents=True)
        (params.parent / "d").symlink_to("recovery")
        for name, value in (("GithubUsername", options.ssh), ("GithubSshKeys", "\n".join(plan.source.keys) + "\n"),
                            ("SshEnabled", "1")):
            atomic_file(params / name, lambda output: output.write(value.encode()))
    if options.ssid:
        directory = seed / "etc/NetworkManager/system-connections"
        directory.mkdir(parents=True, mode=0o700)
        directory.parent.chmod(0o755)
        directory.parent.parent.chmod(0o755)
        profile = profile_for(options.ssid.encode(), options.psk)
        atomic_file(directory / "ground-control.nmconnection", lambda output: output.write(profile))


def launcher(boot_id):
    # AGNOS factory setup starts continue.sh as soon as it appears, even before the installer exits.
    require(re.fullmatch("[a-f0-9-]{36}", boot_id), "Invalid running boot ID")
    return f"""#!/bin/bash
set -e
boot=$(cat /proc/sys/kernel/random/boot_id)
if [[ "$boot" == "{boot_id}" ]]; then
  exec sleep infinity
fi
cd /data/openpilot
exec ./launch_openpilot.sh
""".encode()


def prepare(work, plan, progress, cancellation):
    def report(text):
        cancellation.check()
        progress(text)

    opener = urllib.request.build_opener(HTTPSRedirect())
    seed = work / "seed"
    seed.mkdir()
    options = plan.options
    if options.install:
        github_source.checkout(opener, seed / "openpilot", plan.source.repo, plan.source.revision, options.branch, report)
        executable(seed / userdata.LAUNCHER, launcher(plan.boot.boot_id))
    seed_settings(seed, plan)
    comma = pwd.getpwnam("comma") if Path("/AGNOS").exists() else None
    uid, gid = (comma.pw_uid, comma.pw_gid) if comma else (1000, 1000)
    for folder in ("openpilot", "params"):
        tree = seed / folder
        if tree.exists():
            for directory, dirs, files in os.walk(tree):
                cancellation.check()
                os.chown(directory, uid, gid)
                for name in files + dirs:
                    os.lchown(Path(directory, name), uid, gid)
    for image in plan.source.images:
        report("Fetching " + image.name)
        path = work / image.name
        atomic_file(path, lambda out: check_image(opener, image, lambda msg: report(image.name + msg), out))
        require(file_matches(path, image.raw_size, image.raw_sha256), "Staged image failed verification")
    os.sync()


def erase(work, cache, mounts, guard, *, clear_cache):
    next_check = 0

    def check():
        nonlocal next_check
        if time.monotonic() >= next_check:
            guard()
            next_check = time.monotonic() + 2

    guard()
    userdata.release_update_overlay()
    guard()
    root = userdata.DATA
    if clear_cache:
        fd = os.open(cache, userdata.DIRECTORY)
        try:
            require(os.fstat(fd).st_dev == cache.stat().st_dev, "Cache changed")
            userdata.empty_tree(fd, userdata.fd_mount(fd), check=check)
        finally:
            os.close(fd)
    userdata.clean_userdata(mounts, guard, keep_launcher=False, keep_recordings=True)
    stage = work.parent
    fd = os.open(stage, userdata.DIRECTORY)
    try:
        userdata.empty_tree(fd, userdata.fd_mount(fd), (*LOCKS, work.name), check)
    finally:
        os.close(fd)
    seed = work / "seed"
    for entry in sorted(seed.iterdir(), key=lambda path: path.name == userdata.LAUNCHER):
        guard()
        require(not os.path.lexists(root / entry.name), "Unexpected file in cleaned userdata")
        entry.rename(root / entry.name)
        sync_directory(root)
    os.sync()


def commit(work, plan, cache, mounts, progress, guard):
    if plan.options.flash:
        layout = InactivePartitions(plan.source.images, plan.target)
        slots.make_unbootable(plan.target, guard)
        for image in plan.source.images:
            guard()
            slots.verify_unbootable(plan.target)
            progress("Writing " + image.name)
            layout.write_image(plan.target, image, work / image.name, guard)
            progress("Verifying " + image.name)
            require(layout.image_matches(plan.target, image), "AGNOS readback failed")
    if plan.options.erase:
        progress("Deleting old data")
        erase(work, cache, mounts, guard, clear_cache=not plan.options.factory_reset)
    if plan.options.flash:
        progress("Selecting verified slot")
        layout.check()
        slots.verify_unbootable(plan.target)
        slots.select(plan.target, guard)
    return "reboot"


def run(plan, progress, cancellation, independent):
    plan.options.validate()
    with volumes(independent, plan.model) as cache, keep_awake():
        root = userdata.DATA
        stage = private_stage(root)
        mounts = userdata.mounts_at_userdata(allow_update_overlay=True)
        identity = stage.stat()

        def guard():
            writers.require_writers_stopped()
            check_cache(cache, plan.cache_device)
            if plan.options.erase and not plan.options.factory_reset:
                writers.require_writers_stopped(cache)
            require(slots.boot_state() == plan.boot and os.path.samestat(identity, private_stage(root, create=False).stat())
                    and not os.path.lexists(stage / JOURNAL_FILE)
                    and userdata.mounts_at_userdata(allow_update_overlay=True) == mounts, "Recovery target changed")

        with (
            staging_lock(stage, INSTALLER_LOCK), staging_lock(stage),
            tempfile.TemporaryDirectory(prefix="direct-", dir=stage) as tmp,
        ):
            guard()
            work = Path(tmp)
            # Only reclaim private downloads from interrupted GitHub installs.
            for stale in stage.glob("direct-*"):
                if stale != work and not stale.is_symlink() and stale.is_dir():
                    guard()
                    shutil.rmtree(stale)
            prepare(work, plan, progress, cancellation)
            guard()
            require(inspect(plan.options, plan.source, plan.model, cache) == plan, "Reviewed target changed")
            cancellation.commit()
            return commit(work, plan, cache, mounts, progress, guard)
