"""Boot the production early-init script in isolated ARM64 QEMU guests."""

import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from ground_control.release import PARTITIONS

from .build import build

BUSYBOX = Path("/usr/local/bin/ground-control-busybox")
VM_KERNEL = Path("/boot/vmlinuz-virt")
VOLUME_SIZE = 8 * 1024**2
# What comma's bootloader adds on a normal boot. Recovery images rename the kernel's skip_initramfs option.
BOOTLOADER = "skip_initramfs rootwait ro init=/sbin/init"
EXT4_INCOMPAT_OFFSET = 1024 + 0x60
EXT4_MAGIC_OFFSET = 1024 + 0x38
EXT4_NEEDS_RECOVERY = 0x4
MENU_CASES = ("menu-reset", "menu-repair", "menu-full")
INSTALL_CASES = {**dict.fromkeys(MENU_CASES, ""),
                 "install": "", "install-write-cut": "write", "install-cleanup-cut": "cleanup", "install-promotion-cut": "promotion",
                 "install-activation-cut": "activation", "install-staging-cut": "staging",
                 "install-finish-cut": "finish", "install-confirm-cut": "confirm",
                 "install-recordings": "", "install-fallback": "fallback", "install-profile": "profile",
                 "install-select-cut": "select", "install-marker-cut": "marker", "install-gpt-cut": "gpt",
                 "install-lun-cut": "lun", "install-spent-cut": "spent", "install-mounted": ""}
EARLY_INSTALL_CUTS = ("write", "cleanup", "promotion", "activation", "staging", "select", "marker", "gpt", "lun", "spent")

NORMAL = """#!/bin/busybox sh
set -eu
test -b /dev/vda
test -r /proc/cmdline
test -d /sys/class/block
test -d /run/ground-control-cache
printf 'GROUND-CONTROL-BOOT normal %s\\n' "$(/bin/busybox cat /etc/fixture-slot)" >/dev/console
exec /bin/busybox poweroff -f
"""
RECOVERY = """#!/bin/busybox sh
if /bin/busybox grep -q "ground_control.test_install=1" /proc/cmdline; then
  cd /recovery
  export PATH=/usr/bin:/usr/sbin:/bin
  export TMPDIR=/run
  /usr/bin/python3 /recovery/test_install.py "$1" || printf 'GROUND-CONTROL-BOOT install recovery-failed\\n'
elif /bin/busybox grep -q "ground_control.test_provision=" /proc/cmdline; then
  cd /recovery
  export PATH=/usr/bin:/usr/sbin:/bin
  export TMPDIR=/run
  exec 0</dev/console 1>/dev/console 2>&1
  /usr/bin/python3 /recovery/test_provision.py "$1" || printf 'GROUND-CONTROL-BOOT recovery provision-failed\\n'
else
  printf 'GROUND-CONTROL-BOOT recovery %s\\n' "$1" >/dev/console
fi
exec /bin/busybox poweroff -f
"""
PREINIT = """#!/bin/busybox sh
set -eu
export PATH=/bin
/bin/busybox --install -s /bin
mount -t proc proc /proc
modprobe virtio_mmio
modprobe virtio_blk
modprobe ext4
taps=
for arg in $(cat /proc/cmdline); do
  case "$arg" in
    ground_control.test_taps=*) taps="${arg#*=}" ;;
    ground_control.test_recordings=1) modprobe nvme ;;
    ground_control.test_mounted=1) modprobe overlay ;;
  esac
done
umount /proc
if [ -n "$taps" ]; then
  mount() {
    /bin/busybox mount "$@" || return
    if [ "$*" = "-t sysfs sysfs /sys" ]; then
      /bin/busybox mount -t tmpfs tmpfs /sys/class/input
      counter=/sys/class/input/input0/device/touch_count
      mkdir -p "${counter%/*}"
      printf '4\\n' >"$counter"
      if [ "$taps" = none ]; then printf '0\\n' >"$counter"; fi
      if [ "$taps" = fifth ]; then
        (sleep 2; printf '5\\n' >"$counter.next"; mv "$counter.next" "$counter") &
      fi
    fi
  }
  . /init
fi
exec /init
"""


