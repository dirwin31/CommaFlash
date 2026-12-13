"""Exercise the install worker on a disposable QEMU GPT disk."""

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

from ground_control import install, partitions, slots, trial, userdata, wifi
from ground_control.bench_readback import capture_preservation, capture_readback
from ground_control.install import InstallFiles, private_stage, trusted_file
from ground_control.recovery import install as recovery_install
from ground_control.recovery import service as recovery_service
from ground_control.recovery.assets import FONTS, LIBRARIES
from ground_control.recovery.install import Cancellation, RecoveryInstaller, profile_for
from ground_control.recovery.provision import Phase as PreparationPhase, PinnedRelease, RecoveryPreparation
from ground_control.recovery.storage import RUNTIME, recoverable_cache
from ground_control.release import CHUNK, MAX_DESCRIPTOR, PARTITIONS, atomic_file, git
from ground_control.transaction import Phase, Transaction
from ground_control.trial import verify_trial_support

from test_provision import serve_assets

FIXTURE_FAMILIES = {"comma tici": "c3", "comma tizi": "main", "comma mici": "main"}
ROOT = Path("/recovery")
DATA = Path("/data")
SLOT_LABELS = tuple(f"{image}_{slot}" for slot in ("a", "b") for image in PARTITIONS if image != "system")
LABELS = ("system_a", "system_b", "userdata", "cache", *SLOT_LABELS, "persist")
PROMOTION_SENTINEL = DATA / "fixture-resume-sentinel"
UPDATE_RECEIPT = Path("/run/ground-control-fixture/normal-updates")
FIXTURE_INSTALLER_SHA256 = hashlib.sha256(b"fixture installer").hexdigest()
ACTIVATED_FLAGS = slots.PRIORITY | slots.ACTIVE | slots.RETRIES
SPENT_FLAGS = ACTIVATED_FLAGS & ~(1 << 51)
SLOT_WRITE_CUTS = ("marker", "gpt", "lun", "spent")


def fixture_cut():
    prefix = "ground_control.test_install_cut="
    arguments = Path("/proc/cmdline").read_text().split()
    return next((arg.removeprefix(prefix) for arg in arguments if arg.startswith(prefix)), "")


def fixture_slots():
    model = Path("/sys/firmware/devicetree/base/model").read_bytes().rstrip(b"\0")
    arguments = Path("/proc/cmdline").read_text().split()
    positions = [arg[-1] for arg in arguments if arg in ("androidboot.slot_suffix=_a", "androidboot.slot_suffix=_b")]
    prefix = "ground_control.test_original_slot="
    original_slots = [arg.removeprefix(prefix) for arg in arguments if arg.startswith(prefix)]
    if (model != b"linux,dummy-virt" or "ground_control.test_install=1" not in arguments or len(positions) != 1
            or original_slots not in (["a"], ["b"])):
        raise RuntimeError("Install fixture requires a tagged QEMU virt guest")
    original, = original_slots
    return positions[0], original, "b" if original == "a" else "a"


def fixture_slot():
    return fixture_slots()[0]


def fixture_option(name, choices):
    fixture_slots()
    prefix = f"ground_control.test_{name}="
    args = [arg.removeprefix(prefix) for arg in Path("/proc/cmdline").read_text().split() if arg.startswith(prefix)]
    if len(args) != 1 or args[0] not in choices:
        raise RuntimeError(f"Invalid {name} for the QEMU install fixture")
    return args[0]


def fixture_channel():
    return fixture_option("channel", ("stable", "testing"))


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
        _, original, inactive = fixture_slots()
        return {"selected": original, "flags": {original: slots.ACTIVE | slots.SUCCESS, inactive: 0}}

    def selected(self):
        return self.read()["selected"]

    def read_flags(self):
        flags = self.read()["flags"]
        return flags, flags.copy()

    def abctl(self, command, target=None):
        fixture_interlock()
        state = self.read()
        flags = state["flags"]
        running, original, inactive = fixture_slots()
        if command == "--set_unbootable" and running == state["selected"] == original and target == inactive:
            flags[target] = slots.UNBOOTABLE
        elif command == "--set_active" and running == state["selected"] == original and target == inactive:
            if flags[target] != slots.UNBOOTABLE:
                raise RuntimeError("The virtual target must be disabled before activation")
            flags[target] = ACTIVATED_FLAGS
            state["selected"] = target
        elif command == "--set_success" and running == state["selected"] == inactive:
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
    return controller


def protected_digests():
    _, original, _ = fixture_slots()
    digests = {}
    for label in (*(f"{name}_{original}" for name in PARTITIONS), "persist"):
        with partitions.partition_named(label).path.open("rb", buffering=0) as device:
            digests[label] = hashlib.file_digest(device, "sha256").hexdigest()
    return digests


def verify_written(images, *, system_mounted=False):
    _, _, inactive = fixture_slots()
    for image in images:
        target = partitions.partition_named(f"{image.name}_{inactive}")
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


def fixture_release():
    channel = fixture_channel()
    model = partitions.hardware_model()
    pinned = PinnedRelease.verify((ROOT / f"fixture-install-{channel}.json").read_bytes(),
                                  (ROOT / f"fixture-install-{channel}.sig").read_bytes(), ROOT / "release.pub.pem",
                                  channel, model)
    chosen_abl = next(image for image in pinned.release.images if image.name == "abl")
    expected = hashlib.sha256(f"{channel}/{FIXTURE_FAMILIES[model]}/abl".encode()).hexdigest()
    if pinned.release.model != model or chosen_abl.raw_sha256 != expected:
        raise RuntimeError("Recovery selected firmware for the wrong fixture channel or model")
    return pinned


