"""Exercise the install worker on a disposable QEMU GPT disk."""

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from ground_control import install, partitions, slots, trial, wifi
from ground_control.bench_readback import capture_preservation, capture_readback
from ground_control.install import InstallFiles, private_stage, trusted_file, verify_admission
from ground_control.recovery import install as recovery_install
from ground_control.recovery import service as recovery_service
from ground_control.recovery.install import Cancellation, RecoveryInstaller, profile_for
from ground_control.recovery.provision import Phase as PreparationPhase, PinnedRelease, RecoveryPreparation
from ground_control.recovery.storage import RUNTIME, recoverable_cache
from ground_control.release import CHUNK, MAX_DESCRIPTOR, PARTITIONS, atomic_file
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
            flags[target] = slots.ACTIVE | slots.RETRIES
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

    def fixture_admission(provider=None, *, operation=None):
        fixture_interlock()
        verify_admission(provider, operation=operation)

    install.verify_admission = fixture_admission
    recovery_install.verify_admission = fixture_admission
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


def verify_ready_for_trial(controller, pinned, before, profile, outcome, *, preservation=None):
    _, original, inactive = fixture_slots()
    if outcome != "reboot" or protected_digests() != before:
        raise RuntimeError("Recovery did not reach its trial boundary with the active slot intact")
    verify_written(pinned.release.images)
    stage = private_stage(DATA)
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
        if ((cache / "pending").read_bytes() != f"trial-{inactive}\n".encode()
                or trusted_file(cache / "channel", 16) != channel or controller.selected() != inactive):
            raise RuntimeError("Recovery did not preserve the selected channel and verified slot")
        atomic_file(cache / "fixture-protected", lambda destination: destination.write(json.dumps(before).encode()))
    print("GROUND-CONTROL-BOOT install ready-for-trial", flush=True)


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
    worker, review = reviewed_install(pinned, reformat=not recordings, media_id=media_id)
    profile = profile_for(b"Fixture Wi-Fi", None)
    if cut:
        {"write": install_write_cut, "promotion": install_promotion_cut, "activation": install_activation_cut,
         "staging": install_staging_cut}[cut]()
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
        worker = subprocess.run([sys.executable, __file__, "userdata-unavailable", "--cut-worker"], timeout=80)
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
        expected_phase = {"write": Phase.WRITE, "promotion": Phase.INSTALL, "activation": Phase.ACTIVATION_READY}[cut]
        if (journal.phase, journal.original, journal.target) != (expected_phase, original, inactive):
            raise RuntimeError("The interrupted install did not retain its original journal phase")
        if cut == "write":
            verify_partial_write(stage, pinned)
        else:
            verify_promoted_checkout(stage, pinned, profile_restored=cut == "activation")
    cache_root = RUNTIME / "cache"
    if not cache_root.is_mount() or cache_root.stat().st_dev != partitions.partition_named("cache").device:
        raise RuntimeError("The interrupted worker left an unexpected cache mount")
    cache = cache_root / "ground-control"
    controller = FixtureSlotController(cache_root)
    expected_target_flags = 0 if cut == "staging" else slots.UNBOOTABLE
    if ((cache / "pending").read_bytes() != b"prepare\n" or controller.selected() != original
            or controller.read_flags()[0][inactive] != expected_target_flags):
        raise RuntimeError("The target slot became selectable before the interrupted install finished")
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

    # Read the saved profile after mounting the proven formatted filesystem.
    with recoverable_cache(readonly=True) as cache:
        storage = recovery_install.RecoveryStorage(partitions.hardware_model(), fixture_interlock, cache)
        plan = recovery_install.RecoveryPreparation(cache, storage, None).load()
    stage = private_stage(storage.mount(plan.filesystem))
    transaction = Transaction(stage, pinned.release, None)
    journal = transaction.load() if transaction.path.exists() else None
    profile = trusted_file(stage / "wifi.nmconnection", wifi.MAX_KEYFILE)
    checkout = DATA / "openpilot"
    promoted = journal is not None and journal.phase in (Phase.INSTALL, Phase.ACTIVATION_READY)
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
    else:
        if writes or "Removing old userdata" in progress or checkout.stat().st_ino != promoted_inode:
            raise RuntimeError("Recovery repeated a write, erase, or checkout promotion")
        if PROMOTION_SENTINEL.read_bytes() != b"keep after restart\n":
            raise RuntimeError("Recovery removed data created after promotion")
        if journal.phase == Phase.ACTIVATION_READY:
            verified = [message.removeprefix("Verifying ") for message in progress if message.startswith("Verifying ")]
            if verified != [image.name for image in pinned.release.images] or "Installing StarPilot" in progress:
                raise RuntimeError("Recovery did not reverify the inactive slot before its first activation request")
    if journal is not None and transaction.load().transaction_id != journal.transaction_id:
        raise RuntimeError("Recovery replaced the interrupted install")
    verify_ready_for_trial(controller, pinned, before, profile, outcome)