@dataclass(frozen=True)
class Scenario:
    name: str
    expected: str
    slot: str = "a"
    userdata: str = "valid"
    system: str = "valid"
    cache: str = "valid"
    marker: str = ""
    explicit: bool = False
    provision: str = ""
    taps: str = ""
    model: str = "mici"
    channel: str = "stable"


SCENARIOS = (
    Scenario("healthy slot A", "normal a"),
    Scenario("healthy slot B", "normal b", slot="b"),
    Scenario("missing userdata is left to AGNOS", "normal a", userdata="missing"),
    Scenario("corrupt userdata is left to AGNOS", "normal a", userdata="corrupt"),
    Scenario("unfinished install with unreadable userdata", "recovery userdata-unavailable",
             userdata="corrupt", marker="prepare"),
    Scenario("explicit recovery with unreadable userdata", "recovery requested", userdata="corrupt", explicit=True),
    Scenario("corrupt system", "recovery normal-root-unavailable", system="corrupt"),
    Scenario("incomplete system root", "recovery normal-root-unavailable", system="incomplete"),
    Scenario("missing mountpoint", "recovery normal-root-unavailable", system="no-run"),
    Scenario("symlinked mountpoint", "recovery normal-root-unavailable", system="linked-run"),
    Scenario("pending format", "recovery interrupted-install", marker="prepare"),
    Scenario("unreadable cache with a pending install stays in recovery", "recovery cache-unavailable",
             cache="corrupt", marker="prepare"),
    Scenario("missing cache stays in recovery", "recovery cache-unavailable", cache="missing"),
    Scenario("invalid pending marker stays in recovery", "recovery cache-unavailable", cache="invalid-marker"),
    Scenario("malformed trial marker", "recovery cache-unavailable", slot="b", marker="trial-b\ngarbage"),
    Scenario("trial intent target", "normal b", slot="b", marker="trial-b\nintent"),
    Scenario("trial target", "normal b", slot="b", marker="trial-b"),
    Scenario("failed trial fallback", "recovery interrupted-install", marker="trial-b"),
    Scenario("explicit recovery", "recovery requested", explicit=True),
    Scenario("delayed fifth tap", "recovery requested", taps="fifth", system="dirty"),
    Scenario("four taps", "normal a", taps="four", system="dirty"),
    Scenario("untouched screen", "normal a", taps="none"),
    Scenario("provision after a process cut", "recovery provision-resumed", userdata="corrupt", provision="format"),
    Scenario("provision after a truncated download", "recovery provision-download-resumed",
             userdata="corrupt", provision="download"),
    Scenario("provision after killing the download worker", "recovery provision-kill-resumed",
             userdata="corrupt", provision="kill"),
    Scenario("provision after interrupting checkout", "recovery provision-checkout-resumed",
             userdata="corrupt", provision="checkout"),
    Scenario("provision after expanding an image", "recovery provision-archive-resumed",
             userdata="corrupt", provision="archive"),
    Scenario("provision after completing an image download", "recovery provision-cache-resumed",
             userdata="corrupt", provision="cache"),
    Scenario("five taps and offline factory reset", "install menu-reset", taps="fifth", provision="menu-reset"),
    Scenario("five taps and AGNOS repair", "install menu-repair", taps="fifth", provision="menu-repair"),
    Scenario("five taps and full fork recovery", "install menu-full", taps="fifth", provision="menu-full"),
    Scenario("install and confirm trial boot", "install trial-complete", userdata="corrupt", provision="install"),
    Scenario("install Stable on comma 3X", "install trial-complete", userdata="corrupt", provision="install",
             model="tizi"),
    Scenario("resume Testing on comma 3 after an inactive-slot write cut", "install trial-complete",
             slot="b", userdata="corrupt", provision="install-write-cut", model="tici", channel="testing"),
    Scenario("install with existing userdata and a recording drive", "install trial-complete",
             explicit=True, provision="install-recordings"),
    Scenario("install from mounted AGNOS", "install trial-complete", provision="install-mounted",
             slot="b", model="tizi", channel="testing"),
    Scenario("resume after interrupted userdata cleanup", "install trial-complete", provision="install-cleanup-cut"),
    Scenario("resume after recovery stages a release", "install trial-complete",
             userdata="corrupt", provision="install-staging-cut"),
    Scenario("resume an interrupted inactive-slot write", "install trial-complete",
             userdata="corrupt", provision="install-write-cut"),
    Scenario("resume an interrupted install from slot B into slot A", "install trial-complete",
             slot="b", userdata="corrupt", provision="install-write-cut"),
    Scenario("hold recovery after slot A falls back to slot B", "install trial-fallback-held",
             slot="b", userdata="corrupt", provision="install-fallback"),
    Scenario("resume after checkout promotion", "install trial-complete",
             userdata="corrupt", provision="install-promotion-cut"),
    Scenario("resume before requesting slot activation", "install trial-complete",
             userdata="corrupt", provision="install-activation-cut"),
    Scenario("verify a fresh trial after interrupted confirmation", "install trial-complete",
             userdata="corrupt", provision="install-confirm-cut"),
    Scenario("hold and resume trial confirmation after Wi-Fi profile changes", "install trial-complete",
             userdata="corrupt", provision="install-profile"),
    Scenario("activate again after power was cut during the switch", "install trial-complete",
             userdata="corrupt", provision="install-select-cut"),
    Scenario("resume after a cut following the activation marker", "install trial-complete",
             userdata="corrupt", provision="install-marker-cut"),
    Scenario("recover the GPT-to-UFS activation interruption", "install trial-complete",
             userdata="corrupt", provision="install-gpt-cut"),
    Scenario("boot the selected target before committing the trial marker", "install trial-complete",
             userdata="corrupt", provision="install-lun-cut"),
    Scenario("hold recovery when an unconfirmed activation shows spent retries", "install trial-spent-held",
             userdata="corrupt", provision="install-spent-cut"),
    Scenario("reclaim completed staging after interrupted handoff", "install handoff-reclaimed",
             userdata="corrupt", provision="install-finish-cut"),
)