def reviewed_install(pinned, *, reformat=True, media_id=""):
    _, original, inactive = fixture_slots()
    worker = RecoveryInstaller(partitions.hardware_model())
    review = worker.review(pinned)
    if (review.reformat, review.original, review.target, review.media_id) != (reformat, original, inactive, media_id):
        raise RuntimeError("The review did not match the fixture's userdata, target slot and recording volume")
    return worker, review


def verify_ready_for_trial(controller, pinned, before, profile, outcome, *, preservation=None, mounted=False):
    _, original, inactive = fixture_slots()
    if outcome != "reboot" or protected_digests() != before:
        raise RuntimeError("Recovery did not reach its trial boundary with the active slot intact")
    verify_written(pinned.release.images)
    stage = private_stage(DATA)
    if not mounted:
        with zipfile.ZipFile(stage / install.RESUME_CAPSULE) as capsule:
            for name in (*FONTS, "screen.so"):
                if capsule.read(f"ground_control/assets/{name}") != (ROOT / name).read_bytes():
                    raise RuntimeError(f"The staged resume worker lost recovery screen asset {name}")
            for name in LIBRARIES:
                if capsule.read(f"ground_control/assets/{name}") != (ROOT / "resume-libraries" / name).read_bytes():
                    raise RuntimeError(f"The staged resume worker lost recovery screen library {name}")
    transaction = Transaction(stage, pinned.release, None)
    journal = transaction.load()
    if (journal.phase, journal.original, journal.target, journal.model) != (
        Phase.TRIAL, original, inactive, pinned.release.model,
    ):
        raise RuntimeError("Recovery did not save its trial boundary and model")
    channel = f"{pinned.release.channel}\n".encode()
    if trusted_file(stage / "channel", 16) != channel:
        raise RuntimeError("Recovery did not preserve the selected channel for the trial")
    connections = DATA / "etc/NetworkManager/system-connections"
    if ([path.name for path in connections.iterdir()] != ["ground-control.nmconnection"]
            or (connections / "ground-control.nmconnection").read_bytes() != profile):
        raise RuntimeError("Recovery did not restore exactly the fixture Wi-Fi profile")
    if (DATA / "media/old-recording").exists() or (DATA / ".ssh/authorized_keys").exists():
        raise RuntimeError("Seeded old userdata survived recovery")
    with recoverable_cache() as cache:
        readback = capture_readback(pinned.release, FIXTURE_INSTALLER_SHA256, transaction.path)
        expected = {image.name: {"bytes": image.raw_size, "sha256": image.raw_sha256}
                    for image in pinned.release.images}
        if readback["images"] != expected or readback["transaction_id"] != journal.transaction_id:
            raise RuntimeError("Bench read-back did not capture all signed extents from the pending transaction")
        if preservation is not None:
            trial = capture_preservation(pinned.release, FIXTURE_INSTALLER_SHA256, transaction.path)
            if (trial["partitions"] != preservation["partitions"] or trial["boot_id"] != preservation["boot_id"]
                    or trial["transaction_id"] != journal.transaction_id or trial["selected_slot"] != inactive):
                raise RuntimeError("Bench preservation did not capture the original slot and persist on the same boot")
        if controller.selected() != inactive:
            raise RuntimeError("The installer did not select its verified slot")
        if mounted:
            if (cache / "pending").exists():
                raise RuntimeError("The mounted installer left an independent recovery marker")
        elif ((cache / "pending").read_bytes() != f"trial-{inactive}\n".encode()
              or trusted_file(cache / "channel", 16) != channel):
            raise RuntimeError("Recovery did not preserve the selected channel and verified slot")
        atomic_file(cache / "fixture-protected", lambda destination: destination.write(json.dumps(before).encode()))
    # Simulate the next boot. Recovery mounts cache read-only after AGNOS has released it.
    if mounted:
        subprocess.run(["/bin/busybox", "umount", "/cache"], check=True, timeout=15)
    if not recovery_service.Recovery(pinned.release.model).cached_stack():
        raise RuntimeError("Could not restore signed Wi-Fi stack independently of system slots")
    if (recovery_service.modem.STACK / "usr/comma/wifi.sh").read_bytes() != b"fixture":
        raise RuntimeError("Wrong cached Wi-Fi stack")
    print("GROUND-CONTROL-BOOT install ready-for-trial", flush=True)


