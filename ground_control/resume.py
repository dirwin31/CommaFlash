"""Resume a Ground Control install from AGNOS's continue.sh."""

import hashlib
import importlib.resources
import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from . import slots, userdata
from .install import (
    INSTALLER_LOCK, InstallFiles, NativePlatform, keep_awake, parse_marker, private_stage, staging_lock, trusted_file,
)
from .partitions import hardware_model, partition_named
from .release import MAX_DESCRIPTOR, require, verify_descriptor
from .transaction import JOURNAL_FILE, Journal, Phase, Transaction

CACHE = Path("/cache")
ERRORS = (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError)
# From here StarPilot is on the target slot and owns the display.
TRIAL_PHASES = (Phase.TRIAL, Phase.CONFIRM, Phase.FINISH, Phase.DONE)


def trial_marker(release):
    directory = CACHE / "ground-control"
    marker = directory / "pending"
    if not os.path.lexists(marker):
        return None
    require(CACHE.is_mount() and directory.resolve(strict=True) == directory
            and CACHE.stat().st_dev == partition_named("cache").device, "Recovery cache mount changed")
    parse_marker(trusted_file(marker, 16))
    pinned = trusted_file(directory / "pinned-release", MAX_DESCRIPTOR + 64)
    require(hashlib.sha256(pinned[64:]).hexdigest() == release.descriptor_sha256,
            "Recovery cache belongs to another release")
    return marker


def reboot():
    os.sync()
    subprocess.run(["/usr/bin/systemctl", "reboot"], check=True, timeout=15)


class ScreenJob:
    """The parts of the touchscreen flow's backend that a resumed install needs."""

    def __init__(self):
        self.wifi = SimpleNamespace(stop=lambda: None)
        self.reboot = reboot

    def can_abort(self):
        return False


class ResumeInstall(ScreenJob):
    """Finish writing an interrupted install, or give it up."""

    def __init__(self, directory, release, files):
        super().__init__()
        self.directory = directory
        self.release = release
        self.files = files

    def install(self, plan, progress, cancellation):
        with staging_lock(self.directory), keep_awake():
            platform = NativePlatform(self.files, trial_marker(self.release), progress)
            state = Transaction(self.directory, self.release, platform).run()
        require(state == "reboot", "Installation did not reach its reboot boundary")
        self.reboot()
        return state

    def can_abort(self):
        try:
            return Journal.read(self.directory / JOURNAL_FILE).phase == Phase.WRITE
        except ERRORS:
            return False

    def abort(self):
        with staging_lock(self.directory):
            self.files.abort()
        self.reboot()


class StoppedTrial(ScreenJob):
    """Show why the first boot stopped. Trying again is another boot."""

    def __init__(self, error):
        super().__init__()
        self.error = error

    def install(self, plan, progress, cancellation):
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        self.reboot()


def show_screen(backend):
    """Run the touchscreen flow. False when this capsule carries no screen or the panel cannot be opened."""
    try:
        from .recovery.assets import extract
        from .recovery.display import Display, leave_background_group
        from .recovery.ui import Screen

        assets = importlib.resources.files("ground_control") / "assets"
        require(assets.is_dir(), "This resume worker carries no screen")
        leave_background_group()
        directory = Path(tempfile.mkdtemp(prefix="ground-control-resume-"))
        extract(assets, directory)
        display = Display(directory, use_agnos_display=True)
    except (ImportError, *ERRORS) as error:
        print(f"Ground Control cannot show its screen. {error}", flush=True)
        return False
    Screen(display, backend, "resume").run()
    return True


def pause(error):
    """Leave the AGNOS session and durable state available for recovery."""
    print(f"Ground Control paused. {error}", flush=True)
    while True:
        signal.pause()


def resume(directory, release, files):
    journal = Journal.read(directory / JOURNAL_FILE)
    # While still writing, nothing else is on the screen: show progress and let a failure be retried.
    if journal.phase not in TRIAL_PHASES and slots.boot_state().running == journal.original:
        if show_screen(ResumeInstall(directory, release, files)):
            return
    try:
        resume_install(directory, release, files)
    except ERRORS as error:
        print(f"Ground Control stopped. {error}", flush=True)
        if not show_screen(StoppedTrial(error)):
            raise


def resume_install(directory, release, files):
    with staging_lock(directory):
        platform = NativePlatform(files, trial_marker(release), print)
        transaction = Transaction(directory, release, platform)
        try:
            with keep_awake():
                state = transaction.run()
                if state == "reboot":
                    reboot()
                    return
                deadline = time.monotonic() + 150
                while state == "waiting-for-health":
                    require(time.monotonic() < deadline, "StarPilot first boot did not reach a healthy offroad UI")
                    time.sleep(0.5)
                    state = transaction.run()
            require(state == "complete" and transaction.load().phase == Phase.DONE, "Unexpected installation result")
            files.finalize()
        except ERRORS:
            if platform.trial is not None:
                platform.trial.stop()
            raise
    print("Ground Control installation complete.", flush=True)
    if platform.trial is not None:
        try:
            platform.trial.allow_updates()
            platform.trial.process.wait()
        finally:
            platform.trial.close()
    else:
        os.execv("/usr/sbin/runuser", ["runuser", "-u", "comma", "--", str(files.launcher)])


def main():
    try:
        require(os.geteuid() == 0 and Path("/AGNOS").exists(), "Run resume through the AGNOS boot launcher")
        userdata.mounts_at_userdata()
        directory = private_stage(userdata.DATA)
        # Factory setup runs continue.sh while its installer is still open. Wait for that to exit first.
        with staging_lock(directory, INSTALLER_LOCK, wait=True):
            pass
        files = InstallFiles(userdata.DATA, directory)
        channel = trusted_file(directory / "channel", 16).strip().decode()
        pinned = trusted_file(directory / "pinned-release", MAX_DESCRIPTOR + 64)
        with importlib.resources.as_file(importlib.resources.files("ground_control") / "release.pub.pem") as key:
            release = verify_descriptor(pinned[64:], pinned[:64], key, channel, hardware_model())
        resume(directory, release, files)
    except ERRORS as error:
        pause(error)


if __name__ == "__main__":
    main()
