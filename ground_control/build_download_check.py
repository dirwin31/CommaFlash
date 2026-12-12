"""Package a standalone unprivileged AGNOS download checker for ARM64."""

import argparse
import shutil
import tempfile
import zipapp
from pathlib import Path

from .build_bootstrap import build as build_elf


def build(output):
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        package = work / "app/ground_control"
        package.mkdir(parents=True)
        for name in ("__init__.py", "release.py", "download_check.py"):
            shutil.copyfile(Path(__file__).with_name(name), package / name)
        payload = work / "check.pyz"
        zipapp.create_archive(work / "app", payload, main="ground_control.download_check:main", compressed=True)
        build_elf(payload, output, "cc", "ld")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)
