"""Package an ARM64 recovery userspace for the AGNOS boot image."""

import argparse
import gzip
import os
import shutil
import stat
import struct
from pathlib import Path

from ground_control.release import atomic_file, require

INIT = Path(__file__).with_name("init")


def check_busybox(path):
    with path.open("rb") as source:
        elf = source.read(64)
        require(elf[:6] == b"\x7fELF\x02\x01" and len(elf) == 64, "Use an ARM64 static BusyBox executable")
        fields = struct.unpack("<16sHHIQQQIHHHHHH", elf)
        require(fields[2] == 183 and fields[9] >= 56 and fields[10] > 0, "Invalid ARM64 BusyBox ELF headers")
        for index in range(fields[10]):
            source.seek(fields[5] + fields[9] * index)
            require(struct.unpack("<I", source.read(4))[0] not in (2, 3), "BusyBox must be statically linked")


class Newc:
    def __init__(self, target):
        self.target = target
        self.inode = 0

    def entry(self, name, mode=0, size=0):
        self.inode += 1
        encoded = os.fsencode(name) + b"\0"
        fields = (self.inode, mode, 0, 0, 1, 0, size, 0, 0, 0, 0, len(encoded), 0)
        header = b"070701" + "".join(f"{field:08x}" for field in fields).encode() + encoded
        self.target.write(header + b"\0" * (-len(header) % 4))

    def file(self, name, path):
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            data = os.fsencode(path.readlink())
            self.entry(name, mode, len(data))
            self.target.write(data + b"\0" * (-len(data) % 4))
        elif stat.S_ISREG(mode):
            size = path.stat().st_size
            self.entry(name, stat.S_IFREG | (mode & 0o755), size)
            with path.open("rb") as source:
                shutil.copyfileobj(source, self.target)
            self.target.write(b"\0" * (-size % 4))
        else:
            require(stat.S_ISDIR(mode), f"Unsupported recovery entry: {name}")
            self.entry(name, stat.S_IFDIR | 0o755)
            for child in sorted(path.iterdir()):
                self.file(f"{name}/{child.name}", child)


def build(busybox, payload, output, max_bytes, runtime=None):
    check_busybox(busybox)
    require(payload.is_dir() and not payload.is_symlink(), "Recovery payload must be a directory")
    start = payload / "start"
    require(start.is_file() and not start.is_symlink() and os.access(start, os.X_OK),
            "Recovery payload requires an executable start entry point")
    require(max_bytes > 0, "Ramdisk byte limit must be positive")
    reserved = {"init", "bin", "dev", "proc", "sys", "run", "newroot", "recovery"}
    if runtime is not None:
        require(runtime.is_dir() and not runtime.is_symlink(), "Recovery runtime must be a directory")
        require(not any(entry.name in reserved for entry in runtime.iterdir()), "Recovery runtime overlaps the init layout")

    def write(target):
        with gzip.GzipFile(filename="", fileobj=target, mode="wb", mtime=0) as image:
            cpio = Newc(image)
            for directory in ("bin", "dev", "proc", "sys", "run", "newroot"):
                cpio.entry(directory, stat.S_IFDIR | 0o755)
            cpio.file("bin/busybox", busybox)
            cpio.file("init", INIT)
            cpio.file("recovery", payload)
            if runtime is not None:
                for entry in sorted(runtime.iterdir()):
                    cpio.file(entry.name, entry)
            cpio.entry("TRAILER!!!")
        require(target.tell() <= max_bytes, "Recovery ramdisk exceeds its boot image budget")

    atomic_file(output, write)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("busybox", type=Path)
    parser.add_argument("payload", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--max-bytes", type=int, required=True)
    parser.add_argument("--runtime", type=Path)
    arguments = parser.parse_args()
    build(arguments.busybox, arguments.payload, arguments.output, arguments.max_bytes, arguments.runtime)
