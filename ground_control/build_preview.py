"""Build the ARM64 screen preview: the real installer UI with made-up data."""

import argparse
import shutil
import tempfile
import zipapp
from pathlib import Path

from .build_bootstrap import build as build_elf
from .recovery.assets import UI_MODULES, build_display

ROOT = Path(__file__).resolve().parent
# Everything the preview carries. No module here downloads, writes a partition or touches userdata.
PACKAGE = ("__init__.py", "release.py")
MODULES = ("assets.py", "network.py", "preview.py", *UI_MODULES)


def build(output):
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        package = work / "app/ground_control"
        modules = package / "recovery"
        modules.mkdir(parents=True)
        for name in PACKAGE:
            shutil.copyfile(ROOT / name, package / name)
        for name in MODULES:
            shutil.copyfile(ROOT / "recovery" / name, modules / name)
        assets = package / "assets"
        assets.mkdir()
        build_display(assets, for_agnos=True)
        payload = work / "preview.pyz"
        zipapp.create_archive(work / "app", payload, main="ground_control.recovery.preview:main", compressed=True)
        build_elf(payload, output, "cc", "ld", require_root=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)
