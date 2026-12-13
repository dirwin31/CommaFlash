"""Assemble what the screens need beside their Python modules."""

import shutil
import subprocess

from pathlib import Path

from . import art

RECOVERY = Path(__file__).resolve().parent
PROJECT = RECOVERY.parent
UI_MODULES = ("art.py", "big.py", "cancel.py", "display.py", "look.py", "mici.py", "options.py", "ui.py")
FONTS = ("Inter-Regular.ttf", "Inter-Medium.ttf", "Inter-SemiBold.ttf", "Inter-Bold.ttf")
# AGNOS has libdrm, zlib, bzip2 and Brotli but neither of these. Load them in this order, before screen.so.
LIBRARIES = {"libpng16.so.16": "libpng16-16t64", "libfreetype.so.6": "libfreetype6"}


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


def copy_libraries(destination, *, linked=None):
    """Carry the libraries and their licenses for a screen that runs on AGNOS."""
    for name, package in LIBRARIES.items():
        if linked is None:
            found = Path(subprocess.check_output(["cc", f"-print-file-name={name}"], text=True).strip())
            shutil.copyfile(found, destination / name)
        else:
            (destination / name).symlink_to(linked[name])
        shutil.copyfile(Path("/usr/share/doc") / package / "copyright", destination / f"{package}-LICENSE.txt")


def build_display(destination, for_agnos=False):
    compile_screen(destination / "screen.so")
    copy_art(destination)
    if for_agnos:
        copy_libraries(destination)
