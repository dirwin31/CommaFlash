"""Read AGNOS slot flags and verify changes made by the native abctl tool."""

import fcntl
import os
import struct
import subprocess
import zlib
from pathlib import Path

from .partitions import BLKGETSIZE64, running_slot
from .release import require
from .transaction import BootState

BOOT_DISK = Path("/dev/sde")
UFS_BOOT_LUN = Path("/dev/sdb")
PRIORITY = 3 << 48
ACTIVE = 1 << 50
RETRIES = 7 << 51
SUCCESS = 1 << 54
UNBOOTABLE = 1 << 55


def boot_flags(fd, sector_size, header_lba):
    header = bytearray(os.pread(fd, sector_size, header_lba * sector_size))
    require(len(header) == sector_size and header[:8] == b"EFI PART", "Missing boot GPT header")
    revision, header_size, crc = struct.unpack_from("<III", header, 8)
    require(revision == 0x00010000 and 92 <= header_size <= sector_size, "Unsupported boot GPT header")
    struct.pack_into("<I", header, 16, 0)
    require(zlib.crc32(header[:header_size]) == crc, "Boot GPT header checksum mismatch")
    location, count, size, entries_crc = struct.unpack_from("<QIII", header, 72)
    require(location >= 2 and 128 <= size <= 4096 and size % 128 == 0 and 1 <= count <= 4096,
            "Invalid boot GPT entries")
    entries = os.pread(fd, count * size, location * sector_size)
    require(len(entries) == count * size and zlib.crc32(entries) == entries_crc, "Boot GPT entry checksum mismatch")
    flags = {}
    for offset in range(0, len(entries), size):
        if entries[offset:offset + 16] == bytes(16):
            continue
        name = entries[offset + 56:offset + 128].decode("utf-16le").split("\0", 1)[0]
        if name in ("boot_a", "boot_b"):
            require(name[-1] not in flags, "Duplicate boot partition")
            flags[name[-1]] = struct.unpack_from("<Q", entries, offset + 48)[0]
    require(set(flags) == {"a", "b"}, "Missing boot partition flags")
    return flags


def read_flags():
    with BOOT_DISK.open("rb", buffering=0) as disk:
        fd = disk.fileno()
        sector, = struct.unpack("=I", fcntl.ioctl(fd, 0x1268, bytes(4)))
        size, = struct.unpack("=Q", fcntl.ioctl(fd, BLKGETSIZE64, bytes(8)))
        require(sector in (512, 4096) and size % sector == 0 and size > 34 * sector, "Invalid boot disk geometry")
        primary = boot_flags(fd, sector, 1)
        backup = boot_flags(fd, sector, size // sector - 1)
    return primary, backup


def selected_slot():
    # AGNOS UFS_IOCTL_QUERY. QUERY_ATTR_READ (3), BOOT_LUN_EN (0), data size 4.
    query = bytearray(struct.pack("<IBxHI", 3, 0, 4, 0))
    with UFS_BOOT_LUN.open("rb", buffering=0) as device:
        fcntl.ioctl(device.fileno(), 0x5388, query, True)
    value, = struct.unpack_from("<I", query, 8)
    require(value in (1, 2), "Invalid UFS boot LUN")
    return "ab"[value - 1]


def boot_state():
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    return BootState(running_slot(), selected_slot(), boot_id)


def abctl(command, slot=None):
    args = ["/usr/sbin/abctl", command]
    if slot is not None:
        require(slot in ("a", "b"), "Invalid slot")
        args.append(str("ab".index(slot)))
    return subprocess.run(args, capture_output=True, text=True, timeout=30, check=True)


def make_unbootable(target, guard):
    require(target != running_slot() and target != selected_slot(), "Cannot disable the running or selected slot")
    guard()
    abctl("--set_unbootable", target)
    verify_unbootable(target)


def verify_unbootable(target):
    require(all(flags[target] & UNBOOTABLE and not flags[target] & (PRIORITY | ACTIVE | RETRIES | SUCCESS)
                for flags in read_flags()), "Inactive slot was not disabled")


def verify_activation_retry(target):
    """Require valid GPT copies showing the disabled slot or an unconsumed activation."""
    mask = PRIORITY | ACTIVE | RETRIES | SUCCESS | UNBOOTABLE
    require(all((flags[target] & mask) in (UNBOOTABLE, PRIORITY | ACTIVE | RETRIES) for flags in read_flags()),
            "Inactive slot flags differ from the activation request. Use USB recovery.")


def select(target, guard):
    require(target != running_slot(), "Cannot start a new trial on the running slot")
    guard()
    abctl("--set_active", target)
    verify_selection(target)


def verify_selection(target):
    require(selected_slot() == target and all(
        flags[target] & ACTIVE and flags[target] & RETRIES and not flags[target] & (SUCCESS | UNBOOTABLE)
        for flags in read_flags()), "Inactive slot activation could not be verified")


def mark_successful(target):
    require(running_slot() == selected_slot() == target, "Target trial is not running")
    abctl("--set_success")
    require(successful(target), "Could not verify slot success")


def successful(target):
    return all(flags[target] & SUCCESS and not flags[target] & UNBOOTABLE for flags in read_flags())
