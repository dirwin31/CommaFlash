"""Run the production formatter against the boot lab's disposable userdata."""

import hashlib
import json
import os
from pathlib import Path
import sys

from ground_control.partitions import partition_named
from ground_control.recovery.provision import Phase, PinnedRelease, RecoveryPreparation
from ground_control.recovery.storage import RecoveryStorage, recoverable_cache
from ground_control.release import atomic_file

ROOT = Path("/recovery")


def fixture_phase():
    arguments = Path("/proc/cmdline").read_text().split()
    model = Path("/sys/firmware/devicetree/base/model").read_bytes().rstrip(b"\0")
    phase = next((arg.split("=", 1)[1] for arg in arguments if arg.startswith("ground_control.test_provision=")), "")
    if phase not in ("cut", "resume") or model != b"linux,dummy-virt":
        raise RuntimeError("Filesystem provisioning test requires the QEMU boot lab")
    for label, device in (("system_a", "/dev/vda1"), ("userdata", "/dev/vda3"), ("cache", "/dev/vda4")):
        if partition_named(label).path != Path(device):
            raise RuntimeError("Filesystem provisioning test found an unexpected disk")
    return phase


def checksum(device):
    with Path(device).open("rb", buffering=0) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fixture_interlock():
    fixture_phase()


def prepare(mount, release):
    (mount / "fixture-release").write_text(release.revision)


class InterruptedStorage(RecoveryStorage):
    def format(self, filesystem):
        super().format(filesystem)
        os._exit(31)


class ResumeStorage(RecoveryStorage):
    def format(self, filesystem):
        raise RuntimeError("An already-formatted filesystem must survive the next boot")


def cut_after_format(cache, pinned, model):
    active_hash = checksum("/dev/vda1")
    atomic_file(cache / "fixture-system-checksum", lambda target: target.write(active_hash.encode()))
    process = os.fork()
    if process == 0:
        storage = InterruptedStorage(model, fixture_interlock, cache)
        transaction = RecoveryPreparation(cache, storage, prepare)
        consent = (pinned.release.descriptor_sha256, model, storage.partition_identity(), "reformat-userdata")
        transaction.run(pinned, consent=consent)
        os._exit(1)
    _, status = os.waitpid(process, 0)
    if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 31:
        raise RuntimeError("Fixture did not reach the requested post-format interruption")


def resume_after_format(cache, pinned, model):
    storage = ResumeStorage(model, fixture_interlock, cache)
    transaction = RecoveryPreparation(cache, storage, prepare)
    interrupted = transaction.load()
    if interrupted.phase != Phase.FORMAT or not storage.already_formatted(interrupted.filesystem):
        raise RuntimeError("Format intent or filesystem UUID did not survive the process cut")
    mount = transaction.run(pinned)
    complete = transaction.load()
    if (complete.phase != Phase.READY or complete.filesystem != interrupted.filesystem
            or (mount / "fixture-release").read_text() != pinned.release.revision):
        raise RuntimeError("Filesystem provisioning did not resume the pinned release")
    if checksum("/dev/vda1") != (cache / "fixture-system-checksum").read_text():
        raise RuntimeError("The fixture's active system partition changed")


def main():
    phase = fixture_phase()
    expected = {"cut": "userdata-unavailable", "resume": "interrupted-install"}[phase]
    if sys.argv[1:] != [expected]:
        raise RuntimeError(f"Expected early recovery reason {expected}, received {sys.argv[1:]}")
    model = "comma mici"
    metadata = (ROOT / "fixture-release.json").read_bytes()
    pinned = PinnedRelease.verify(metadata, (ROOT / "fixture-release.sig").read_bytes(), ROOT / "release.pub.pem",
                                  json.loads(metadata)["channel"], model)
    with recoverable_cache() as cache:
        if phase == "cut":
            cut_after_format(cache, pinned, model)
        else:
            resume_after_format(cache, pinned, model)
    outcome = "provision-cut" if phase == "cut" else "provision-resumed"
    print(f"GROUND-CONTROL-BOOT recovery {outcome}", flush=True)


if __name__ == "__main__":
    main()
