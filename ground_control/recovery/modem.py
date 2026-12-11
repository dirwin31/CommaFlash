"""Start AGNOS's Wi-Fi stack from the recovery ramdisk.

comma's WLAN firmware runs on the modem subsystem, which only comes up with AGNOS's daemons. They do not fit in
the boot partition, so copy them from an installed system slot into memory and run AGNOS's own wifi.sh there.
Copying leaves no system partition mounted while an install rewrites one.
"""

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from ground_control.install import blkid
from ground_control.release import require

SYSTEM = Path("/run/ground-control-system")
STACK = Path("/run/ground-control-wifi")
LOG = Path("/run/ground-control-wifi.log")
SCRIPT = "/usr/comma/wifi.sh"
LOADER = "/lib/ld-linux-aarch64.so.1"
PROGRAMS = (
    "/usr/bin/bash", "/usr/bin/basename", "/usr/bin/sleep", "/usr/bin/irsc_util", "/usr/sbin/rmt_storage",
    "/usr/sbin/tftp_server", "/usr/bin/pdmappersvc", "/usr/sbin/cnss_daemon",
)
FILES = (SCRIPT, "/etc/passwd", "/etc/group", "/etc/ld.so.cache")
# Board data, kernel-loaded firmware and the files tftp_server serves to the modem.
TREES = ("/usr/comma/wlan", "/usr/lib/firmware", "/system/rfs")
LINKS = ("bin", "sbin", "lib", "lib64")
# rmt_storage reads the modem's file system from these by name.
EFS = ("modemst1", "modemst2", "fsc", "fsg")
SHARED = ("dev", "proc", "sys", "firmware", "dsp", "persist")


def within(root, name):
    """Find a file on a mounted system, following links as that system would."""
    path, parts = root, list(Path(name).parts[1:])
    for _ in range(100):
        if not parts:
            return path
        path = path / parts.pop(0)
        if path.is_symlink():
            target = Path(os.readlink(path))
            if target.is_absolute():
                path, parts = root, [*target.parts[1:], *parts]
            else:
                path, parts = path.parent, [*target.parts, *parts]
    raise ValueError(f"Could not follow {name} on the system partition")


def copy_stack(system, stack):
    """Copy everything wifi.sh runs or reads from an AGNOS system into a root of its own."""
    for name in LINKS:
        (stack / "usr" / name).mkdir(parents=True, exist_ok=True)
        (stack / name).symlink_to(f"usr/{name}")
    needed = {*PROGRAMS, *FILES}
    for program in PROGRAMS:
        listing = subprocess.check_output(["chroot", system, LOADER, "--list", program], text=True, timeout=30)
        require("not found" not in listing, f"{program} is missing a library")
        needed.update(re.findall(r"(?:=>\s*)?(/\S+)\s+\(0x", listing))
    for name in sorted(needed):
        target = stack / name.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(within(system, name), target)
    for name in TREES:
        shutil.copytree(within(system, name), stack / name.lstrip("/"), symlinks=True, dirs_exist_ok=True)
    (stack / "usr/lib64/ld-linux-aarch64.so.1").symlink_to("../lib/ld-linux-aarch64.so.1")
    # There is no journal here: run each daemon directly.
    shim = stack / "usr/bin/systemd-cat"
    shim.write_text('#!/bin/bash\nshift 2\nexec "$@"\n')
    shim.chmod(0o755)
    # Scratch space in memory. The modem's writable files must not land on userdata, which may be reformatted.
    for name in ("tmp", "run", "var/log", "data/misc/wifi", *SHARED):
        (stack / name).mkdir(parents=True, exist_ok=True)
    for link in (stack / "system/rfs").rglob("*"):
        if link.is_symlink() and os.readlink(link).startswith("/data/"):
            (stack / os.readlink(link).lstrip("/")).mkdir(parents=True, exist_ok=True)


def mount(*arguments):
    subprocess.run(["mount", *arguments], check=True, timeout=15)


def collect(partitions, slots):
    """Fill STACK from the first installed system that has a complete Wi-Fi stack."""
    SYSTEM.mkdir(exist_ok=True)
    failures = []
    for slot in slots:
        try:
            mount("-t", "ext4", "-o", "ro,noload,nodev,nosuid", partitions[f"system_{slot}"], SYSTEM)
        except (KeyError, subprocess.SubprocessError) as error:
            failures.append(f"system_{slot}: {error}")
            continue
        try:
            copy_stack(SYSTEM, STACK)
            return
        except (OSError, ValueError, shutil.Error, subprocess.SubprocessError) as error:
            failures.append(f"system_{slot}: {error}")
            shutil.rmtree(STACK, ignore_errors=True)
        finally:
            subprocess.run(["umount", SYSTEM], check=True, timeout=15)
    print("\n".join(failures), flush=True)
    raise ValueError("No installed AGNOS system could supply the Wi-Fi software")


def prepare_kernel(partitions):
    """What AGNOS's boot.sh sets up before wifi.sh can run."""
    # Without this a modem crash resets the whole device.
    for level in Path("/sys/bus/msm_subsys/devices").glob("subsys*/restart_level"):
        level.write_text("related")
    timeout = Path("/sys/class/firmware/timeout")
    if timeout.exists():
        timeout.write_text("1")  # Nothing here answers a request for missing firmware.
    by_name = Path("/dev/block/bootdevice/by-name")
    by_name.mkdir(parents=True, exist_ok=True)
    for label in EFS:
        require(label in partitions, f"Modem partition {label} is missing")
        if not (by_name / label).is_symlink():
            (by_name / label).symlink_to(partitions[label])
    persist = Path("/persist")
    persist.mkdir(exist_ok=True)
    if "persist" in partitions and not os.path.ismount(persist):
        filesystem = blkid(partitions["persist"], "TYPE")
        require(filesystem in ("ext4", "squashfs"), "Unsupported persist filesystem")
        options = "ro,nosuid,nodev,noexec"
        if filesystem == "ext4":
            options += ",noload"
        mount("-t", filesystem, "-o", options, partitions["persist"], persist)
    # The kernel loads firmware from this root, not from the one wifi.sh runs in.
    firmware = Path("/lib/firmware")
    if not os.path.lexists(firmware):
        firmware.symlink_to(STACK / "usr/lib/firmware")


def start(partitions, slots, *, patience=60):
    """Boot the modem and wait for the Wi-Fi interface. The daemons stay up until the device restarts."""
    collect(partitions, slots)
    prepare_kernel(partitions)
    for name in SHARED:
        mount("-o", "bind", f"/{name}", STACK / name)
    with LOG.open("ab") as log:
        process = subprocess.Popen(["chroot", STACK, SCRIPT], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   env={"PATH": "/usr/sbin:/usr/bin"}, start_new_session=True)
    deadline = time.monotonic() + patience
    while not Path("/sys/class/net/wlan0").exists():
        require(process.poll() is None and time.monotonic() < deadline, "The Wi-Fi interface did not appear")
        time.sleep(0.2)