def executable(path, text):
    path.write_text(text)
    path.chmod(0o755)


def kernel_image(output):
    """Unpack Alpine's EFI zboot payload for direct QEMU boot."""
    zboot = VM_KERNEL.read_bytes()
    if zboot[56:60] == b"ARMd":
        output.write_bytes(zboot)
        return
    marker = b"\x1f\x8b\x08"
    start = zboot.find(marker)
    while start != -1:
        try:
            decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            header = decoder.decompress(zboot[start:], max_length=64)
            if header[56:60] == b"ARMd":
                output.write_bytes(zlib.decompress(zboot[start:], 16 + zlib.MAX_WBITS))
                return
        except zlib.error:
            pass
        start = zboot.find(marker, start + 1)
    raise ValueError("Could not extract the ARM64 test kernel Image")


def ext4(path, tree, size=VOLUME_SIZE, *, dirty=False):
    with path.open("wb") as volume:
        volume.truncate(size)
    command = ["mke2fs", "-q", "-t", "ext4", "-b", "4096", "-d", tree]
    if dirty:
        command += ["-O", "^metadata_csum"]
    subprocess.run([*command, path], check=True)
    if dirty:
        with path.open("r+b") as volume:
            # Set EXT4_FEATURE_INCOMPAT_RECOVER in s_feature_incompat.
            volume.seek(EXT4_INCOMPAT_OFFSET)
            flags = int.from_bytes(volume.read(4), "little")
            volume.seek(EXT4_INCOMPAT_OFFSET)
            volume.write((flags | EXT4_NEEDS_RECOVERY).to_bytes(4, "little"))


def system_volume(directory, slot, state):
    tree = directory / f"root-{slot}"
    for name in ("bin", "sbin", "dev", "etc", "proc", "sys"):
        (tree / name).mkdir(parents=True)
    if state == "linked-run":
        (tree / "run").symlink_to("etc")
    elif state != "no-run":
        (tree / "run").mkdir()
    shutil.copyfile(BUSYBOX, tree / "bin/busybox")
    (tree / "bin/busybox").chmod(0o755)
    (tree / "bin/sh").symlink_to("busybox")
    (tree / "etc/fixture-slot").write_text(slot + "\n")
    if state != "incomplete":
        executable(tree / "sbin/init", NORMAL)
    image = directory / f"system_{slot}.ext4"
    if state != "corrupt":
        ext4(image, tree, dirty=state == "dirty")
    return image


