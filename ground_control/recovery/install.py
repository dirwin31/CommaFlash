"""Turn independent recovery review and gesture consent into a resumable installation."""

import configparser
import io
import os
import re
import subprocess
import zipfile
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from ground_control import slots, userdata, wifi, writers
from ground_control.install import (
    MAX_RESUME_CAPSULE, RESUME_CAPSULE, InstallFiles, NativePlatform, activation_intent, blkid, check_resume_capsule,
    discard_uncommitted_stage, parse_marker, private_stage, staging_lock, trusted_file,
)
from ground_control.partitions import InactivePartitions
from ground_control.release import MAX_DESCRIPTOR, Release, atomic_file, require, stage_release
from ground_control.transaction import Phase, Transaction
from ground_control.trial import verify_trial_support
from ground_control.recovery import wifi_cache
from ground_control.recovery.assets import FONTS, LIBRARIES, UI_MODULES
from ground_control.recovery.cancel import Cancellation, InstallCancelled
from ground_control.recovery.provision import Phase as PreparationPhase, PinnedRelease, RecoveryPreparation
from ground_control.recovery.storage import (
    RecoveryStorage, mount_recordings, recording_identity, recoverable_cache, verify_recording_mount,
)

RECOVERY_ROOT = Path("/recovery")


def resume_capsule(boot_root):
    """Add the trusted recovery UI to the worker that the next AGNOS boot runs."""
    base = check_resume_capsule(trusted_file(boot_root / RESUME_CAPSULE, MAX_RESUME_CAPSULE))
    modules = [(boot_root / "ground_control/recovery" / name, f"ground_control/recovery/{name}")
               for name in ("assets.py", *UI_MODULES)]
    assets = [boot_root / name for name in (*FONTS, "Inter-LICENSE.txt", "openpilot-LICENSE.txt", "screen.so")]
    assets.extend(sorted(boot_root.glob("*.gci")))
    libraries = boot_root / "resume-libraries"
    assets.extend(libraries / name for name in (*LIBRARIES, *(f"{package}-LICENSE.txt" for package in LIBRARIES.values())))
    entries = [*modules, *((path, f"ground_control/assets/{path.name}") for path in assets)]
    output = io.BytesIO(base)
    # Recovery initramfs files have mtime zero, which ZIP encodes as its minimum timestamp.
    with zipfile.ZipFile(output, "a", compression=zipfile.ZIP_DEFLATED, strict_timestamps=False) as capsule:
        directories = ("ground_control/recovery/", "ground_control/assets/")
        require(set(capsule.namelist()).isdisjoint((*directories, *(name for _, name in entries))),
                "Resume capsule already contains screen files")
        for directory in directories:
            capsule.mkdir(directory)
        for path, name in entries:
            capsule.write(path, name)
    return check_resume_capsule(output.getvalue())


@dataclass(frozen=True)
class Review:
    release: Release
    model: str
    partition: str
    original: str
    target: str
    reformat: bool
    resumed: bool
    media_id: str

    @property
    def media(self):
        return bool(self.media_id)


def profile_for(ssid, psk):
    require(1 <= len(ssid) <= 32 and (psk is None or re.fullmatch(r"[0-9a-f]{64}", psk)), "Invalid Wi-Fi profile")
    config = configparser.ConfigParser(interpolation=None)
    config["connection"] = {"id": "Ground Control Wi-Fi", "uuid": str(uuid4()), "type": "wifi", "autoconnect": "true"}
    config["wifi"] = {"ssid": ";".join(str(byte) for byte in ssid) + ";", "mode": "infrastructure"}
    if psk is not None:
        config["wifi-security"] = {"key-mgmt": "wpa-psk", "proto": "rsn", "psk": psk}
    config["ipv4"] = {"method": "auto"}
    config["ipv6"] = {"method": "auto"}
    with io.StringIO() as output:
        config.write(output, space_around_delimiters=False)
        return output.getvalue().encode()


def cached_release(cache, key, model):
    path = cache / "pinned-release"
    if not os.path.lexists(cache / "pending"):
        return None
    parse_marker(trusted_file(cache / "pending", 16))
    channel = trusted_file(cache / "channel", 16).strip().decode()
    return PinnedRelease.read(path, key, channel, model)


