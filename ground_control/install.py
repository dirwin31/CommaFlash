"""Connect the durable installation transaction to AGNOS and recovery."""

import fcntl
import hashlib
import io
import os
import pwd
import re
import stat
import subprocess
import tempfile
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path

from . import slots, userdata, wifi
from .partitions import InactivePartitions, hardware_model, partition_named
from .release import atomic_file, file_matches, require
from .transaction import JOURNAL_FILE, Journal, Phase
from .trial import TrialBoot, verify_trial_support

STAGE_LAUNCHER = b"""#!/bin/bash
exec /usr/bin/sudo -n /usr/bin/python3 -I /data/.ground-control/resume.pyz
"""
NORMAL_LAUNCHER = b"""#!/bin/bash
cd /data/openpilot
exec ./launch_openpilot.sh
"""
ADMISSION = Path("/usr/libexec/ground-control-admission")
RESUME_CAPSULE = "resume.pyz"
MAX_RESUME_CAPSULE = 1024**2
ADMISSION_MEMBER = "ground_control/admission"
RESUME_MEMBERS = ("__main__.py", "ground_control/resume.py", "ground_control/release.pub.pem")
ADMISSION_RESPONSES = {
    None: ("parked external-power writers-stopped\n",
           "Installation requires external power, a parked device and stopped userdata writers"),
    "--protocol": ("ground-control-admission 2\n", "The power and offroad provider lacks trial confirmation support"),
    "--confirm-trial": ("parked external-power\n", "Trial confirmation requires external power and a parked device"),
}
STAGING_LOCK = ".stage.lock"


def executable(path, data):
    def write(output):
        output.write(data)
        os.fchmod(output.fileno(), 0o755)

    atomic_file(path, write)