def install_from_mounted_agnos():
    from ground_control import mounted

    umount = Path("/usr/bin/umount")
    if not umount.exists():
        umount.symlink_to("/bin/busybox")

    userdata_device = partitions.partition_named("userdata").path
    filesystem = install.blkid(userdata_device, "UUID")
    DATA.mkdir(exist_ok=True)
    subprocess.run(["/bin/busybox", "mount", "-t", "ext4", userdata_device, DATA], check=True, timeout=15)
    overlay = userdata.UPDATE_OVERLAY
    overlay.mkdir(parents=True)
    lower, upper, work = (overlay.parent / name for name in ("lower", "upper", "work"))
    for directory in (lower, upper, work):
        directory.mkdir()
    (lower / "update").write_text("fixture update")
    subprocess.run(["/bin/busybox", "mount", "-t", "overlay", "-o",
                    f"lowerdir={lower},upperdir={upper},workdir={work}", "overlay", overlay],
                   check=True, timeout=15)
    Path("/AGNOS").touch()
    Path("/etc/passwd").write_text("root:x:0:0:root:/root:/bin/sh\ncomma:x:1000:1000:comma:/data:/bin/sh\n")
    cache = Path("/cache")
    cache.mkdir()
    subprocess.run(["/bin/busybox", "mount", "-t", "ext4", partitions.partition_named("cache").path, cache],
                   check=True, timeout=15)
    controller = configure_platform(cache)
    pinned = fixture_release()
    before = protected_digests()
    profile = profile_for(b"Fixture Wi-Fi", None)
    wifi.active_profile = lambda: profile
    assets = Path("/run/mounted-assets")
    assets.mkdir()
    for name in ("resume.pyz", "release.pub.pem"):
        (assets / name).write_bytes((ROOT / name).read_bytes())
    (assets / "release-url").write_text("https://127.0.0.1:18443/ground-control\n")
    release = pinned.release
    immutable = f"/ground-control/{release.revision}/{release.descriptor_sha256}"
    channel_pointer = f"/ground-control/channels/{release.channel}.json"
    routes = {channel_pointer: json.dumps({"revision": release.revision,
                                          "descriptor_sha256": release.descriptor_sha256}).encode(),
              f"{immutable}/release.json": pinned.descriptor, f"{immutable}/release.sig": pinned.signature}
    worker = mounted.MountedInstaller(assets)
    try:
        worker.start()
        worker.connect(worker.wifi.scan()[0], "")
        with serve_assets((), routes) as requested:
            deadline = time.monotonic() + 10
            while not userdata.RECORDINGS.exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            if not userdata.RECORDINGS.exists():
                raise RuntimeError("The test recording volume did not appear")
            selected, review, blocked = worker.select(release.channel)
            if review is not None or "present but not mounted" not in blocked or not overlay.is_mount():
                raise RuntimeError("The installer did not hold the unmounted recording drive for review")
            subprocess.run(["/bin/busybox", "mount", "-t", "ext4", userdata.RECORDINGS, userdata.MEDIA],
                           check=True, timeout=15)
            subprocess.run(["/bin/busybox", "umount", cache], check=True, timeout=15)
            selected, review, blocked = worker.select(release.channel)
            if review is not None or "Recovery cache is unavailable" not in blocked or not overlay.is_mount():
                raise RuntimeError("The installer did not detect the unavailable recovery cache")
            subprocess.run(["/bin/busybox", "mount", "-t", "ext4", partitions.partition_named("cache").path, cache],
                           check=True, timeout=15)
            selected, review, blocked = worker.select(release.channel)
            if selected != release or blocked or review is None or not review.media or not overlay.is_mount():
                raise RuntimeError(f"Mounted install could not review the signed channel ({blocked})")

            def check_download(message, *_):
                if message.startswith("Downloading") and not overlay.is_mount():
                    raise RuntimeError("The installer detached the update overlay before installation was committed")

            outcome = worker.install(review, check_download, Cancellation())
        if overlay.is_mount() or (userdata.MEDIA / "nvme-recording").exists():
            raise RuntimeError("The mounted install left the update overlay or old recording behind")
        if requested[:3] != list(routes) or len(requested) <= len(routes):
            raise RuntimeError("Mounted installation did not fetch signed metadata and images")
    finally:
        worker.close()
    if not filesystem or install.blkid(userdata_device, "UUID") != filesystem:
        raise RuntimeError("Mounted install changed the userdata filesystem identity")
    verify_ready_for_trial(controller, pinned, before, profile, outcome, mounted=True)


def install_from_recovery(cut="", *, recordings=False):
    running, original, _ = fixture_slots()
    if running != original:
        raise RuntimeError("The recovery install must start in the original slot")
    controller = configure_platform(RUNTIME / "cache")
    pinned = fixture_release()
    before = protected_digests()
    media_id = ""
    if recordings:
        deadline = time.monotonic() + 10
        device = Path("/dev/nvme0n1")
        while not device.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        media_id = install.blkid(device, "UUID")
        if not media_id:
            raise RuntimeError("The test recording volume did not appear")
        userdata_device = partitions.partition_named("userdata").path
        filesystem = install.blkid(userdata_device, "UUID")
    worker, review = reviewed_install(pinned, reformat=not recordings and cut != "cleanup", media_id=media_id)
    profile = profile_for(b"Fixture Wi-Fi", None)
    if cut:
        if cut in SLOT_WRITE_CUTS:
            install_slot_write_cut(cut, controller)
        else:
            {"write": install_write_cut, "cleanup": install_cleanup_cut,
             "promotion": install_promotion_cut, "activation": install_activation_cut,
             "select": install_select_cut, "staging": install_staging_cut}[cut]()
        worker.run(pinned, review, profile, lambda *_: None, Cancellation())
        raise RuntimeError(f"The fixture did not reach the {cut} interruption")
    preservation = capture_preservation(pinned.release, FIXTURE_INSTALLER_SHA256)
    if {label: entry["sha256"] for label, entry in preservation["partitions"].items()} != before:
        raise RuntimeError("Bench preservation did not read the complete protected partitions")
    with serve_assets(()) as requested:
        outcome = worker.run(pinned, review, profile, lambda *_: None, Cancellation())
    if not requested:
        raise RuntimeError("The first boot did not download its signed release")
    if recordings:
        with recoverable_cache(readonly=True) as cache:
            if (cache / "recovery.json").exists() or (cache / "recording-volume").read_text().strip() != media_id:
                raise RuntimeError("File-level recovery did not retain the reviewed recording scope")
        media = DATA / "media"
        if (not media.is_mount() or media.stat().st_dev != device.stat().st_rdev
                or list(media.iterdir()) or install.blkid(device, "UUID") != media_id):
            raise RuntimeError("Recovery did not erase the separate recording volume in place")
        subprocess.run(["/bin/busybox", "umount", media], check=True, timeout=15)
        if not filesystem or install.blkid(userdata_device, "UUID") != filesystem:
            raise RuntimeError("Recovery replaced the userdata filesystem")
        if list(media.iterdir()):
            raise RuntimeError("Recovery left old userdata files beneath the recording mount")
        if any(Path("/run").glob("ground-control-userdata-*")):
            raise RuntimeError("Recovery left its temporary userdata bind mount")
    verify_ready_for_trial(controller, pinned, before, profile, outcome, preservation=preservation)


