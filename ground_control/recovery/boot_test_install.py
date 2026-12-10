"""Exercise the install worker on a disposable QEMU GPT disk."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from ground_control import install, partitions, slots, trial
from ground_control.install import InstallFiles, private_stage, trusted_file
from ground_control.recovery import install as recovery_install
from ground_control.recovery.install import Cancellation, RecoveryInstaller, profile_for
from ground_control.recovery.provision import PinnedRelease
from ground_control.recovery.storage import RUNTIME, recoverable_cache
from ground_control.release import MAX_DESCRIPTOR, PARTITIONS, atomic_file
from ground_control.transaction import Phase, Transaction
from ground_control.trial import verify_trial_support

from test_provision import serve_assets

MODEL = "comma mici"
ROOT = Path("/recovery")
DATA = Path("/data")
SLOT_LABELS = tuple(f"{image}_{slot}" for slot in ("a", "b") for image in PARTITIONS if image != "system")
LABELS = ("system_a", "system_b", "userdata", "cache", *SLOT_LABELS, "persist")
PROTECTED = tuple(f"{name}_a" for name in PARTITIONS) + ("persist",)


def fixture_slot():
    model = Path("/sys/firmware/devicetree/base/model").read_bytes().rstrip(b"\0")
    arguments = Path("/proc/cmdline").read_text().split()
    positions = [arg[-1] for arg in arguments if arg in ("androidboot.slot_suffix=_a", "androidboot.slot_suffix=_b")]
    if model != b"linux,dummy-virt" or "ground_control.test_install=1" not in arguments or len(positions) != 1:
        raise RuntimeError("Install fixture requires a tagged QEMU virt guest")
    return positions[0]


def fixture_interlock():
    fixture_slot()
    entries = {entry.label: entry.path for entry in partitions.partition_table()}
    expected = {label: Path(f"/dev/vda{number}") for number, label in enumerate(LABELS, 1)}
    if entries != expected:
        raise RuntimeError("Install fixture found an unexpected GPT layout")


class FixtureSlotController:
    """Persist virtual slot flags while the production slot checks run."""

    def __init__(self, cache):
        self.path = cache / "fixture-slots.json"

    def read(self):
        if self.path.is_file():
            return json.loads(self.path.read_text())
        return {"selected": "a", "flags": {"a": slots.ACTIVE | slots.SUCCESS, "b": 0}}

    def selected(self):
        return self.read()["selected"]

    def read_flags(self):
        flags = self.read()["flags"]
        return flags, flags.copy()

    def abctl(self, command, target=None):
        fixture_interlock()
        state = self.read()
        flags = state["flags"]
        running = fixture_slot()
        if command == "--set_unbootable" and running == state["selected"] == "a" and target == "b":
            flags[target] = slots.UNBOOTABLE
        elif command == "--set_active" and running == state["selected"] == "a" and target == "b":
            if flags[target] != slots.UNBOOTABLE:
                raise RuntimeError("The virtual target must be disabled before activation")
            flags[target] = slots.ACTIVE | slots.RETRIES
            state["selected"] = target
        elif command == "--set_success" and running == state["selected"] == "b":
            flags[running] = slots.ACTIVE | slots.SUCCESS
        else:
            raise RuntimeError("Unexpected virtual abctl operation")
        atomic_file(self.path, lambda destination: destination.write(json.dumps(state).encode()))


def configure_platform(cache):
    controller = FixtureSlotController(cache)
    partitions.running_slot = fixture_slot
    slots.running_slot = fixture_slot
    slots.selected_slot = controller.selected
    slots.read_flags = controller.read_flags
    slots.abctl = controller.abctl
    install.hardware_model = lambda: MODEL
    install.verify_admission = fixture_interlock
    recovery_install.verify_admission = fixture_interlock
    return controller


def protected_digests():
    digests = {}
    for label in PROTECTED:
        with partitions.partition_named(label).path.open("rb", buffering=0) as device:
            digests[label] = hashlib.file_digest(device, "sha256").hexdigest()
    return digests


def verify_written(release, *, system_mounted=False):
    for image in release.images:
        target = partitions.partition_named(f"{image.name}_b")
        if system_mounted and image.name == "system":
            if Path("/").stat().st_dev != target.device:
                raise RuntimeError("The trial switched to the wrong system filesystem")
            # Early boot can update ext4 metadata after the pre-reboot image read-back.
            continue
        with target.path.open("rb", buffering=0) as device:
            digest = hashlib.sha256()
            remaining = image.raw_size
            while remaining:
                block = device.read(min(remaining, 1024**2))
                if not block:
                    raise RuntimeError(f"Virtual target {image.name} ended early")
                digest.update(block)
                remaining -= len(block)
        if digest.hexdigest() != image.raw_sha256:
            raise RuntimeError(f"Virtual target {image.name} has the wrong contents")


def install_from_recovery():
    if fixture_slot() != "a":
        raise RuntimeError("The recovery install must start in slot A")
    cache_root = RUNTIME / "cache"
    controller = configure_platform(cache_root)
    pinned = PinnedRelease.verify((ROOT / "fixture-install-release.json").read_bytes(),
                                  (ROOT / "fixture-install-release.sig").read_bytes(), ROOT / "release.pub.pem",
                                  "stable", MODEL)
    before = protected_digests()
    worker = RecoveryInstaller(MODEL)
    review = worker.review(pinned)
    if not review.reformat or review.target != "b":
        raise RuntimeError("The virtual recovery install did not require reformat into slot B")
    profile = profile_for(b"Fixture Wi-Fi", None)
    with serve_assets(()) as requested:
        outcome = worker.run(pinned, review, profile, lambda *_: None, Cancellation())
    if not requested or outcome != "reboot" or protected_digests() != before:
        raise RuntimeError("Recovery did not reach its trial boundary with the active slot intact")
    verify_written(pinned.release)
    stage = private_stage(DATA)
    journal = Transaction(stage, pinned.release, None).load()
    if journal.phase != Phase.TRIAL or journal.target != "b":
        raise RuntimeError("Recovery did not save its trial boundary")
    connections = DATA / "etc/NetworkManager/system-connections"
    if ([path.name for path in connections.iterdir()] != ["ground-control.nmconnection"]
            or (connections / "ground-control.nmconnection").read_bytes() != profile):
        raise RuntimeError("Recovery did not restore exactly the fixture Wi-Fi profile")
    if (DATA / "media/old-recording").exists() or (DATA / ".ssh/authorized_keys").exists():
        raise RuntimeError("Seeded old userdata survived recovery")
    with recoverable_cache() as cache:
        if (cache / "pending").read_bytes() != b"trial-b\n" or controller.selected() != "b":
            raise RuntimeError("Recovery did not schedule the verified slot")
        atomic_file(cache / "fixture-protected", lambda destination: destination.write(json.dumps(before).encode()))
    print("GROUND-CONTROL-BOOT install ready-for-trial", flush=True)


def finish_trial():
    from ground_control import resume

    if fixture_slot() != "b":
        raise RuntimeError("The trial root must boot slot B")
    controller = configure_platform(Path("/cache"))
    cache = Path("/cache/ground-control")
    before = json.loads((cache / "fixture-protected").read_bytes())
    pinned = PinnedRelease.read(cache / "pinned-release", ROOT / "release.pub.pem", "stable", MODEL)
    stage = private_stage(DATA)
    if trusted_file(stage / "pinned-release", MAX_DESCRIPTOR + 64) != pinned.signature + pinned.descriptor:
        raise RuntimeError("The staged install and cache disagree")

    def fixture_launcher(command, **kwargs):
        if command != ["/usr/sbin/runuser", "-u", "comma", "--", "/data/openpilot/launch_openpilot.sh"]:
            raise RuntimeError("Unexpected trial launcher")
        return subprocess.Popen(command[-1:], user=1000, group=1000, **kwargs)

    trial.subprocess = SimpleNamespace(Popen=fixture_launcher)
    files = InstallFiles(DATA, stage)
    resume.resume_install(stage, pinned.release, files, None)
    if (cache / "pending").exists() or stage.exists() or files.launcher.read_bytes() != install.NORMAL_LAUNCHER:
        raise RuntimeError("The successful trial did not finalize its handoff")
    if not controller.read_flags()[0]["b"] & slots.SUCCESS or protected_digests() != before:
        raise RuntimeError("The trial did not confirm slot B with protected partitions intact")
    verify_trial_support(files.checkout, pinned.release)
    verify_written(pinned.release, system_mounted=True)
    print("GROUND-CONTROL-BOOT install trial-complete", flush=True)


if __name__ == "__main__":
    fixture_interlock()
    if sys.argv[1:] == ["userdata-unavailable"]:
        install_from_recovery()
    elif sys.argv[1:] == ["trial"]:
        finish_trial()
    else:
        raise RuntimeError(f"Unexpected install fixture entry {sys.argv[1:]}")