def trusted_file(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        status = os.fstat(source.fileno())
        require(stat.S_ISREG(status.st_mode) and status.st_uid == 0 and not status.st_mode & 0o022
                and 0 < status.st_size <= limit, "Unsafe Ground Control transaction file")
        return source.read(limit + 1)


def admission_source(provider=None):
    return ADMISSION if provider is None else provider


def capsule_admission(data):
    """Read the one admission provider from a validated resume capsule."""
    require(0 < len(data) <= MAX_RESUME_CAPSULE, "Ground Control resume capsule exceeds its size limit")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as capsule:
            names = capsule.namelist()
            require(all(names.count(name) == 1 for name in RESUME_MEMBERS), "Invalid Ground Control resume capsule")
            require(names.count(ADMISSION_MEMBER) <= 1, "Resume capsule has multiple admission providers")
            if ADMISSION_MEMBER in names:
                member = capsule.getinfo(ADMISSION_MEMBER)
                require(0 < member.file_size <= MAX_RESUME_CAPSULE
                        and member.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        and not member.flag_bits & 1, "Invalid resume admission provider")
                return capsule.read(member)
    except zipfile.BadZipFile:
        raise ValueError("Invalid Ground Control resume capsule") from None
    return None


def prepare_resume_capsule(path, provider=None):
    """Carry the exact admission helper used by the installer into the trial."""
    data = trusted_file(path, MAX_RESUME_CAPSULE)
    bundled = capsule_admission(data)
    helper = trusted_file(admission_source(provider), MAX_RESUME_CAPSULE)
    require(len(helper) <= MAX_RESUME_CAPSULE, "Invalid resume admission provider")
    if bundled is not None:
        require(bundled == helper, "Resume capsule and installer use different admission providers")
        return data
    stream = io.BytesIO(data)
    member = zipfile.ZipInfo(ADMISSION_MEMBER)
    member.compress_type = zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(stream, "a") as capsule:
        capsule.writestr(member, helper)
    require(stream.tell() <= MAX_RESUME_CAPSULE, "Ground Control resume capsule exceeds its size limit")
    return stream.getvalue()


@contextmanager
def resume_admission(path):
    helper = capsule_admission(trusted_file(path, MAX_RESUME_CAPSULE))
    if helper is None:
        yield None
        return
    with tempfile.TemporaryDirectory(prefix="ground-control-admission-", dir="/run") as directory:
        provider = Path(directory, "admission")
        executable(provider, helper)
        yield provider


def private_stage(root, *, create=True):
    directory = root / userdata.WORKER
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    status = directory.lstat()
    require(stat.S_ISDIR(status.st_mode) and status.st_uid == 0 and status.st_mode & 0o077 == 0
            and status.st_dev == root.stat().st_dev, "Unsafe Ground Control staging directory")
    return directory


def blkid(path, field):
    process = subprocess.run(["/usr/sbin/blkid", "-p", "-s", field, "-o", "value", path],
                             text=True, capture_output=True, timeout=10, check=False)
    return process.stdout.strip() if process.returncode == 0 else ""


def verify_admission(provider=None, *, operation=None):
    provider = admission_source(provider)
    require(provider.is_file(), "This build lacks a qualified power and offroad provider")
    status = provider.lstat()
    require(stat.S_ISREG(status.st_mode) and status.st_uid == 0 and not status.st_mode & 0o022,
            "The power and offroad provider is unsafe")
    response, error = ADMISSION_RESPONSES[operation]
    command = [provider]
    if operation is not None:
        command.append(operation)
    status = subprocess.run(command, text=True, capture_output=True, timeout=5, check=False)
    require(status.returncode == 0 and status.stdout == response, error)


@contextmanager
def staging_lock(directory):
    fd = os.open(directory / STAGING_LOCK, os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+b") as lock:
        status = os.fstat(lock.fileno())
        require(stat.S_ISREG(status.st_mode) and status.st_uid == 0 and not status.st_mode & 0o077,
                "Unsafe staging lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def discard_uncommitted_stage(stage):
    require(not os.path.lexists(stage / JOURNAL_FILE), "Cannot discard a pending install")
    clear_stage(stage, (STAGING_LOCK,))


def clear_stage(stage, preserve):
    fd = os.open(stage, userdata.DIRECTORY)
    try:
        userdata.empty_tree(fd, userdata.fd_mount(fd), preserve)
    finally:
        os.close(fd)


def sync_directory(directory):
    fd = os.open(directory, userdata.DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class InstallFiles:
    def __init__(self, root, directory):
        self.root = root
        self.directory = directory
        self.launcher = root / userdata.LAUNCHER
        self.checkout = root / "openpilot"
        self.staged_checkout = directory / "checkout"
        self.profile = directory / "wifi.nmconnection"
        self.capsule = directory / RESUME_CAPSULE
        self.installed_profile = root / wifi.PROFILE_SUBDIR / "ground-control.nmconnection"

    def verify_staged(self, release):
        verify_trial_support(self.staged_checkout, release)
        for image in release.images:
            require(file_matches(self.directory / image.name, image.raw_size, image.raw_sha256),
                    f"Prepared image {image.name} failed verification")
        trusted_file(self.profile, wifi.MAX_KEYFILE)
        trusted_file(self.capsule, MAX_RESUME_CAPSULE)

    def verify_resume_admission(self, provider):
        bundled = capsule_admission(trusted_file(self.capsule, MAX_RESUME_CAPSULE))
        if bundled is not None:
            require(bundled == trusted_file(admission_source(provider), MAX_RESUME_CAPSULE),
                    "Staged resume capsule uses a different admission provider")

    def promote(self, release, uid, gid, guard=lambda: None):
        if os.path.lexists(self.staged_checkout):
            require(not os.path.lexists(self.checkout), "Userdata cleanup left a checkout behind")
            verify_trial_support(self.staged_checkout, release)
            guard()
            next_check = time.monotonic() + 2
            for directory, subdirectories, files in os.walk(self.staged_checkout, followlinks=False):
                for name in (*subdirectories, *files):
                    if time.monotonic() >= next_check:
                        guard()
                        next_check = time.monotonic() + 2
                    os.lchown(Path(directory, name), uid, gid)
            guard()
            os.chown(self.staged_checkout, uid, gid)
            self.staged_checkout.rename(self.checkout)
            sync_directory(self.directory)
            sync_directory(self.root)
        verify_trial_support(self.checkout, release)
        require(self.checkout.stat().st_uid == uid and self.checkout.stat().st_gid == gid,
                "Installed StarPilot checkout has unexpected ownership")
        profile = trusted_file(self.profile, wifi.MAX_KEYFILE)
        guard()
        profile_dir = self.installed_profile.parent
        # StarPilot reads other things under etc, so a private umask must not close those parents.
        for parent in (profile_dir.parent.parent, profile_dir.parent):
            parent.mkdir(exist_ok=True)
            require(parent.resolve(strict=True) == parent, "Unsafe Wi-Fi restore directory")
            parent.chmod(0o755)
        profile_dir.mkdir(mode=0o700, exist_ok=True)
        require(profile_dir.resolve(strict=True) == profile_dir, "Unsafe Wi-Fi restore directory")
        atomic_file(self.installed_profile, lambda target: target.write(profile))
        os.sync()

    def verify_wifi_profile(self):
        expected = trusted_file(self.profile, wifi.MAX_KEYFILE)
        require(wifi.read_keyfile(self.installed_profile) == expected,
                "Retained Wi-Fi profile changed before trial confirmation")

    def install_handoff(self):
        executable(self.launcher, STAGE_LAUNCHER)

    def finish_handoff(self):
        executable(self.launcher, NORMAL_LAUNCHER)

    def completed_handoff(self):
        journal = self.directory / JOURNAL_FILE
        if not os.path.lexists(journal):
            return False
        try:
            launcher = trusted_file(self.launcher, len(NORMAL_LAUNCHER))
        except (OSError, ValueError):
            return False
        return launcher == NORMAL_LAUNCHER and Journal.read(journal).phase == Phase.DONE

    def cleanup_completed(self):
        """Reclaim retired metadata while holding the staging lock."""
        require(self.completed_handoff(), "Cannot reclaim an unfinished install")
        clear_stage(self.directory, (JOURNAL_FILE, STAGING_LOCK))
        (self.directory / JOURNAL_FILE).unlink()
        sync_directory(self.directory)

    def finalize(self):
        """Restore normal boot while preserving enough state to retry every step."""
        require(Journal.read(self.directory / JOURNAL_FILE).phase == Phase.DONE, "Cannot finalize an unfinished install")
        clear_stage(self.directory, ("resume.pyz", "channel", "pinned-release", JOURNAL_FILE, "transaction.lock", STAGING_LOCK))
        self.finish_handoff()
        self.cleanup_completed()


class NativePlatform:
    def __init__(self, files, marker=None, progress=lambda *_: None, admission=None):
        self.files = files
        self.marker = marker
        self.progress = progress
        self.admission = admission
        self.layout = None
        self.trial = None
        self.mounts = None

    def model(self):
        return hardware_model()

    def filesystem_id(self):
        mounts = userdata.mounts_at_userdata()
        partition = partition_named("userdata")
        identity = []
        for path, mount in sorted(mounts.items()):
            source = partition.path if path == userdata.DATA else Path(mount.source)
            uuid = blkid(source, "UUID")
            require(re.fullmatch(r"[a-fA-F0-9-]{8,64}", uuid), "Could not verify userdata filesystem identity")
            identity.append(f"{path}:{source.name}:{uuid}")
        identity.append(f"{partition.start}:{partition.size}")
        return hashlib.sha256("\n".join(identity).encode()).hexdigest()

    def boot_state(self):
        return slots.boot_state()

    def check_admission(self, *, operation=None):
        verify_admission(self.admission, operation=operation)

    def preflight(self, release, journal):
        self.check_admission()
        require(self.files.root == userdata.DATA and self.files.directory == private_stage(userdata.DATA),
                "Unexpected Ground Control staging path")
        require(self.filesystem_id() == journal.filesystem_id, "Userdata changed during installation")
        current = userdata.mounts_at_userdata()
        require(self.mounts is None or current == self.mounts, "Userdata mount layout changed")
        self.mounts = current
        if self.layout is None:
            self.check_admission(operation="--protocol")
            self.files.verify_resume_admission(self.admission)
            self.layout = InactivePartitions(release.images, journal.target)
        else:
            self.layout.check()

    def prepare_write(self, release, journal):
        self.progress("Verifying files")
        self.files.verify_staged(release)
        self.check_admission()
        self.files.install_handoff()
        if self.marker:
            self.check_admission()
            atomic_file(self.marker, lambda target: target.write(b"prepare\n"))

    def make_unbootable(self, target):
        slots.make_unbootable(target, self.check_admission)

    def verify_unbootable(self, target):
        slots.verify_unbootable(target)

    def image_matches(self, slot, image):
        self.progress(f"Verifying {image.name}")
        return self.layout.image_matches(slot, image)

    def write_image(self, slot, image):
        self.progress(f"Writing {image.name}")
        self.layout.write_image(slot, image, self.files.directory / image.name, self.check_admission)

    def clean(self):
        self.progress("Removing old userdata")
        userdata.clean_userdata(self.mounts, self.check_admission)

    def install_checkout(self, release):
        self.progress("Installing StarPilot")
        comma = pwd.getpwnam("comma") if Path("/AGNOS").exists() else None
        self.files.promote(release, comma.pw_uid if comma else 1000, comma.pw_gid if comma else 1000,
                           self.check_admission)

    def select(self, target):
        self.progress("Selecting trial boot")
        if self.marker:
            self.check_admission()
            atomic_file(self.marker, lambda output: output.write(f"trial-{target}\n".encode()))
        slots.select(target, self.check_admission)

    def verify_selection(self, target):
        slots.verify_selection(target)

    def launch_trial(self, release):
        if self.trial is None:
            self.trial = TrialBoot(self.files.checkout, release)
            self.trial.start()
        require(self.trial.process.poll() is None, "StarPilot exited during first boot")

    def healthy(self, release):
        return self.trial is not None and self.trial.healthy()

    def slot_successful(self, target):
        return slots.successful(target)

    def mark_successful(self, target):
        self.files.verify_wifi_profile()
        self.check_admission(operation="--confirm-trial")
        require(self.trial is not None and self.trial.healthy(), "StarPilot trial UI is no longer healthy")
        slots.mark_successful(target)

    def finish(self):
        if self.marker:
            (self.marker.parent / "recovery.json").unlink(missing_ok=True)
            sync_directory(self.marker.parent)
            self.marker.unlink(missing_ok=True)
            sync_directory(self.marker.parent)