def install_cleanup_cut():
    fixture_interlock()

    class CutAfterRemovingRecording:
        def __getattr__(self, name):
            return getattr(os, name)

        def unlink(self, name, *, dir_fd=None):
            os.unlink(name, dir_fd=dir_fd)
            if name == "old-recording" and dir_fd is not None:
                os.fsync(dir_fd)
                os.kill(os.getpid(), signal.SIGKILL)

    userdata.os = CutAfterRemovingRecording()


def install_write_cut():
    fixture_interlock()
    _, _, inactive = fixture_slots()
    target = partitions.partition_named(f"xbl_config_{inactive}")

    class InterruptedBlockWriter:
        def __getattr__(self, name):
            return getattr(os, name)

        def fdopen(self, descriptor, mode, *args, **kwargs):
            stream = os.fdopen(descriptor, mode, *args, **kwargs)
            if mode != "wb" or os.fstat(descriptor).st_rdev != target.device:
                return stream
            write = stream.write

            def interrupt(block):
                if len(block) != CHUNK or write(block) != CHUNK:
                    raise RuntimeError("The virtual interrupted write did not transfer its first chunk")
                stream.flush()
                os.fsync(stream.fileno())
                os.kill(os.getpid(), signal.SIGKILL)

            stream.write = interrupt
            return stream

    partitions.os = InterruptedBlockWriter()


def install_promotion_cut():
    fixture_interlock()
    sync = install.sync_directory

    def sync_after_rename(path):
        sync(path)
        if path == DATA and (DATA / "openpilot").is_dir():
            os.kill(os.getpid(), signal.SIGKILL)

    install.sync_directory = sync_after_rename


def install_activation_cut():
    fixture_interlock()
    save = Transaction.save

    def interrupt_after_preparation(transaction, journal, **changes):
        saved = save(transaction, journal, **changes)
        if saved.phase == Phase.ACTIVATION_READY:
            os.kill(os.getpid(), signal.SIGKILL)
        return saved

    Transaction.save = interrupt_after_preparation


def install_select_cut():
    """Cut power after the journal says activating, before the slot has been selected."""
    fixture_interlock()
    save = Transaction.save

    def interrupt_before_selection(transaction, journal, **changes):
        saved = save(transaction, journal, **changes)
        if saved.phase == Phase.ACTIVATE:
            os.kill(os.getpid(), signal.SIGKILL)
        return saved

    Transaction.save = interrupt_before_selection


def install_slot_write_cut(cut, controller):
    """Stop before slot writes, between GPT and UFS, or before recording verified activation."""
    fixture_interlock()
    select = slots.select

    def interrupt_slot_write(target, guard):
        marker = RUNTIME / "cache/ground-control/pending"
        if marker.read_bytes() != f"trial-{target}\nintent\n".encode():
            raise RuntimeError("The cache marker must be durable before the slot request")
        if cut == "lun":
            select(target, guard)
        elif cut in ("gpt", "spent"):
            guard()
            state = controller.read()
            # The LUN remains on the original slot. Model complete GPT writes and a prior boot attempt separately.
            state["flags"][target] = SPENT_FLAGS if cut == "spent" else ACTIVATED_FLAGS
            atomic_file(controller.path, lambda destination: destination.write(json.dumps(state).encode()))
        os.kill(os.getpid(), signal.SIGKILL)

    slots.select = interrupt_slot_write


def install_staging_cut():
    fixture_interlock()
    save = RecoveryPreparation.save

    def interrupt_after_staging(transaction, plan):
        save(transaction, plan)
        if plan.phase == PreparationPhase.READY:
            os.kill(os.getpid(), signal.SIGKILL)

    RecoveryPreparation.save = interrupt_after_staging


def verify_partial_write(stage, pinned):
    _, _, inactive = fixture_slots()
    first, partial = pinned.release.images[:2]
    verify_written((first,))
    partial_device = partitions.partition_named(f"{partial.name}_{inactive}").path
    with (stage / partial.name).open("rb") as verified, partial_device.open("rb") as actual:
        prefix = verified.read(CHUNK)
        if (len(prefix) != CHUNK or actual.read(CHUNK) != prefix
                or actual.read(partial.raw_size - CHUNK) != bytes(partial.raw_size - CHUNK)):
            raise RuntimeError("The virtual target did not retain exactly one written chunk")


def verify_promoted_checkout(stage, pinned, *, profile_restored):
    verify_written(pinned.release.images)
    files = InstallFiles(DATA, stage)
    profile = DATA / "etc/NetworkManager/system-connections/ground-control.nmconnection"
    if files.staged_checkout.exists() or profile.exists() != profile_restored:
        raise RuntimeError("The fixture did not stop at the expected checkout and Wi-Fi boundary")
    if profile_restored and profile.read_bytes() != trusted_file(files.profile, wifi.MAX_KEYFILE):
        raise RuntimeError("Recovery did not restore the saved Wi-Fi profile before activation")
    verify_trial_support(files.checkout, pinned.release)
    atomic_file(PROMOTION_SENTINEL, lambda destination: destination.write(b"keep after restart\n"))