def fixture_disk(directory, scenario):
    image = directory / "disk.raw"
    install_test = scenario.provision in INSTALL_CASES
    labels = ("system_a", "system_b", "unused" if scenario.userdata == "missing" else "userdata",
              "unused_cache" if scenario.cache == "missing" else "cache")
    large_userdata = scenario.provision in ("download", "kill", "checkout", "archive", "cache")
    sizes = (8, 8, 256 if large_userdata else 8, 8)
    if install_test:
        labels += tuple(f"{name}_{slot}" for slot in ("a", "b") for name in PARTITIONS if name != "system") + ("persist",)
        systems = (8, 96) if scenario.slot == "a" else (96, 8)
        sizes = (*systems, 384, 8) + (8,) * (len(labels) - 4)
    with image.open("wb") as drive:
        drive.truncate((sum(sizes) + 16) * 1024**2)
    table = "label: gpt\n" + "".join(f'size={size}MiB, name="{name}"\n' for size, name in zip(sizes, labels))
    subprocess.run(["sfdisk", "--quiet", image], text=True, input=table, check=True)
    partition_table = json.loads(subprocess.check_output(["sfdisk", "--json", image]))["partitiontable"]
    partitions = {entry["name"]: entry["start"] * partition_table["sectorsize"]
                  for entry in partition_table["partitions"]}
    volumes = {f"system_{slot}": system_volume(directory, slot, scenario.system if slot == scenario.slot else "valid")
               for slot in ("a", "b")}
    cache = directory / "cache"
    cache.mkdir()
    if scenario.cache == "invalid-marker":
        (cache / "ground-control/pending").mkdir(parents=True)
    elif scenario.marker:
        (cache / "ground-control").mkdir()
        (cache / "ground-control/pending").write_text(scenario.marker + "\n")
    if scenario.cache != "missing":
        volume = volumes["cache"] = directory / "cache.ext4"
        ext4(volume, cache)
        if scenario.cache == "corrupt":
            with volume.open("r+b") as damaged:
                damaged.seek(EXT4_MAGIC_OFFSET)
                damaged.write(bytes(2))
    if scenario.userdata == "valid" or install_test:
        tree = directory / "userdata"
        tree.mkdir()
        if install_test:
            for name in ("media/old-recording", ".ssh/authorized_keys", "etc/NetworkManager/system-connections/old.nmconnection"):
                old = tree / name
                old.parent.mkdir(parents=True, exist_ok=True)
                old.write_text("fixture old userdata\n")
        volume = volumes["userdata"] = directory / "userdata.ext4"
        ext4(volume, tree, sizes[2] * 1024**2 if scenario.userdata == "valid" else VOLUME_SIZE)
        if scenario.userdata == "corrupt":
            with volume.open("r+b") as userdata:
                # Damage the primary ext4 superblock signature in this disposable image.
                userdata.seek(EXT4_MAGIC_OFFSET)
                userdata.write(bytes(2))
    with image.open("r+b") as drive:
        if install_test:
            drive.seek(partitions["persist"])
            drive.write(b"fixture device identity\n")
        for label, volume in volumes.items():
            if volume.is_file():
                drive.seek(partitions[label])
                with volume.open("rb") as source:
                    shutil.copyfileobj(source, drive)
    return image, partitions


