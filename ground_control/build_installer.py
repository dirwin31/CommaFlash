"""Build the ARM64 installer accepted by AGNOS factory setup."""

import argparse
import shutil
import subprocess
import tempfile
import zipapp
from pathlib import Path

from .build_bootstrap import build as build_elf
from .build_resume import MODULES, build as build_resume
from .release import https, require

ROOT = Path(__file__).resolve().parent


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
        build_resume(assets / "resume.pyz", public_key, admission)
        if admission is not None:
            shutil.copyfile(admission, assets / "admission")
        flags = subprocess.check_output(["pkg-config", "--cflags", "--libs", "libdrm", "freetype2"], text=True).split()
        subprocess.run(["cc", "-O2", "-Wall", "-Wextra", "-Werror", "-fPIC", "-shared",
                        ROOT / "recovery/screen.c", "-o", assets / "screen.so", *flags], check=True)
        payload = work / "installer.pyz"
        zipapp.create_archive(work / "app", payload, main="ground_control.mounted:main", compressed=True)
        build_elf(payload, output, "cc", "ld", require_root=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--public-key", required=True, type=Path)
    parser.add_argument("--release-base", required=True)
    parser.add_argument("--admission", type=Path)
    args = parser.parse_args()
    build(args.output, args.public_key, args.release_base, args.admission)