def verify_failed_trial():
    running, original, inactive = fixture_slots()
    if running != original:
        raise RuntimeError("Failed-trial recovery must boot the original slot")
    controller = configure_platform(RUNTIME / "cache")
    with recoverable_cache() as cache:
        marker = cache / "pending"
        expected_marker = f"trial-{inactive}\n".encode()
        state = controller.read()
        if marker.read_bytes() != expected_marker or state["selected"] != inactive:
            raise RuntimeError("The fixture did not start with the trial scheduled")
        before = json.loads((cache / "fixture-protected").read_bytes())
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
    if saved != (pinned.release, None, "The trial slot is no longer selected. Use USB recovery."):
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
    print("GROUND-CONTROL-BOOT install trial-fallback-held", flush=True)


def finish_trial(*, cut="", restarted=False):
    from ground_control import resume

    running, _, inactive = fixture_slots()
    if running != inactive or install.ADMISSION.exists():
        raise RuntimeError("The trial must boot the target without a system admission provider")
    controller = configure_platform(Path("/cache"))
    cache = Path("/cache/ground-control")
    before = json.loads((cache / "fixture-protected").read_bytes())
    pinned = PinnedRelease.read(cache / "pinned-release", ROOT / "release.pub.pem", fixture_channel(), partitions.hardware_model())
    stage = private_stage(DATA)
    if trusted_file(stage / "pinned-release", MAX_DESCRIPTOR + 64) != pinned.signature + pinned.descriptor:
        raise RuntimeError("The staged install and cache disagree")

    def fixture_launcher(command, **kwargs):
        if command != ["/usr/sbin/runuser", "-u", "comma", "--", "/data/openpilot/launch_openpilot.sh"]:
            raise RuntimeError("Unexpected trial launcher")
        return subprocess.Popen(command[-1:], user=1000, group=1000, **kwargs)

    trial.subprocess = SimpleNamespace(Popen=fixture_launcher)
    files = InstallFiles(DATA, stage)
    fault = fixture_cut()
    if fault in ("confirm", "trial-power"):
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
    if fault in ("profile", "trial-power"):
        staged_profile = wifi.read_keyfile(files.profile)
        if not restarted:
            if fault == "profile":
                atomic_file(files.installed_profile, lambda output: output.write(b"fixture changed profile"))
                expected_error = "Retained Wi-Fi profile changed before trial confirmation"
            else:
                expected_error = "Trial confirmation requires external power and a parked device"

                def reject_trial_admission(provider=None, *, operation=None):
                    fixture_interlock()
                    if provider is None or operation != "--confirm-trial" or not first_frame:
                        raise RuntimeError("The worker checked trial power before a fresh UI frame")
                    raise ValueError(expected_error)

                install.verify_admission = reject_trial_admission
            try:
                resume.resume_install(stage, pinned.release, files)
            except ValueError as error:
                if str(error) != expected_error:
                    raise
            else:
                raise RuntimeError(f"The trial accepted the {fault} fault")
            journal = Transaction(stage, None, None).load()
            if (journal.phase != Phase.CONFIRM or slots.successful(inactive)
                    or files.launcher.read_bytes() != install.STAGE_LAUNCHER
                    or (cache / "pending").read_bytes() != f"trial-{inactive}\n".encode()
                    or UPDATE_RECEIPT.exists()
                    or wifi.read_keyfile(files.profile) != staged_profile or protected_digests() != before):
                raise RuntimeError(f"The {fault} fault did not leave a resumable trial")
            print(f"GROUND-CONTROL-BOOT install {fault}-held", flush=True)
            return
        if fault == "profile":
            atomic_file(files.installed_profile, lambda output: output.write(staged_profile))
    resume.resume_install(stage, pinned.release, files)
    if ((cache / "pending").exists() or set(path.name for path in stage.iterdir()) != {install.STAGING_LOCK}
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


if __name__ == "__main__":
    fixture_interlock()
    model = fixture_option("model", ("tici", "tizi", "mici"))
    partitions.MODEL_PATH = Path("/run/ground-control-fixture-model")
    partitions.MODEL_PATH.write_bytes(f"comma {model}\0".encode())
    if Path("/usr/sbin/abctl").is_file():
        slots.abctl("--version")
    cut = fixture_cut()
    early_cuts = ("write", "promotion", "activation", "staging")
    if sys.argv[1:] == ["userdata-unavailable", "--cut-worker"] and cut in early_cuts:
        install_from_recovery(cut)
    elif sys.argv[1:] == ["userdata-unavailable"]:
        if cut in early_cuts:
            interrupt_and_check_install(cut)
        else:
            install_from_recovery()
    elif sys.argv[1:] == ["interrupted-install"] and cut == "fallback":
        verify_failed_trial()
    elif sys.argv[1:] == ["interrupted-install"]:
        resume_interrupted_install()
    elif sys.argv[1:] == ["requested"] and "ground_control.test_recordings=1" in Path("/proc/cmdline").read_text().split():
        install_from_recovery(recordings=True)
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
