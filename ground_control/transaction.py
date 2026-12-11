"""Journal the Ground Control install separately from its platform operations."""

import fcntl
import json
import os
from dataclasses import asdict, dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from .release import MODELS, digest, require, unique_object, atomic_file, Release, Image

JOURNAL_FILE = "transaction.json"


class Phase(str, Enum):
    WRITE = "writing"
    CLEAN = "cleaning"
    INSTALL = "installing"
    ACTIVATION_READY = "ready-to-activate"
    ACTIVATE = "activation-pending"
    TRIAL = "first-boot"
    CONFIRM = "confirming-boot"
    FINISH = "confirmed"
    DONE = "complete"


@dataclass(frozen=True)
class BootState:
    running: str
    selected: str
    # Stable for an entire boot. A subsequent boot of the original slot after
    # a verified activation means the target failed or the slot was changed.
    boot_id: str


@dataclass(frozen=True)
class Journal:
    transaction_id: str
    descriptor_sha256: str
    model: str
    filesystem_id: str
    original: str
    target: str
    boot_id: str
    phase: Phase
    trial_boot_id: str = ""
    attempts: int = 0
    retries: int = 0  # Times activation was started again after a reboot interrupted it.

    @classmethod
    def read(cls, path):
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
            data = source.read(8193)
        require(len(data) <= 8192, "Transaction journal exceeds size limit")
        value = json.loads(data, object_pairs_hook=unique_object)
        journal = cls(**{**value, "phase": Phase(value["phase"])})
        require(
            journal.model in MODELS and digest(journal.descriptor_sha256)
            and journal.original in ("a", "b") and journal.target in ("a", "b")
            and journal.original != journal.target and journal.transaction_id
            and journal.boot_id and journal.filesystem_id and type(journal.attempts) is int
            and 0 <= journal.attempts <= 3 and type(journal.retries) is int and 0 <= journal.retries <= 3,
            "Invalid transaction journal",
        )
        return journal


class Platform(Protocol):
    def model(self) -> str: ...
    def filesystem_id(self) -> str: ...
    def boot_state(self) -> BootState: ...
    def preflight(self, release: Release, journal: Journal) -> None:
        """Check power, offroad state, launcher, layout and pending artifacts."""

    def prepare_write(self, release: Release, journal: Journal) -> None: ...
    def make_unbootable(self, target: str) -> None: ...
    def verify_unbootable(self, target: str) -> None: ...
    def verify_activation_retry(self, target: str) -> None: ...
    def image_matches(self, slot: str, image: Image) -> bool: ...
    def write_image(self, slot: str, image: Image) -> None: ...
    def clean(self) -> None:
        """Remove old files, preserving the worker, launcher and staging."""

    def install_checkout(self, release: Release) -> None:
        """Promote the checkout and restore Wi-Fi. Repeat safely after interruption."""

    def select(self, target: str) -> None: ...
    def verify_selection(self, target: str) -> None: ...
    def launch_trial(self, release: Release, target: str) -> None:
        """Start StarPilot without its normal early slot success marking."""

    def healthy(self, release: Release) -> bool: ...
    def slot_successful(self, target: str) -> bool: ...
    def mark_successful(self, target: str) -> None: ...
    def finish(self) -> None:
        """Remove temporary data, leaving a restart path until the journal is complete."""