def interrupt_and_check_install(cut):
    _, original, inactive = fixture_slots()
    pinned = fixture_release()
    before = protected_digests()
    with serve_assets(()) as requested:
        worker = subprocess.run([sys.executable, __file__, "requested", "--cut-worker"], timeout=80)
    if not requested or worker.returncode != -signal.SIGKILL or protected_digests() != before:
        raise RuntimeError("The worker did not stop with the original partitions intact")
    stage = private_stage(DATA)
    transaction = Transaction(stage, pinned.release, None)
    if cut == "staging":
        if transaction.path.exists():
            raise RuntimeError("The staged release started a transaction before the interruption")
        InstallFiles(DATA, stage).verify_staged(pinned.release)
    else:
        journal = transaction.load()
        expected_phase = {"write": Phase.WRITE, "cleanup": Phase.CLEAN, "promotion": Phase.INSTALL,
                          "activation": Phase.ACTIVATION_READY}.get(cut, Phase.ACTIVATE)
        if (journal.phase, journal.original, journal.target) != (expected_phase, original, inactive):
            raise RuntimeError("The interrupted install did not retain its original journal phase")
        if cut == "write":
            verify_partial_write(stage, pinned)
        elif cut == "cleanup":
            verify_written(pinned.release.images)
            if (DATA / "media/old-recording").exists() or (DATA / "openpilot").exists():
                raise RuntimeError("The worker did not stop in the middle of userdata cleanup")
        else:
            verify_promoted_checkout(stage, pinned, profile_restored=cut != "promotion")
    cache_root = RUNTIME / "cache"
    if not cache_root.is_mount() or cache_root.stat().st_dev != partitions.partition_named("cache").device:
        raise RuntimeError("The interrupted worker left an unexpected cache mount")
    cache = cache_root / "ground-control"
    controller = FixtureSlotController(cache_root)
    expected_target_flags = {"staging": 0, "gpt": ACTIVATED_FLAGS, "lun": ACTIVATED_FLAGS,
                             "spent": SPENT_FLAGS}.get(cut, slots.UNBOOTABLE)
    expected_marker = f"trial-{inactive}\nintent\n".encode() if cut in SLOT_WRITE_CUTS else b"prepare\n"
    selected = inactive if cut == "lun" else original
    if ((cache / "pending").read_bytes() != expected_marker or controller.selected() != selected
            or controller.read_flags()[0][inactive] != expected_target_flags):
        raise RuntimeError("The interrupted install did not retain the expected slot state")
    atomic_file(cache / "fixture-protected", lambda destination: destination.write(json.dumps(before).encode()))
    print(f"GROUND-CONTROL-BOOT install {cut}-interrupted", flush=True)


def resume_interrupted_install():
    running, original, _ = fixture_slots()
    if running != original:
        raise RuntimeError("The original slot must resume an interrupted write")
    controller = configure_platform(RUNTIME / "cache")
    with recoverable_cache(readonly=True) as cache:
        pinned = PinnedRelease.read(cache / "pinned-release", ROOT / "release.pub.pem", fixture_channel(), partitions.hardware_model())
        before = json.loads((cache / "fixture-protected").read_bytes())
    if pinned != fixture_release() or protected_digests() != before:
        raise RuntimeError("The original partitions or signed release changed before recovery")

    def unexpected_network(*_):
        raise RuntimeError("The staged install attempted network access")

    recovery = recovery_service.Recovery(partitions.hardware_model())
    recovery_service.fetch_release = unexpected_network
    recovery_service.set_clock = unexpected_network
    recovery.wifi.start = unexpected_network
    selected, review, error = recovery.saved_install()
    if (selected != pinned.release or review is None or not review.resumed or error
            or recovery.release != pinned or recovery.profile is not None):
        raise RuntimeError(f"Offline recovery did not recognize the interrupted install ({error})")
    progress = []

    # Read the saved profile after mounting the userdata for this transaction.
    with recoverable_cache(readonly=True) as cache:
        storage = recovery_install.RecoveryStorage(partitions.hardware_model(), fixture_interlock, cache)
        preparation = recovery_install.RecoveryPreparation(cache, storage, None)
        plan = preparation.load() if preparation.path.exists() else None
    root = storage.mount(plan.filesystem) if plan else storage.mount_existing()
    stage = private_stage(root)
    transaction = Transaction(stage, pinned.release, None)
    journal = transaction.load() if transaction.path.exists() else None
    profile = trusted_file(stage / "wifi.nmconnection", wifi.MAX_KEYFILE)
    checkout = DATA / "openpilot"
    promoted = journal is not None and journal.phase in (Phase.INSTALL, Phase.ACTIVATION_READY, Phase.ACTIVATE)
    promoted_inode = checkout.stat().st_ino if promoted else None
    outcome = recovery.install(review, lambda message, *_: progress.append(message), Cancellation())
    writes = [message.removeprefix("Writing ") for message in progress if message.startswith("Writing ")]
    if journal is None:
        if plan.phase != PreparationPhase.READY or writes != [image.name for image in pinned.release.images]:
            raise RuntimeError("Recovery did not begin an install from the completed staging record")
        if install.blkid(storage.partition.path, "UUID") != plan.filesystem:
            raise RuntimeError("Recovery reformatted the fully staged userdata")
    elif journal.phase == Phase.WRITE:
        if writes != [image.name for image in pinned.release.images[1:]]:
            raise RuntimeError(f"Recovery did not preserve the verified first partition ({writes})")
    elif journal.phase == Phase.CLEAN:
        if writes or "Removing old userdata" not in progress:
            raise RuntimeError("Recovery did not repeat only the unfinished userdata cleanup")
    else:
        if writes or "Removing old userdata" in progress or checkout.stat().st_ino != promoted_inode:
            raise RuntimeError("Recovery repeated a write, erase, or checkout promotion")
        if PROMOTION_SENTINEL.read_bytes() != b"keep after restart\n":
            raise RuntimeError("Recovery removed data created after promotion")
        if journal.phase in (Phase.ACTIVATION_READY, Phase.ACTIVATE):
            verified = [message.removeprefix("Verifying ") for message in progress if message.startswith("Verifying ")]
            if verified != [image.name for image in pinned.release.images] or "Installing StarPilot" in progress:
                raise RuntimeError("Recovery did not reverify the inactive slot before activating it")
            if transaction.load().retries != (journal.phase == Phase.ACTIVATE):
                raise RuntimeError("Recovery miscounted its activation retries")
    if journal is not None and transaction.load().transaction_id != journal.transaction_id:
        raise RuntimeError("Recovery replaced the interrupted install")
    verify_ready_for_trial(controller, pinned, before, profile, outcome)