def run(scenario, kernel, ramdisk, workspace):
    directory = workspace / scenario.name.replace(" ", "-")
    directory.mkdir()
    disk, partitions = fixture_disk(directory, scenario)
    common = "console=ttyAMA0 rdinit=/lab-init quiet panic=1"
    install_test = scenario.provision in INSTALL_CASES
    if install_test:
        common += (f" ground_control.test_install=1 ground_control.test_original_slot={scenario.slot}"
                   f" ground_control.test_model={scenario.model} ground_control.test_channel={scenario.channel}")
    recordings_test = scenario.provision in ("install-recordings", "install-mounted")
    if recordings_test:
        common += " ground_control.test_recordings=1"
    if scenario.provision == "install-mounted":
        common += " ground_control.test_mounted=1"
    root = "/dev/vda1" if scenario.slot == "a" else "/dev/vda2"
    arguments = f"{common} {BOOTLOADER} root={root} androidboot.slot_suffix=_{scenario.slot}"
    if scenario.explicit:
        arguments += " ground_control.recovery=1"
    if scenario.taps:
        arguments += f" ground_control.test_taps={scenario.taps}"
    # Nothing is installing yet, so ask for recovery as an owner with unreadable userdata would.
    asked = " ground_control.recovery=1" if scenario.provision and not scenario.explicit else ""
    snapshot = "off" if scenario.provision or scenario.system == "dirty" else "on"
    command = [
        "qemu-system-aarch64", "-machine", "virt", "-cpu", "cortex-a72", "-m", "512",
        "-nodefaults", "-nic", "none", "-display", "none", "-serial", "stdio", "-monitor", "none",
        "-no-reboot", "-kernel", str(kernel), "-initrd", str(ramdisk),
        "-drive", f"file={disk},format=raw,id=fixture,if=none,snapshot={snapshot}", "-device", "virtio-blk-device,drive=fixture",
    ]
    if recordings_test:
        tree = directory / "recordings"
        tree.mkdir()
        (tree / "nvme-recording").write_text("fixture recording on the separate disk\n")
        recordings = directory / "recordings.raw"
        ext4(recordings, tree)
        command += ["-drive", f"file={recordings},format=raw,id=recordings,if=none",
                    "-device", "nvme,drive=recordings,serial=ground-control-fixture"]
    if scenario.provision in MENU_CASES:
        arguments += " ground_control.test_menu=" + scenario.provision.removeprefix("menu-")
    elif install_test:
        cut = INSTALL_CASES[scenario.provision]
        if cut in EARLY_INSTALL_CUTS:
            boot(command, f"{arguments}{asked} ground_control.test_install_cut={cut}", directory / f"{cut}-cut.log",
                 f"install {cut}-interrupted", timeout=90)
            asked = ""  # The unfinished install now brings recovery up by itself.
        if cut not in ("lun", "spent"):
            boot(command, arguments + asked, directory / "install.log", "install ready-for-trial", timeout=90)
        if cut not in ("fallback", "spent"):
            target = "b" if scenario.slot == "a" else "a"
            target_root = "/dev/vda2" if target == "b" else "/dev/vda1"
            arguments = f"{common} {BOOTLOADER} root={target_root} androidboot.slot_suffix=_{target}"
        if cut:
            arguments += f" ground_control.test_install_cut={cut}"
        if cut in ("confirm", "finish"):
            boundary = "confirmation" if cut == "confirm" else "handoff"
            boot(command, arguments, directory / f"{cut}-cut.log", f"install {boundary}-interrupted", timeout=90)
            arguments += " ground_control.test_trial_restart=1"
        if cut == "profile":
            boot(command, arguments, directory / f"{cut}-held.log", f"install {cut}-held", timeout=90)
            arguments += " ground_control.test_trial_restart=1"
    elif scenario.provision:
        cut, resume = {
            "format": ("cut", "resume"),
            "download": ("download-cut", "download-resume"),
            "kill": ("kill-cut", "kill-resume"),
            "checkout": ("checkout-cut", "checkout-resume"),
            "archive": ("archive-cut", "archive-resume"),
            "cache": ("cache-cut", "cache-resume"),
        }[scenario.provision]
        boot(command, f"{arguments}{asked} ground_control.test_provision={cut}", directory / "cut.log",
             f"recovery provision-{cut}")
        arguments += f" ground_control.test_provision={resume}"
    boot(command, arguments, directory / "boot.log", scenario.expected, timeout=90 if install_test else 45)
    if scenario.system == "dirty":
        with disk.open("rb") as backing:
            backing.seek(partitions[f"system_{scenario.slot}"])
            contents = backing.read(VOLUME_SIZE)
        baseline = hashlib.sha256((directory / f"system_{scenario.slot}.ext4").read_bytes()).digest()
        unchanged = hashlib.sha256(contents).digest() == baseline
        flags = int.from_bytes(contents[EXT4_INCOMPAT_OFFSET:EXT4_INCOMPAT_OFFSET + 4], "little")
        recovered = not flags & EXT4_NEEDS_RECOVERY
        expected_replay = scenario.expected.startswith("normal ")
        if unchanged == expected_replay or recovered != expected_replay:
            raise RuntimeError(f"Unexpected system journal replay for {scenario.name}")
    # Each case owns fresh virtual disks. Retire those before allocating another set.
    shutil.rmtree(directory)
    print(f"{scenario.name} passed", flush=True)


