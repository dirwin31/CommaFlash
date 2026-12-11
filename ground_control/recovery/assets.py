"""Assemble what the screens need beside their Python modules."""

import shutil
import subprocess

from pathlib import Path

from . import art

RECOVERY = Path(__file__).resolve().parent
PROJECT = RECOVERY.parent
UI_MODULES = ("art.py", "big.py", "cancel.py", "display.py", "look.py", "mici.py", "ui.py")
FONTS = ("Inter-Regular.ttf", "Inter-Medium.ttf", "Inter-SemiBold.ttf", "Inter-Bold.ttf")


def compile_screen(output, source=RECOVERY / "screen.c"):
    flags = subprocess.check_output(["pkg-config", "--cflags", "--libs", "libdrm", "freetype2"], text=True).split()
    subprocess.run(["cc", "-O2", "-Wall", "-Wextra", "-Werror", "-fPIC", "-shared", source, "-o", output,
                    *flags, "-lm"], check=True)


def copy_art(destination):
    """Fonts, art and their licenses in one flat directory."""
    for name in (*FONTS, "Inter-LICENSE.txt"):
        shutil.copyfile(PROJECT / "fonts" / name, destination / name)
    shutil.copyfile(PROJECT / "art/LICENSE", destination / "openpilot-LICENSE.txt")
    art.pack(PROJECT / "art", destination)


def extract(package, destination):
    """Copy a zipapp's flat asset directory to where ctypes and FreeType can open the files."""
    for resource in package.iterdir():
        with resource.open("rb") as source, (destination / resource.name).open("wb") as target:
            shutil.copyfileobj(source, target)


def build_display(destination):
    compile_screen(destination / "screen.so")
    copy_art(destination)
