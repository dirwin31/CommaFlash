"""Resume installation preparation when the original userdata cannot mount."""

import fcntl
import json
import os
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid4

from ground_control.release import (
    MAX_DESCRIPTOR, MODELS, Release, atomic_file, require, unique_object, verify_descriptor,
)


class Phase(StrEnum):
    FORMAT = "format-pending"
    PREPARE = "prepare-release"
    READY = "ready-to-install"


@dataclass(frozen=True)
class Plan:
    release: str
    channel: str
    model: str
    partition: str
    filesystem: str
    phase: Phase

    def encode(self):
        return json.dumps(self.__dict__, sort_keys=True).encode() + b"\n"


@dataclass(frozen=True)
class PinnedRelease:
    release: Release
    descriptor: bytes
    signature: bytes

    @classmethod
    def verify(cls, descriptor, signature, public_key, channel, model):
        release = verify_descriptor(descriptor, signature, public_key, channel, model)
        require(release.recovery, "This release does not contain a recovery boot image")
        return cls(release, descriptor, signature)

    @classmethod
    def read(cls, path, public_key, channel, model):
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
            data = source.read(MAX_DESCRIPTOR + 65)
        return cls.verify(data[64:], data[:64], public_key, channel, model)

    def save(self, path):
        atomic_file(path, lambda target: target.write(self.signature + self.descriptor))


class Storage(Protocol):
    def model(self) -> str: ...
    def partition_identity(self) -> str:
        """Return the verified userdata partition identity from immutable geometry."""

    def preflight(self) -> None:
        """Check offroad operation, external power and independent recovery boot."""

    def already_formatted(self, filesystem: str) -> bool:
        """Check exact UUID and filesystem integrity without altering storage."""

    def retain_in_recovery(self) -> None:
        """Keep recovery selected while preparation is incomplete."""

    def cannot_mount_userdata(self) -> bool: ...
    def format(self, filesystem: str) -> None: ...
    def mount(self, filesystem: str) -> Path:
        """Mount the specific formatted filesystem at the recovery userdata path."""


class RecoveryPreparation:
    """Keep format intent and release provenance on the separate cache volume."""

    def __init__(self, journal_directory: Path, storage: Storage, prepare):
        self.directory = journal_directory
        self.storage = storage
        self.prepare = prepare
        self.path = self.directory / "recovery.json"

    def save(self, plan):
        atomic_file(self.path, lambda file: file.write(plan.encode()))

    def load(self):
        with os.fdopen(os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
            data = source.read(4097)
        require(len(data) <= 4096, "Recovery journal exceeds its size limit")
        values = json.loads(data, object_pairs_hook=unique_object)
        plan = Plan(**{**values, "phase": Phase(values["phase"])})
        require(str(UUID(plan.filesystem)) == plan.filesystem, "Invalid recovery filesystem identity")
        return plan

    def run(self, pinned: PinnedRelease, *, consent=None):
        """Start with matching erase consent or resume the exact pinned release."""
        release = pinned.release
        descriptor, model = release.descriptor_sha256, self.storage.model()
        require(release.model == model, "Release is selected for a different comma model")
        partition = self.storage.partition_identity()
        require(model in MODELS and bool(partition), "Unknown recovery hardware or partition")
        fd = os.open(self.directory / "recovery.lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.path.lexists(self.path):
                plan = self.load()
                require((plan.release, plan.channel, plan.model, plan.partition)
                        == (descriptor, release.channel, model, partition), "Recovery release or partition changed")
            else:
                require(consent == (descriptor, model, partition, "reformat-userdata"),
                        "Missing consent for this release and userdata partition")
                self.storage.preflight()
                require(self.storage.cannot_mount_userdata(), "Userdata can mount. Use file-level installation.")
                plan = Plan(descriptor, release.channel, model, partition, str(uuid4()), Phase.FORMAT)
                pinned.save(self.directory / "pinned-release")
                self.save(plan)

            if plan.phase == Phase.FORMAT:
                self.storage.preflight()
                self.storage.retain_in_recovery()
                if not self.storage.already_formatted(plan.filesystem):
                    require(self.storage.cannot_mount_userdata(), "Userdata can now mount. Review file-level installation.")
                    self.storage.format(plan.filesystem)
                require(self.storage.already_formatted(plan.filesystem), "Could not verify newly formatted userdata")
                plan = replace(plan, phase=Phase.PREPARE)
                self.save(plan)

            mount = self.storage.mount(plan.filesystem)
            if plan.phase == Phase.PREPARE:
                self.prepare(mount, release)
                plan = replace(plan, phase=Phase.READY)
                self.save(plan)
            return mount
