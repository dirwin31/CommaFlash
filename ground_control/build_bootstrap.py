"""Wrap a self-contained Python zipapp in AGNOS setup's required ARM64 ELF."""

import argparse
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

from .release import atomic_file, require


def build(payload, output, cc, ld, require_root=False):
    with zipfile.ZipFile(payload) as archive:
        require("__main__.py" in archive.namelist(), "Python payload is missing an entry point")
    source = Path(__file__).with_name("bootstrap.c").resolve()
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        shutil.copyfile(payload, work / "payload.pyz")
        subprocess.run([ld, "-r", "-b", "binary", "-o", "payload.o", "payload.pyz"], cwd=work, check=True)
        privilege = ["-DGC_REQUIRE_ROOT"] if require_root else []
        subprocess.run([cc, "-O2", "-Wall", "-Wextra", "-Werror", "-Wl,-z,noexecstack", "-o", "installer",
                        *privilege, source, "payload.o"], cwd=work, check=True)
        with (work / "installer").open("rb") as installer:
            header = installer.read(20)
            require(header[:6] == b"\x7fELF\x02\x01" and int.from_bytes(header[18:20], "little") == 183,
                    "Build with an ARM64 Linux compiler and linker")
            installer.seek(0)

            def write(target):
                shutil.copyfileobj(installer, target)
                Path(target.name).chmod(0o755)

            atomic_file(output, write)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--cc", default="cc")
    parser.add_argument("--ld", default="ld")
    parser.add_argument("--require-root", action="store_true")
    arguments = parser.parse_args()
    build(arguments.payload, arguments.output, arguments.cc, arguments.ld, arguments.require_root)
