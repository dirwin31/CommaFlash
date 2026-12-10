"""Resume a Ground Control install from AGNOS's continue.sh."""

import hashlib
import importlib.resources
import os
import subprocess
import time
import tempfile
from pathlib import Path

from . import userdata
from .install import InstallFiles, NativePlatform, private_stage, trusted_file
from .partitions import hardware_model, partition_named
from .release import MAX_DESCRIPTOR, require, verify_descriptor
from .transaction import Phase, Transaction

CACHE = Path("/cache")


def trial_marker(release):
    directory = CACHE / "ground-control"
    marker = directory / "pending"
    if not os.path.lexists(marker):
        return None
    require(CACHE.is_mount() and directory.resolve(strict=True) == directory
            and CACHE.stat().st_dev == partition_named("cache").device, "Recovery cache mount changed")
    pinned = trusted_file(directory / "pinned-release", MAX_DESCRIPTOR + 64)
    require(hashlib.sha256(pinned[64:]).hexdigest() == release.descriptor_sha256,
            "Recovery cache belongs to another release")
    return marker


def main():
    try:
        require(os.geteuid() == 0 and Path("/AGNOS").exists(), "Run resume through the AGNOS boot launcher")
        userdata.mounts_at_userdata()
        directory = private_stage(userdata.DATA)
        files = InstallFiles(userdata.DATA, directory)
        channel = trusted_file(directory / "channel", 16).strip().decode()
        pinned = trusted_file(directory / "pinned-release", MAX_DESCRIPTOR + 64)
        with importlib.resources.as_file(importlib.resources.files("ground_control") / "release.pub.pem") as key:
            release = verify_descriptor(pinned[64:], pinned[:64], key, channel, hardware_model())
        with tempfile.TemporaryDirectory(prefix="ground-control-resume-", dir="/run") as temp:
            bundled = importlib.resources.files("ground_control") / "admission"
            admission = None
            if bundled.is_file():
                admission = Path(temp, "admission")
                admission.write_bytes(bundled.read_bytes())
                admission.chmod(0o700)
            resume_install(directory, release, files, admission)
    except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError) as error:
        print(f"Ground Control paused. {error}", flush=True)
        # Leave the AGNOS session and durable state available for recovery.
        import signal
        while True:
            signal.pause()


def resume_install(directory, release, files, admission):
    platform = NativePlatform(files, trial_marker(release), print, admission)
    transaction = Transaction(directory, release, platform)
    state = transaction.run()
    if state == "reboot":
        subprocess.run(["/usr/bin/systemctl", "reboot"], check=True, timeout=15)
        return
    deadline = time.monotonic() + 150
    while state == "waiting-for-health":
        require(time.monotonic() < deadline, "StarPilot first boot did not reach a healthy offroad UI")
        time.sleep(0.5)
        state = transaction.run()
    require(state == "complete" and transaction.load().phase == Phase.DONE, "Unexpected installation result")
    files.finish_handoff()
    fd = os.open(directory, userdata.DIRECTORY)
    try:
        userdata.empty_tree(fd, userdata.fd_mount(fd))
    finally:
        os.close(fd)
    directory.rmdir()
    print("Ground Control installation complete.", flush=True)
    if platform.trial is not None:
        platform.trial.close()
        platform.trial.process.wait()
    else:
        os.execv("/usr/sbin/runuser", ["runuser", "-u", "comma", "--", str(files.launcher)])


if __name__ == "__main__":
    main()
