"""Build the ARM64 installer accepted by AGNOS factory setup."""

import argparse
import io
import shutil
import subprocess
import tempfile
import zipapp
import zipfile
from pathlib import Path

from .bench_tls import bundle_bench_tls
from .build_bootstrap import build as build_elf
from .build_resume import MODULES, bundled_file, verify_resume_public_key, build as build_resume
from .install import MAX_RESUME_CAPSULE, RESUME_CAPSULE, check_resume_capsule
from .recovery.wifi_cache import ARCHIVE, CHECKOUT_INSTALLER, MAX_STACK, unpack
from .recovery.assets import UI_MODULES, build_display
from .release import CHUNK, MAX_DESCRIPTOR, atomic_file, https, require

ROOT = Path(__file__).resolve().parent
ASSETS = "ground_control/assets"
MAX_INSTALLER = 32 * CHUNK


def verify_installer(binary, public_key, release_base):
    require(20 <= len(binary) <= MAX_INSTALLER and binary[:6] == b"\x7fELF\x02\x01"
            and int.from_bytes(binary[18:20], "little") == 183, "Expected the Ground Control ARM64 installer ELF")
    try:
        with zipfile.ZipFile(io.BytesIO(binary)) as archive:
            for filename, expected in (("release.pub.pem", public_key.read_bytes()),
                                       ("release-url", (release_base.rstrip("/") + "\n").encode())):
                path = f"{ASSETS}/{filename}"
                require(archive.namelist().count(path) == 1 and archive.getinfo(path).file_size == len(expected)
                        and archive.read(path) == expected, f"Factory installer has different {filename}")
    except (KeyError, zipfile.BadZipFile) as error:
        raise ValueError("Factory installer is missing its bundled release configuration") from error


def installer_recovery_config(binary):
    """Read the signed installer configuration used by recovery and first-boot verification."""
    try:
        with zipfile.ZipFile(io.BytesIO(binary)) as archive:
            resume = bundled_file(archive, f"{ASSETS}/{RESUME_CAPSULE}", MAX_RESUME_CAPSULE, "Factory installer")
            key = bundled_file(archive, f"{ASSETS}/release.pub.pem", MAX_DESCRIPTOR, "Factory installer")
            url = bundled_file(archive, f"{ASSETS}/release-url", MAX_DESCRIPTOR, "Factory installer")
    except zipfile.BadZipFile as error:
        raise ValueError("Invalid factory installer archive") from error
    verify_resume_public_key(check_resume_capsule(resume), key, "Factory installer")
    return key, url


def build(output, public_key, release_base, wifi_stack=None, bench_cert=None):
    require(https(release_base) and "?" not in release_base, "Use an HTTPS release directory")
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        package = work / "app/ground_control"
        modules = package / "recovery"
        modules.mkdir(parents=True)
        for module in (*MODULES, "mounted.py", "direct.py", "github_source.py", "download_check.py"):
            shutil.copyfile(ROOT / module, package / module)
        for module in ("assets.py", "install.py", "network.py", "provision.py", "storage.py", "wifi_cache.py", *UI_MODULES):
            shutil.copyfile(ROOT / "recovery" / module, modules / module)
        bundle_bench_tls(package, release_base, bench_cert)
        assets = package / "assets"
        assets.mkdir()
        shutil.copyfile(public_key, assets / "release.pub.pem")
        (assets / "release-url").write_text(release_base.rstrip("/") + "\n")
        if wifi_stack is not None:
            require(0 < wifi_stack.stat().st_size <= MAX_STACK, "Invalid Wi-Fi stack size")
            shutil.copyfile(wifi_stack, assets / ARCHIVE)
            unpack((assets / ARCHIVE).read_bytes(), work / "check-stack")
        build_resume(assets / "resume.pyz", public_key, screen=True)
        build_display(assets, for_agnos=True)
        payload = work / "installer.pyz"
        zipapp.create_archive(work / "app", payload, main="ground_control.mounted:main", compressed=True)
        candidate = work / "installer"
        build_elf(payload, candidate, "cc", "ld", require_root=True)
        binary = candidate.read_bytes()
        verify_installer(binary, public_key, release_base)

        def write(stream):
            stream.write(binary)
            Path(stream.name).chmod(0o755)

        atomic_file(output, write)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--public-key", required=True, type=Path)
    parser.add_argument("--release-base", required=True)
    parser.add_argument("--wifi-stack", type=Path, help="stock AGNOS Wi-Fi archive for independent recovery")
    parser.add_argument("--bench-cert", type=Path, help="self-signed TLS certificate for private bench delivery")
    args = parser.parse_args()
    build(args.output, args.public_key, args.release_base, args.wifi_stack, args.bench_cert)