def boot(command, arguments, log, expected, timeout=45):
    try:
        with log.open("wb") as output:
            result = subprocess.run([*command, "-append", arguments], stdin=subprocess.DEVNULL, stdout=output,
                                    stderr=subprocess.STDOUT, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"{log.parent.name} timed out\n{log.read_text(errors='replace')[-4000:]}") from error
    transcript = log.read_text(errors="replace")
    outcomes = [line.removeprefix("GROUND-CONTROL-BOOT ") for line in transcript.splitlines()
                if line.startswith("GROUND-CONTROL-BOOT ")]
    if result.returncode != 0 or outcomes != [expected]:
        raise RuntimeError(f"{log.parent.name} expected {expected!r}, got {outcomes!r}\n{transcript[-4000:]}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", action="append", choices=[scenario.name for scenario in SCENARIOS])
    parser.add_argument("--runtime-bundle", type=Path, help="assembled Ground Control recovery userspace")
    parser.add_argument("--release-bundle", type=Path, help="signed recovery release metadata for the provisioning fixture")
    args = parser.parse_args()
    if bool(args.runtime_bundle) != bool(args.release_bundle):
        parser.error("--runtime-bundle and --release-bundle are required together")
    https_fixture = args.release_bundle / "https-fixture" if args.release_bundle else None
    has_https = https_fixture is not None and https_fixture.is_dir()
    install_metadata = tuple(f"install-{channel}.{suffix}" for channel in ("stable", "testing")
                             for suffix in ("json", "sig"))
    has_install = has_https and any((args.release_bundle / name).exists() for name in install_metadata)
    if has_install and not all((args.release_bundle / name).is_file() for name in install_metadata):
        parser.error("The install fixture needs signed Stable and Testing manifests")
    available = {"": True, "format": args.runtime_bundle is not None, "download": has_https,
                 "kill": has_https, "checkout": has_https, "archive": has_https, "cache": has_https,
                 **dict.fromkeys(INSTALL_CASES, has_install)}
    scenarios = []
    for scenario in SCENARIOS:
        if args.scenario is not None and scenario.name not in args.scenario:
            continue
        if available[scenario.provision]:
            scenarios.append(scenario)
        elif args.scenario:
            parser.error(f"{scenario.name} requires an assembled runtime and the matching signed boot test inputs")
    with tempfile.TemporaryDirectory(prefix="ground-control-boot-") as work:
        workspace = Path(work)
        payload, runtime = workspace / "payload", workspace / "runtime"
        payload.mkdir()
        runtime.mkdir()
        if args.runtime_bundle:
            shutil.copytree(args.runtime_bundle / "root", runtime, dirs_exist_ok=True, symlinks=True)
            shutil.copytree(args.runtime_bundle / "payload", payload, dirs_exist_ok=True, symlinks=True)
            shutil.copyfile(Path(__file__).with_name("boot_test_provision.py"), payload / "test_provision.py")
            for name in ("release.json", "release.sig"):
                shutil.copyfile(args.release_bundle / name, payload / f"fixture-{name}")
        if has_install:
            shutil.copyfile(Path(__file__).with_name("boot_test_install.py"), payload / "test_install.py")
            shutil.copyfile(Path(__file__).parents[1] / "mounted.py", payload / "ground_control/mounted.py")
            for name in install_metadata:
                shutil.copyfile(args.release_bundle / name, payload / f"fixture-{name}")
        if available["download"]:
            shutil.copytree(https_fixture, payload / "https-fixture")
        executable(payload / "start", RECOVERY)
        executable(runtime / "lab-init", PREINIT)
        shutil.copytree("/lib/modules", runtime / "lib/modules", symlinks=True)
        ramdisk = workspace / "test.cpio.gz"
        build(BUSYBOX, payload, ramdisk, 128 * 1024**2, runtime)
        kernel = workspace / "Image"
        kernel_image(kernel)
        for scenario in scenarios:
            run(scenario, kernel, ramdisk, workspace)


if __name__ == "__main__":
    main()