def verify_failed_trial(spent=False):
    running, original, inactive = fixture_slots()
    if running != original:
        raise RuntimeError("Failed-trial recovery must boot the original slot")
    controller = configure_platform(RUNTIME / "cache")
    with recoverable_cache() as cache:
        marker = cache / "pending"
        expected_marker = f"trial-{inactive}\n".encode()
        if spent:
            expected_marker += b"intent\n"
        state = controller.read()
        expected_selection = original if spent else inactive
        if marker.read_bytes() != expected_marker or state["selected"] != expected_selection:
            raise RuntimeError("The fixture did not retain the expected slot selection and trial marker")
        before = json.loads((cache / "fixture-protected").read_bytes())
        if not spent:
            # Model the bootloader exhausting the target's retries and selecting the old slot.
            state["selected"] = original
            state["flags"][inactive] = slots.UNBOOTABLE
            atomic_file(controller.path, lambda destination: destination.write(json.dumps(state).encode()))

    pinned = fixture_release()
    storage = recovery_install.RecoveryStorage(partitions.hardware_model(), fixture_interlock, None)
    with storage.probe_userdata() as root:
        journal_path = Transaction(private_stage(root, create=False), pinned.release, None).path
        journal = journal_path.read_bytes()
    saved = recovery_service.Recovery(partitions.hardware_model()).saved_install()
    message = ("Inactive slot flags differ from the activation request. Use USB recovery." if spent
               else "The trial slot is no longer selected. Use USB recovery.")
    if saved != (pinned.release, None, message):
        raise RuntimeError("The recovery review did not report the failed trial")
    with storage.probe_userdata() as root:
        if (root / ".ground-control" / journal_path.name).read_bytes() != journal:
            raise RuntimeError("Checking the failed trial changed its install journal")
    with recoverable_cache(readonly=True):
        if controller.read() != state or marker.read_bytes() != expected_marker:
            raise RuntimeError("Checking the failed trial changed the selected slot or recovery marker")
    if protected_digests() != before:
        raise RuntimeError("Checking the failed trial changed a protected partition")
    verify_written(pinned.release.images)
    result = "trial-spent-held" if spent else "trial-fallback-held"
    print(f"GROUND-CONTROL-BOOT install {result}", flush=True)


def finish_trial(*, cut="", restarted=False):
    from ground_control import resume

    running, _, inactive = fixture_slots()
    if running != inactive:
        raise RuntimeError("The trial must boot the target slot")
    controller = configure_platform(Path("/cache"))
    cache = Path("/cache/ground-control")
    before = json.loads((cache / "fixture-protected").read_bytes())
    stage = private_stage(DATA)
    mounted = "ground_control.test_mounted=1" in Path("/proc/cmdline").read_text().split()
    pinned = PinnedRelease.read((stage if mounted else cache) / "pinned-release", ROOT / "release.pub.pem",
                                fixture_channel(), partitions.hardware_model())
    if trusted_file(stage / "pinned-release", MAX_DESCRIPTOR + 64) != pinned.signature + pinned.descriptor:
        raise RuntimeError("The staged install and cache disagree")
    fault = fixture_cut()
    marker = cache / "pending"
    trial_marker = f"trial-{inactive}\n".encode()
    if fault == "lun" and marker.read_bytes() != trial_marker + b"intent\n":
        raise RuntimeError("The selected target lost the durable activation intent")

    def fixture_launcher(command, **kwargs):
        if command != ["/usr/sbin/runuser", "-u", "comma", "--", "/data/openpilot/launch_openpilot.sh"]:
            raise RuntimeError("Unexpected trial launcher")
        if fault == "lun" and marker.read_bytes() != trial_marker:
            raise RuntimeError("The activation intent was not committed before launching the trial")
        return subprocess.Popen(command[-1:], user=1000, group=1000, **kwargs)

    trial.subprocess = SimpleNamespace(Popen=fixture_launcher)
    files = InstallFiles(DATA, stage)
    if fault == "confirm":
        first_frame = False
        healthy = trial.TrialBoot.healthy

        def observe_frame(trial_boot):
            nonlocal first_frame
            first_frame = healthy(trial_boot)
            return first_frame

        def confirm_after_frame(command, target=None):
            if command == "--set_success" and not first_frame:
                raise RuntimeError("The worker attempted slot confirmation before a fresh UI frame")
            return controller.abctl(command, target)

        trial.TrialBoot.healthy = observe_frame
        slots.abctl = confirm_after_frame
    if cut == "confirm":
        save = Transaction.save

        def interrupt_after_confirmation_intent(transaction, journal, **changes):
            saved = save(transaction, journal, **changes)
            if saved.phase == Phase.CONFIRM:
                os.kill(os.getpid(), signal.SIGKILL)
            return saved

        Transaction.save = interrupt_after_confirmation_intent
    elif cut == "finish":
        handoff = files.finish_handoff

        def interrupt_after_handoff():
            handoff()
            os.kill(os.getpid(), signal.SIGKILL)

        files.finish_handoff = interrupt_after_handoff
    if fault == "profile":
        staged_profile = wifi.read_keyfile(files.profile)
        if not restarted:
            atomic_file(files.installed_profile, lambda output: output.write(b"fixture changed profile"))
            expected_error = "Retained Wi-Fi profile changed before trial confirmation"
            try:
                resume.resume_install(stage, pinned.release, files)
            except ValueError as error:
                if str(error) != expected_error:
                    raise
            else:
                raise RuntimeError("The trial accepted the changed Wi-Fi profile")
            journal = Transaction(stage, None, None).load()
            if (journal.phase != Phase.CONFIRM or slots.successful(inactive)
                    or files.launcher.read_bytes() != install.STAGE_LAUNCHER
                    or (cache / "pending").read_bytes() != f"trial-{inactive}\n".encode()
                    or UPDATE_RECEIPT.exists()
                    or wifi.read_keyfile(files.profile) != staged_profile or protected_digests() != before):
                raise RuntimeError("The changed profile did not leave a resumable trial")
            print("GROUND-CONTROL-BOOT install profile-held", flush=True)
            return
        atomic_file(files.installed_profile, lambda output: output.write(staged_profile))
    if mounted:
        staged = wifi.read_keyfile(files.profile)
        numeric_ssid = b";".join(str(byte).encode() for byte in b"Fixture Wi-Fi") + b";"
        atomic_file(files.installed_profile, lambda output: output.write(staged.replace(numeric_ssid, b"Fixture Wi-Fi")))
    resume.resume_install(stage, pinned.release, files)
    locks = set(install.LOCKS) if mounted else {install.STAGING_LOCK}
    if ((cache / "pending").exists() or set(path.name for path in stage.iterdir()) != locks
            or files.launcher.read_bytes() != install.NORMAL_LAUNCHER or not UPDATE_RECEIPT.is_file()):
        raise RuntimeError("The successful trial did not finalize its handoff")
    if fixture_cut() in ("promotion", "activation") and PROMOTION_SENTINEL.read_bytes() != b"keep after restart\n":
        raise RuntimeError("The trial removed data written after the interrupted promotion")
    if not controller.read_flags()[0][inactive] & slots.SUCCESS or protected_digests() != before:
        raise RuntimeError("The trial did not confirm the target slot with protected partitions intact")
    verify_trial_support(files.checkout, pinned.release)
    verify_written(pinned.release.images, system_mounted=True)
    print("GROUND-CONTROL-BOOT install trial-complete", flush=True)


