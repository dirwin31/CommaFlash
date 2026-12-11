"""Build the ARM64 installer accepted by AGNOS factory setup."""

import argparse
import io
import shutil
import subprocess
import tempfile
import zipapp
import zipfile
from pathlib import Path

from .build_bootstrap import build as build_elf
from .build_resume import MODULES, build as build_resume
from .install import MAX_RESUME_CAPSULE, RESUME_CAPSULE, capsule_admission
from .release import CHUNK, atomic_file, https, require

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


def installer_admission(binary):
    """Verify that the signed installer and its resume worker carry the same provider."""
    try:
        with zipfile.ZipFile(io.BytesIO(binary)) as archive:
            names = archive.namelist()
            payload = []
            for name in ("admission", RESUME_CAPSULE):
                member = f"{ASSETS}/{name}"
                require(names.count(member) == 1, f"Factory installer needs exactly one bundled {name}")
                info = archive.getinfo(member)
                require(0 < info.file_size <= MAX_RESUME_CAPSULE
                        and info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        and not info.flag_bits & 1, f"Invalid factory installer {name}")
                payload.append(archive.read(info))
    except zipfile.BadZipFile as error:
        raise ValueError("Invalid factory installer archive") from error
    helper, resume = payload
    require(capsule_admission(resume) == helper, "Factory installer and its resume worker have different admission providers")
    return helper


def build(output, public_key, release_base, admission=None):
    require(https(release_base) and "?" not in release_base, "Use an HTTPS release directory")
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        package = work / "app/ground_control"
        modules = package / "recovery"
        modules.mkdir(parents=True)
        for module in (*MODULES, "mounted.py"):
            shutil.copyfile(ROOT / module, package / module)
        for module in ("install.py", "network.py", "provision.py", "storage.py", "ui.py"):
            shutil.copyfile(ROOT / "recovery" / module, modules / module)
        assets = package / "assets"
        assets.mkdir()
        shutil.copyfile(public_key, assets / "release.pub.pem")
        (assets / "release-url").write_text(release_base.rstrip("/") + "\n")
        for asset in ("sora.ttf", "Sora-LICENSE.txt"):
            shutil.copyfile(ROOT.parent / "assets" / asset, assets / asset)
        if admission is not None:
            shutil.copyfile(admission, assets / "admission")
            admission = assets / "admission"
        build_resume(assets / "resume.pyz", public_key, admission)
        flags = subprocess.check_output(["pkg-config", "--cflags", "--libs", "libdrm", "freetype2"], text=True).split()
        subprocess.run(["cc", "-O2", "-Wall", "-Wextra", "-Werror", "-fPIC", "-shared",
                        ROOT / "recovery/screen.c", "-o", assets / "screen.so", *flags], check=True)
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
    parser.add_argument("--admission", type=Path)
    args = parser.parse_args()
    build(args.output, args.public_key, args.release_base, args.admission)
