"""Assemble the ARM64 ramdisk runtime in a disposable Ubuntu 24.04 builder."""

import argparse
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

from ground_control.build_resume import build as build_resume
from ground_control.release import require

from .boot_image import ABCTL_ENTRY, MAX_ABCTL_BYTES, verify_slot_tool

EXES = (
    "/usr/bin/python3.12", "/usr/bin/openssl", "/usr/bin/git",
    "/usr/sbin/wpa_supplicant", "/usr/sbin/mke2fs", "/usr/sbin/blkid", "/usr/sbin/e2fsck",
)
PYTHON_LIB = Path("/usr/lib/python3.12")
PROJECT = Path(__file__).resolve().parents[1]
IGNORED = {"__pycache__", "test", "unittest", "tkinter", "idlelib", "turtledemo", "ensurepip", "pydoc_data"}


def copy(path, root):
    dest = root / path.relative_to("/")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        # Copy link targets to the requested runtime path. Ubuntu's usrmerge
        # symlinks must work inside the ramdisk independently of the build root.
        shutil.copy2(path, dest)
    return dest


def dependencies(elf):
    result = subprocess.run(["ldd", elf], text=True, capture_output=True, check=True)
    require("not found" not in result.stdout, f"Missing shared library for {elf}")
    return {Path(value) for value in re.findall(r"(?:=>\s*)?(\/\S+)\s+\(0x", result.stdout)}


def trim_python(path, names):
    return [name for name in names if name in IGNORED or name.endswith((".a", ".pyc"))]


def assemble(output, public_key, release_base, build_epoch, abctl=None, admission=None):
    from ground_control.release import https

    require(sys.platform == "linux" and platform.machine() in ("aarch64", "arm64"),
            "Build the recovery runtime in ARM64 Linux")
    require(sys.version_info[:2] == (3, 12) and PYTHON_LIB.is_dir(), "Use the Ubuntu 24.04 ARM64 builder")
    require(1704067200 <= build_epoch <= 4102444800, "Invalid recovery build timestamp")
    require(https(release_base) and "?" not in release_base, "Use an HTTPS release directory")
    subprocess.run(["openssl", "pkey", "-pubin", "-in", public_key, "-noout"], check=True)
    require(admission is None or abctl is not None, "A qualified writer requires the AGNOS slot tool")
    slot_tool = None
    if abctl is not None:
        with abctl.open("rb") as source:
            slot_tool = source.read(MAX_ABCTL_BYTES + 1)
        verify_slot_tool(slot_tool)
    output.mkdir(parents=True, exist_ok=False)
    runtime = output / "root"
    payload = output / "payload"
    payload.mkdir()
    if slot_tool is not None:
        target = runtime / ABCTL_ENTRY
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(slot_tool)
        target.chmod(0o755)
    if admission is not None:
        target = runtime / "usr/libexec/ground-control-admission"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(admission, target)
        target.chmod(0o755)
        admission = target

    for binary in map(Path, EXES):
        copy(binary, runtime)
        for library in dependencies(binary):
            copy(library, runtime)
    python = runtime / "usr/bin/python3"
    python.symlink_to("python3.12")
    libc = Path("/lib/ld-linux-aarch64.so.1")
    copy(libc, runtime)

    shutil.copytree(PYTHON_LIB, runtime / PYTHON_LIB.relative_to("/"), ignore=trim_python)
    for extension in (PYTHON_LIB / "lib-dynload").glob("*.so"):
        for library in dependencies(extension):
            copy(library, runtime)
    for config in ("/etc/ssl/certs/ca-certificates.crt", "/etc/mke2fs.conf", "/etc/nsswitch.conf"):
        copy(Path(config), runtime)
    screen = PROJECT / "recovery" / "screen.c"
    library = payload / "screen.so"
    flags = subprocess.check_output(["pkg-config", "--cflags", "--libs", "libdrm", "freetype2"], text=True).split()
    subprocess.run(["cc", "-O2", "-Wall", "-Wextra", "-Werror", "-fPIC", "-shared", screen,
                    "-o", library, *flags], check=True)
    for dependency in dependencies(library):
        copy(dependency, runtime)
    shutil.copy2(PROJECT.parent / "assets/sora.ttf", payload / "sora.ttf")
    shutil.copy2(PROJECT.parent / "assets/Sora-LICENSE.txt", payload / "Sora-LICENSE.txt")
    (runtime / "etc").mkdir(exist_ok=True)
    (runtime / "etc/hosts").write_text("127.0.0.1 localhost\n")
    (runtime / "firmware").mkdir()
    (runtime / "dsp").mkdir()

    package = payload / "ground_control"
    package.mkdir()
    for filename in ("__init__.py", "bench_readback.py", "install.py", "release.py", "partitions.py", "slots.py",
                     "transaction.py", "trial.py", "userdata.py", "wifi.py"):
        shutil.copy2(PROJECT / filename, package / filename)
    recovery = package / "recovery"
    recovery.mkdir()
    for filename in ("clock.py", "install.py", "network.py", "provision.py", "service.py", "storage.py", "ui.py"):
        shutil.copy2(PROJECT / "recovery" / filename, recovery / filename)
    for executable in ("start", "dhcp"):
        shutil.copy2(PROJECT / "recovery" / executable, payload / executable)
    build_resume(payload / "resume.pyz", public_key, admission)
    shutil.copy2(public_key, payload / "release.pub.pem")
    (payload / "release-url").write_text(release_base.rstrip("/") + "\n")
    (payload / "build-epoch").write_text(f"{build_epoch}\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--public-key", required=True, type=Path)
    parser.add_argument("--release-base", required=True)
    parser.add_argument("--build-epoch", required=True, type=int)
    parser.add_argument("--abctl", type=Path)
    parser.add_argument("--admission", type=Path)
    args = parser.parse_args()
    assemble(args.output, args.public_key, args.release_base, args.build_epoch, args.abctl, args.admission)