class Transaction:
    def __init__(self, directory: Path, release: Release, platform: Platform):
        self.directory = directory
        self.release = release
        self.platform = platform
        self.path = directory / JOURNAL_FILE

    def save(self, journal, **changes):
        journal = replace(journal, **changes)
        atomic_file(self.path, lambda target: target.write(json.dumps(asdict(journal)).encode() + b"\n"))
        return journal

    def load(self):
        return Journal.read(self.path)

    def run(self, *, consent=None):
        """Start with consent for the pinned release, or resume an existing journal."""
        fd = os.open(self.directory / "transaction.lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            model = self.platform.model()
            require(model == self.release.model, "Release is selected for a different comma model")
            if os.path.lexists(self.path):
                journal = self.load()
            else:
                require(consent is not None, "No pending transaction")
                boot = self.platform.boot_state()
                fs_id = self.platform.filesystem_id()
                require(consent == (self.release.descriptor_sha256, model, fs_id), "Consent differs from prepared install")
                require(model in MODELS and boot.running in ("a", "b") and boot.running == boot.selected
                        and boot.boot_id and fs_id, "Cannot start with unknown hardware, storage or slot selection")
                journal = Journal(uuid4().hex, self.release.descriptor_sha256, model, fs_id, boot.running,
                                  "b" if boot.running == "a" else "a", boot.boot_id, Phase.WRITE)
                self.platform.preflight(self.release, journal)
                self.save(journal)
            require(journal.descriptor_sha256 == self.release.descriptor_sha256, "Release differs from pending transaction")
            require(journal.model == model == self.platform.model()
                    and journal.filesystem_id == self.platform.filesystem_id(),
                    "Transaction storage or hardware changed")
            return self.resume(journal)

    def rearm(self, journal):
        """The original slot rebooted before the switch took effect. Disable the target and activate it again."""
        require(journal.retries < 3, "Activation was interrupted too many times. Recovery required")
        platform = self.platform
        platform.preflight(self.release, journal)
        platform.verify_activation_retry(journal.target)
        require(all(platform.image_matches(journal.target, image) for image in self.release.images),
                "Inactive slot changed before activation")
        platform.preflight(self.release, journal)
        platform.verify_activation_retry(journal.target)
        platform.make_unbootable(journal.target)
        return self.save(journal, phase=Phase.ACTIVATION_READY, retries=journal.retries + 1,
                         boot_id=platform.boot_state().boot_id)

    def resume(self, journal):
        platform = self.platform
        release = self.release
        boot = platform.boot_state()
        if journal.phase in (Phase.WRITE, Phase.CLEAN, Phase.INSTALL):
            require(boot.running == boot.selected == journal.original, "Boot slot changed during installation")
            platform.preflight(release, journal)

        if journal.phase == Phase.WRITE:
            platform.prepare_write(release, journal)
            platform.make_unbootable(journal.target)
            for image in release.images:
                if not platform.image_matches(journal.target, image):
                    platform.preflight(release, journal)
                    platform.write_image(journal.target, image)
                    require(platform.image_matches(journal.target, image), f"Read-back failed for {image.name}")
            journal = self.save(journal, phase=Phase.CLEAN)
        if journal.phase == Phase.CLEAN:
            platform.preflight(release, journal)
            require(all(platform.image_matches(journal.target, image) for image in release.images),
                    "Inactive slot changed before cleanup")
            platform.clean()
            journal = self.save(journal, phase=Phase.INSTALL)
        if journal.phase == Phase.INSTALL:
            platform.preflight(release, journal)
            platform.install_checkout(release)
            journal = self.save(journal, phase=Phase.ACTIVATION_READY, boot_id=platform.boot_state().boot_id)
        if journal.phase == Phase.ACTIVATE:
            boot = platform.boot_state()
            if boot.running == boot.selected == journal.original and boot.boot_id != journal.boot_id:
                journal = self.rearm(journal)
        if journal.phase == Phase.ACTIVATION_READY:
            boot = platform.boot_state()
            require(boot.running == boot.selected == journal.original, "Boot slot changed before activation")
            platform.preflight(release, journal)
            if boot.boot_id != journal.boot_id:
                require(all(platform.image_matches(journal.target, image) for image in release.images),
                        "Inactive slot changed before activation")
                platform.preflight(release, journal)
                require(platform.boot_state() == boot, "Boot slot changed before activation")
            platform.verify_unbootable(journal.target)
            journal = self.save(journal, phase=Phase.ACTIVATE, boot_id=boot.boot_id)
            platform.select(journal.target)
        if journal.phase == Phase.ACTIVATE:
            boot = platform.boot_state()
            if boot.running != journal.target:
                require(boot.running == journal.original and boot.selected in (journal.original, journal.target),
                        "Unknown slot state during activation")
                if boot.selected == journal.original:
                    platform.preflight(release, journal)
                    platform.select(journal.target)
                platform.verify_selection(journal.target)
                self.save(journal, phase=Phase.TRIAL)
                return "reboot"
            journal = self.save(journal, phase=Phase.TRIAL)
        if journal.phase == Phase.CONFIRM:
            require(boot.running == boot.selected == journal.target, "Trial slot changed before confirmation")
            if platform.slot_successful(journal.target):
                journal = self.save(journal, phase=Phase.FINISH)
            elif boot.boot_id != journal.trial_boot_id or not platform.healthy(release):
                journal = self.save(journal, phase=Phase.TRIAL)
        if journal.phase == Phase.TRIAL:
            require(boot.selected == journal.target, "Target trial failed. Recovery required")
            if boot.running == journal.original and boot.boot_id == journal.boot_id:
                return "reboot"
            require(boot.running == journal.target, "Target slot did not boot. Recovery required")
            if journal.trial_boot_id != boot.boot_id:
                require(journal.attempts < 3, "Target boot attempts exhausted. Recovery required")
                journal = self.save(journal, trial_boot_id=boot.boot_id, attempts=journal.attempts + 1)
            if not platform.healthy(release):
                platform.launch_trial(release, journal.target)
                return "waiting-for-health"
            journal = self.save(journal, phase=Phase.CONFIRM)
        if journal.phase == Phase.CONFIRM:
            require(boot.running == boot.selected == journal.target, "Trial slot changed before confirmation")
            platform.mark_successful(journal.target)
            journal = self.save(journal, phase=Phase.FINISH)
        if journal.phase == Phase.FINISH:
            require(boot.running == journal.target, "Confirmed slot no longer running. Recovery required")
            platform.finish()
            self.save(journal, phase=Phase.DONE)
        return "complete"