def interrupt_confirmation():
    worker = subprocess.run([sys.executable, __file__, "trial", "--confirm-worker"], timeout=30)
    if worker.returncode != -signal.SIGKILL:
        raise RuntimeError("The worker did not stop after recording the first trial acknowledgement")
    controller = configure_platform(Path("/cache"))
    _, _, target = fixture_slots()
    stage = private_stage(DATA)
    journal = Transaction(stage, None, None).load()
    if (journal.phase != Phase.CONFIRM or journal.trial_boot_id != slots.boot_state().boot_id
            or controller.read_flags()[0][target] & slots.SUCCESS):
        raise RuntimeError("The interruption did not leave confirmation pending in the original trial boot")
    print("GROUND-CONTROL-BOOT install confirmation-interrupted", flush=True)


def interrupt_handoff():
    worker = subprocess.run([sys.executable, __file__, "trial", "--finish-worker"], timeout=30)
    if worker.returncode != -signal.SIGKILL:
        raise RuntimeError("The worker did not stop immediately after restoring the normal launcher")
    stage = private_stage(DATA)
    files = InstallFiles(DATA, stage)
    if files.launcher.read_bytes() != install.NORMAL_LAUNCHER:
        raise RuntimeError("The normal launcher did not survive the completion interruption")
    entries = {path.name for path in stage.iterdir()}
    if "transaction.json" not in entries or entries - {
        "transaction.json", "channel", "pinned-release", "resume.pyz", "transaction.lock", install.STAGING_LOCK,
    }:
        raise RuntimeError(f"Completion left credentials or raw images after handoff ({sorted(entries)})")
    # Simulate a second interruption after reclaiming some of the remaining metadata.
    (stage / "pinned-release").unlink()
    install.sync_directory(stage)
    print("GROUND-CONTROL-BOOT install handoff-interrupted", flush=True)


def reclaim_handoff():
    running, _, inactive = fixture_slots()
    controller = configure_platform(Path("/cache"))
    before = json.loads(Path("/cache/ground-control/fixture-protected").read_bytes())
    stage = private_stage(DATA)
    files = InstallFiles(DATA, stage)
    with install.staging_lock(stage):
        if not files.completed_handoff():
            raise RuntimeError("The completed journal is still treated as an interrupted install")
        files.cleanup_completed()
    if (set(path.name for path in stage.iterdir()) != {install.STAGING_LOCK}
            or files.launcher.read_bytes() != install.NORMAL_LAUNCHER):
        raise RuntimeError("Reclaiming the completed journal changed the installed launcher")
    if running != inactive or not controller.read_flags()[0][inactive] & slots.SUCCESS or protected_digests() != before:
        raise RuntimeError("Reclaiming the completed journal changed the confirmed slot or protected partitions")
    print("GROUND-CONTROL-BOOT install handoff-reclaimed", flush=True)