class RecoveryInstaller:
    def __init__(self, model, boot_root=RECOVERY_ROOT):
        self.model = model
        self.boot_root = boot_root

    def review(self, pinned):
        require(pinned.release.model == self.model, "Release is selected for a different comma model")
        require(pinned.release.recovery and pinned.release.trial_protocol == 1,
                "This release lacks the StarPilot first-boot handoff. Use USB recovery.")
        writers.require_writers_stopped()
        with recoverable_cache(readonly=True) as cache:
            return self.inspect(pinned, cache)

    def saved_install(self, key):
        """Find a pinned, fully staged installation without connecting to Wi-Fi."""
        with recoverable_cache(readonly=True) as cache:
            pinned = cached_release(cache, key, self.model)
            if pinned is None:
                return None
            try:
                if not self.can_resume_offline(pinned, cache):
                    return None
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                return pinned, None, str(error)
        try:
            return pinned, self.review(pinned), ""
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return pinned, None, str(error)

    def can_resume_offline(self, pinned, cache):
        storage = RecoveryStorage(self.model, writers.require_writers_stopped, cache)
        preparation = RecoveryPreparation(cache, storage, None)
        plan = preparation.load() if os.path.lexists(preparation.path) else None
        if plan is not None and plan.phase != PreparationPhase.READY:
            return False
        with storage.probe_userdata() as root:
            if root is None or not os.path.lexists(root / userdata.WORKER):
                return False
            stage = private_stage(root, create=False)
            transaction = Transaction(stage, pinned.release, None)
            descriptor = pinned.release.descriptor_sha256
            if plan is not None:
                require((plan.release, plan.channel, plan.model, plan.partition, plan.filesystem)
                        == (descriptor, pinned.release.channel, self.model, storage.partition_identity(),
                            blkid(storage.partition.path, "UUID")), "Prepared recovery storage changed")
            if os.path.lexists(transaction.path):
                journal = transaction.load()
                require(journal.descriptor_sha256 == descriptor and journal.model == self.model
                        and journal.phase != Phase.DONE, "Saved installation differs from the signed release")
            elif plan is None:
                return False
            require(trusted_file(stage / "pinned-release", MAX_DESCRIPTOR + 64) == pinned.signature + pinned.descriptor,
                    "Userdata and recovery cache pin different releases")
            trusted_file(InstallFiles(root, stage).profile, wifi.MAX_KEYFILE)
        return True

    def inspect(self, pinned, cache):
        media = recording_identity()
        verify_recording_mount(media)
        existing = cache / "recording-volume"
        if os.path.lexists(cache / "pending"):
            require(trusted_file(existing, 64).strip().decode() == media, "Reviewed recording scope changed")
        storage = RecoveryStorage(self.model, writers.require_writers_stopped, cache)
        recovery = RecoveryPreparation(cache, storage, None)
        boot = slots.boot_state()
        expected = parse_marker(trusted_file(cache / "pending", 16)) if os.path.lexists(cache / "pending") else b""
        target = "b" if boot.running == "a" else "a"
        intent, trial = activation_intent(target), f"trial-{target}".encode()
        require(expected not in (f"trial-{boot.running}".encode(), activation_intent(boot.running)),
                "The trial slot is running. Restart to continue first boot.")
        if boot.running != boot.selected:
            require(expected in (intent, trial), "Current boot and selected slot disagree. Use USB recovery.")
        elif expected in (intent, trial):
            message = "The trial slot is no longer selected. Use USB recovery."
            with storage.probe_userdata() as root:
                require(root is not None and os.path.lexists(root / userdata.WORKER), message)
                stage = private_stage(root, create=False)
                transaction = Transaction(stage, pinned.release, None)
                require(os.path.lexists(transaction.path), message)
                journal = transaction.load()
                require((journal.descriptor_sha256, journal.model, journal.original, journal.target)
                        == (pinned.release.descriptor_sha256, self.model, boot.running, target), message)
                require(journal.phase == Phase.ACTIVATE and (expected == intent or journal.boot_id == boot.boot_id),
                        message)
                if journal.boot_id != boot.boot_id:
                    slots.verify_activation_retry(target)
        InactivePartitions(pinned.release.images, target)
        if os.path.lexists(recovery.path):
            plan = recovery.load()
            require(plan.release == pinned.release.descriptor_sha256, "Recovery already has a different release")
            reformat = True
        else:
            reformat = storage.cannot_mount_userdata()
        return Review(pinned.release, self.model, storage.partition_identity(), boot.running, target, reformat,
                      os.path.lexists(cache / "pending"), media)

    def run(self, pinned, review, profile, progress, cancellation):
        require(pinned.release.model == self.model, "Release is selected for a different comma model")
        require(pinned.release.trial_protocol == 1 and pinned.release.recovery, "Incompatible recovery release")
        cancellation.check()
        capsule = resume_capsule(self.boot_root) if profile is not None else None
        cancellation.check()
        writers.require_writers_stopped()
        with recoverable_cache() as cache, staging_lock(cache):
            require(self.inspect(pinned, cache) == review, "The reviewed install target changed")
            storage = RecoveryStorage(self.model, writers.require_writers_stopped, cache)
            persisted = cached_release(cache, self.boot_root / "release.pub.pem", self.model)
            require(persisted is None or persisted.release == pinned.release, "Recovery already has a different release")
            if profile is None:
                require(persisted is not None and self.can_resume_offline(pinned, cache),
                        "Connect to Wi-Fi to finish preparing the release")
            pinned.save(cache / "pinned-release")
            atomic_file(cache / "channel", lambda destination: destination.write((review.release.channel + "\n").encode()))
            atomic_file(cache / "recording-volume", lambda destination: destination.write((review.media_id + "\n").encode()))

            def prepare(root, release):
                require(capsule is not None and profile is not None, "Connect to Wi-Fi to finish preparing the release")
                stage = private_stage(root)
                sealed = stage / "pinned-release"
                if os.path.lexists(sealed):
                    existing = trusted_file(sealed, MAX_DESCRIPTOR + 64)
                    if existing != pinned.signature + pinned.descriptor:
                        require(not review.reformat and not review.resumed, "Userdata has a different pending release")
                        discard_uncommitted_stage(stage)
                pinned.save(sealed)
                atomic_file(stage / "channel", lambda destination: destination.write((release.channel + "\n").encode()))
                atomic_file(stage / RESUME_CAPSULE, lambda destination: destination.write(capsule))
                atomic_file(stage / "wifi.nmconnection", lambda destination: destination.write(profile))
                def download_progress(name, done, total):
                    cancellation.check()
                    progress(f"Downloading {name}", done, total)

                stage_release(stage, release, download_progress)
                cancellation.check()
                verify_trial_support(stage / "checkout", release)

            if review.reformat:
                cancellation.commit()
                progress("Checking userdata")
                consent = (review.release.descriptor_sha256, review.model, review.partition, "reformat-userdata")
                root = RecoveryPreparation(cache, storage, prepare).run(pinned, consent=consent)
            else:
                root = storage.mount_existing()

            mount_recordings(root, review.media_id, storage.preflight)
            mounts = userdata.mounts_at_userdata()
            require((userdata.MEDIA in mounts) == review.media, "Reviewed recording mount layout changed")
            stage = private_stage(root)
            marker = cache / "pending"
            with staging_lock(stage):
                files = InstallFiles(root, stage)
                worker = NativePlatform(files, marker, progress)
                transaction = Transaction(stage, review.release, worker)
                if files.completed_handoff():
                    files.cleanup_completed()
                if not os.path.lexists(transaction.path):
                    if not review.reformat:
                        progress("Preparing release")
                        prepare(root, review.release)
                    cancellation.commit()
                    wifi_cache.store(cache.parent, files.staged_checkout, pinned)
                    storage.retain_in_recovery()
                    consent = (review.release.descriptor_sha256, review.model, worker.filesystem_id())
                    return transaction.run(consent=consent)
                cancellation.commit()
                return transaction.run()