def test_menu_operation(mode):
    """Run the production menu and worker on a virtual GPT without needing a display or radio."""
    from ground_control import github_source
    from ground_control.download_check import StockImage
    from ground_control.recovery.ui import Screen

    controller = configure_platform(Path("/run"))
    before = protected_digests()
    with recoverable_cache() as cache:
        (cache.parent / "keep").write_text("cached")
    backend = recovery_service.Recovery(partitions.hardware_model())
    screen = Screen(SimpleNamespace(width=536, height=240), backend, "requested")

    def complete(expected):
        screen.task.result(timeout=75)
        screen.poll_job()
        if screen.stage != expected:
            raise RuntimeError(f"Expected {expected}, got {screen.stage}")

    screen.begin()
    complete("home")
    if mode == "reset":
        # No network setup or time synchronization is available.
        screen.start_mode("reset")
    else:
        # Supply a pinned local fixture in place of GitHub and the physical Wi-Fi.
        release = fixture_release().release
        images = tuple(StockImage(i.name, i.artifact.urls, i.sparse, i.decoded_sha256, i.raw_size, i.raw_sha256)
                       for i in release.images)
        def fixture_source(opener, options, model):
            options.validate()
            return github_source.Source(release.revision, release.agnos_version, images,
                                        ("fixture-key",) if options.ssh else (), options.repo)

        def fixture_pack(opener, repo, revision, output, report):
            if (repo, revision) != ("example/openpilot", release.revision):
                raise RuntimeError("Unexpected fork or revision")
            with opener.open(release.checkout.urls[0], timeout=15) as source:
                output.write(source.read())

        github_source.resolve = fixture_source
        github_source.download_pack = fixture_pack
        recovery_service.set_clock = lambda *_: None
        backend.profile = b"fixture"
        backend.start = lambda: None
        backend.wifi.scan = lambda: []
        screen.start_mode(mode)
        complete("networks")
        screen.joined(None)
        if mode == "full":
            screen.select_source("example", "feature/test")
            screen.change(ssh="example", ssid="example", psk="1"*64)
            screen.check_options()
        else:
            screen.select_source("", "stable")
    complete("summary")
    old = (DATA / "media/old-recording", DATA / ".ssh/authorized_keys",
           DATA / "etc/NetworkManager/system-connections/old.nmconnection")
    if not all(path.is_file() for path in old) or controller.path.exists():
        raise RuntimeError("Review modified storage before consent")
    if mode == "reset":
        screen.install()
        complete("reboot")
        if any(path.exists() for path in old) or controller.path.exists():
            raise RuntimeError("Factory reset left old data or touched slot flags")
    else:
        with serve_assets(()) as requests:
            screen.install()
            complete("reboot")
        verify_written(images)
        if not requests or controller.selected() != fixture_slots()[2]:
            raise RuntimeError("Recovery did not select the verified target")
        if mode == "repair" and not all(path.is_file() for path in old):
            raise RuntimeError("Repair removed userdata")
        if mode == "full":
            tree = DATA / "openpilot"
            profile = DATA / "etc/NetworkManager/system-connections/ground-control.nmconnection"
            if (any(path.exists() for path in old) or not (DATA / "continue.sh").is_file()
                    or git(tree, "rev-parse", "HEAD").strip().decode() != release.revision
                    or git(tree, "branch", "--show-current").strip() != b"feature/test"
                    or (DATA / "params/d/GithubUsername").read_text() != "example"
                    or profile.stat().st_mode & 0o777 != 0o600):
                raise RuntimeError("Full recovery did not apply the reviewed options")
    screen.executor.shutdown()
    with recoverable_cache(readonly=True) as cache:
        if (cache.parent / "keep").exists() != (mode != "full") or protected_digests() != before:
            raise RuntimeError("Unexpected cache, persist or original slot contents")
    print(f"GROUND-CONTROL-BOOT install menu-{mode}", flush=True)


if __name__ == "__main__":
    fixture_interlock()
    model = fixture_option("model", ("tici", "tizi", "mici"))
    partitions.MODEL_PATH = Path("/run/ground-control-fixture-model")
    partitions.MODEL_PATH.write_bytes(f"comma {model}\0".encode())
    if Path("/usr/sbin/abctl").is_file():
        slots.abctl("--version")
    cut = fixture_cut()
    early_cuts = ("write", "cleanup", "promotion", "activation", "staging", "select", *SLOT_WRITE_CUTS)
    arguments = Path("/proc/cmdline").read_text().split()
    recordings = "ground_control.test_recordings=1" in arguments
    if sys.argv[1:] == ["requested"] and "ground_control.test_menu=reset" in arguments:
        test_menu_operation("reset")
    elif sys.argv[1:] == ["requested"] and "ground_control.test_menu=repair" in arguments:
        test_menu_operation("repair")
    elif sys.argv[1:] == ["requested", "--cut-worker"] and cut in early_cuts:
        install_from_recovery(cut)
    elif sys.argv[1:] == ["requested"] and "ground_control.test_menu=full" in arguments:
        test_menu_operation("full")
    elif sys.argv[1:] == ["requested"] and "ground_control.test_mounted=1" in arguments:
        install_from_mounted_agnos()
    elif sys.argv[1:] == ["requested"] and recordings:
        install_from_recovery(recordings=True)
    elif sys.argv[1:] == ["requested"]:
        if cut in early_cuts:
            interrupt_and_check_install(cut)
        else:
            install_from_recovery()
    elif sys.argv[1:] == ["interrupted-install"] and cut in ("fallback", "spent"):
        verify_failed_trial(spent=cut == "spent")
    elif sys.argv[1:] == ["interrupted-install"]:
        resume_interrupted_install()
    elif cut in ("confirm", "finish") and sys.argv[1:] == ["trial", f"--{cut}-worker"]:
        finish_trial(cut=cut)
    elif sys.argv[1:] == ["trial"]:
        restarted = "ground_control.test_trial_restart=1" in Path("/proc/cmdline").read_text().split()
        if cut == "finish" and restarted:
            reclaim_handoff()
        elif cut == "finish":
            interrupt_handoff()
        elif cut == "confirm" and not restarted:
            interrupt_confirmation()
        else:
            finish_trial(restarted=restarted)
    else:
        raise RuntimeError(f"Unexpected install fixture entry {sys.argv[1:]}")
