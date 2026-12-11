"""Build a local recovery candidate from an AGNOS boot image v0."""

import argparse
import gzip
import hashlib
import io
import re
import stat
import struct
import subprocess
import tempfile
from pathlib import Path

from ground_control.build_resume import verify_resume_public_key
from ground_control.install import MAX_RESUME_CAPSULE, RESUME_CAPSULE, check_resume_capsule
from ground_control.release import CHUNK, MAX_DESCRIPTOR, atomic_file, require

HEADER = struct.Struct("<8s10I")
ID_OFFSET = 576
SIGNATURE_BYTES = 2048
RSA_SIGNATURE_BYTES = 256
AGNOS_BOOT_PUBLIC_KEY = Path(__file__).with_name("agnos-boot.pub.pem")
BOOT_PARTITION_BYTES = 64 * 1024**2
# comma's bootloader refuses a larger ramdisk and drops to fastboot.
MAX_RAMDISK_BYTES = 22_020_096
# The bootloader asks the kernel to ignore any ramdisk on every normal boot. Renaming the option the kernel
# listens for keeps the rest of the command line, including the slot suffix, exactly as stock.
SKIP_INITRAMFS = b"\0skip_initramfs\0"
KEEP_INITRAMFS = b"\0skip_initramf_\0"
ABCTL_ENTRY = "usr/sbin/abctl"
MAX_ABCTL_BYTES = 128 * 1024
# StarPilotHQ/agnos-builder 5b193a45, also observed on AGNOS 20.8.3.
ABCTL_SHA256 = "83355e55a04ec221dba2a2cb9d213ab18b9904ddd148601bf8dcced0852fdce0"


def verify_slot_tool(data):
    require(len(data) <= MAX_ABCTL_BYTES and hashlib.sha256(data).hexdigest() == ABCTL_SHA256,
            "Recovery requires the pinned AGNOS slot tool")


def align(size, page_size):
    return (size + page_size - 1) // page_size * page_size


def build(base, expected_sha256, ramdisk, address, signing_key, output, partition_bytes):
    require(0 < partition_bytes <= 128 * 1024**2, "Invalid boot partition budget")
    require(base.stat().st_size <= partition_bytes and 0 < ramdisk.stat().st_size <= partition_bytes,
            "Inputs exceed boot partition budget")
    original = base.read_bytes()
    require(hashlib.sha256(original).hexdigest() == expected_sha256, "Unexpected base boot image digest")
    (magic, kernel_size, kernel_addr, ramdisk_size, _, second_size, _, tags_addr,
     page_size, version, _) = HEADER.unpack_from(original)
    require(magic == b"ANDROID!" and version == 0 and page_size == 4096 and kernel_size > 0
            and ramdisk_size == second_size == 0, "Expected AGNOS boot v0 with an empty ramdisk")
    kernel_end = page_size + align(kernel_size, page_size)
    require(len(original) == kernel_end + SIGNATURE_BYTES, "Unexpected AGNOS boot image length")
    payload = ramdisk.read_bytes()
    require(payload.startswith(b"\x1f\x8b"), "Expected a gzip compressed initramfs")
    require(len(payload) <= MAX_RAMDISK_BYTES, "Recovery ramdisk exceeds the bootloader's size limit")
    require(address % page_size == 0 and kernel_addr + kernel_size <= address
            and tags_addr < address and address + len(payload) <= 2**32, "Invalid ramdisk load address")
    require(kernel_end + align(len(payload), page_size) + SIGNATURE_BYTES <= partition_bytes,
            "Recovery image exceeds boot partition size")

    header = bytearray(original[:page_size])
    struct.pack_into("<II", header, 16, len(payload), address)
    kernel = original[page_size:page_size + kernel_size]
    require(kernel.count(SKIP_INITRAMFS) == 1, "The kernel cannot be told to keep its ramdisk")
    kernel = kernel.replace(SKIP_INITRAMFS, KEEP_INITRAMFS)
    image_id = hashlib.sha1()
    for component in (kernel, payload, b""):
        image_id.update(component)
        image_id.update(struct.pack("<I", len(component)))
    header[ID_OFFSET:ID_OFFSET + 32] = image_id.digest().ljust(32, b"\0")
    padding = b"\0" * (align(len(payload), page_size) - len(payload))
    unsigned = bytes(header) + kernel + original[page_size + kernel_size:kernel_end] + payload + padding

    with tempfile.TemporaryDirectory() as work:
        digest_path = Path(work, "boot.sha256")
        digest_path.write_bytes(hashlib.sha256(unsigned).digest())
        signature = subprocess.check_output(
            ["openssl", "pkeyutl", "-sign", "-in", digest_path, "-inkey", signing_key,
             "-pkeyopt", "digest:sha256", "-pkeyopt", "rsa_padding_mode:pkcs1"],
        )
        require(0 < len(signature) <= SIGNATURE_BYTES, "Invalid AGNOS boot signature size")
    atomic_file(output, lambda target: target.write(unsigned + signature.ljust(SIGNATURE_BYTES, b"\0")))


def boot_layout(source, *, recovery):
    header = source.read(HEADER.size)
    require(len(header) == HEADER.size, "AGNOS boot header is truncated")
    magic, kernel, _, ramdisk, _, second, _, _, page, version, _ = HEADER.unpack(header)
    require(magic == b"ANDROID!" and page == 4096 and version == second == 0 and kernel > 0,
            "Expected an AGNOS boot v0 image")
    require(bool(ramdisk) == recovery, "Unexpected ramdisk in the AGNOS boot image")
    start = page + align(kernel, page)
    unsigned = start + align(ramdisk, page)
    require(source.seek(0, io.SEEK_END) == unsigned + SIGNATURE_BYTES <= BOOT_PARTITION_BYTES,
            "Unexpected AGNOS boot image length")
    return start, ramdisk, unsigned


def verify_boot_signature(boot, *, recovery=True):
    """Verify the complete AGNOS boot payload against the stock boot public key."""
    with boot.open("rb") as source:
        _, _, unsigned = boot_layout(source, recovery=recovery)
        source.seek(unsigned)
        trailer = source.read(SIGNATURE_BYTES)
        require(len(trailer) == SIGNATURE_BYTES and trailer[RSA_SIGNATURE_BYTES:] == bytes(
            SIGNATURE_BYTES - RSA_SIGNATURE_BYTES,
        ), "Invalid AGNOS boot signature padding")
        source.seek(0)
        hasher = hashlib.sha256()
        remaining = unsigned
        while remaining:
            chunk = source.read(min(remaining, CHUNK))
            require(chunk, "AGNOS boot payload is truncated")
            hasher.update(chunk)
            remaining -= len(chunk)
    with tempfile.TemporaryDirectory() as work:
        signature = Path(work, "boot.sig")
        signature.write_bytes(trailer[:RSA_SIGNATURE_BYTES])
        result = subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", AGNOS_BOOT_PUBLIC_KEY, "-sigfile", signature,
             "-pkeyopt", "digest:sha256", "-pkeyopt", "rsa_padding_mode:pkcs1"],
            input=hasher.digest(), capture_output=True, timeout=10, check=False,
        )
    require(result.returncode == 0, "AGNOS boot signature verification failed")


def verify_recovery_tools(boot, public_key, release_url):
    """Inspect the canonical initramfs without installing or executing its files."""
    with boot.open("rb") as source:
        start, ramdisk, _ = boot_layout(source, recovery=True)
        source.seek(start)
        payload = source.read(ramdisk)

    slot_tool = ABCTL_ENTRY.encode()
    resume = f"recovery/{RESUME_CAPSULE}".encode()
    key, url = b"recovery/release.pub.pem", b"recovery/release-url"
    limits = {slot_tool: MAX_ABCTL_BYTES, resume: MAX_RESUME_CAPSULE,
              key: MAX_DESCRIPTOR, url: MAX_DESCRIPTOR}
    parents = (b"usr", b"usr/sbin", b"recovery")
    members = {}
    bodies = {}
    with gzip.GzipFile(fileobj=io.BytesIO(payload)) as archive:
        while True:
            header = archive.read(110)
            require(re.fullmatch(rb"070701[0-9a-fA-F]{104}", header), "Invalid recovery newc header")
            fields = [int(header[index:index + 8], 16) for index in range(6, 110, 8)]
            mode, uid, links, size, name_size = (fields[index] for index in (1, 2, 4, 6, 11))
            require(1 <= name_size <= 4096, "Invalid recovery archive path length")
            padded_name = align(110 + name_size, 4) - 110
            encoded = archive.read(padded_name)
            require(len(encoded) == padded_name and encoded[name_size - 1] == 0, "Invalid recovery archive path")
            name = encoded[:name_size - 1]
            if name == b"TRAILER!!!":
                require(size == 0 and not archive.read(1), "Unexpected data after the recovery archive")
                break
            require(b"\0" not in name and not {b"", b".", b".."} & set(name.split(b"/")),
                    "Noncanonical recovery archive path")
            if name in limits or name in parents:
                require(name not in members, "Duplicate recovery tool or parent directory")
                members[name] = mode, uid, links, size
            end = archive.tell() + align(size, 4)
            if name in limits and size <= limits[name]:
                bodies[name] = archive.read(size)
                require(len(bodies[name]) == size, "Truncated recovery archive member")
            require(archive.seek(end) == end, "Truncated recovery archive member")
    mode, uid, links, size = members.get(slot_tool, (0, -1, 0, 0))
    require(stat.S_ISREG(mode) and uid == 0 and links == 1 and 0 < size <= limits[slot_tool]
            and mode & 0o100 and not mode & 0o022,
            f"Recovery ramdisk needs a root-owned executable /{ABCTL_ENTRY}")
    for name in parents:
        mode, uid, _, _ = members.get(name, (0, -1, 0, 0))
        require(stat.S_ISDIR(mode) and uid == 0 and mode & 0o100 and not mode & 0o022,
                f"Unsafe recovery tool directory /{name.decode()}")
    verify_slot_tool(bodies[slot_tool])
    for name in (resume, key, url):
        mode, uid, links, size = members.get(name, (0, -1, 0, 0))
        require(stat.S_ISREG(mode) and uid == 0 and links == 1 and 0 < size <= limits[name]
                and mode & 0o400 and not mode & 0o022, f"Recovery ramdisk needs a root-owned /{name.decode()}")
    require(bodies[key] == public_key, "Recovery and the signed factory installer have different release public keys")
    require(bodies[url] == release_url, "Recovery and the signed factory installer have different release endpoints")
    verify_resume_public_key(check_resume_capsule(bodies[resume]), public_key, "Recovery")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("ramdisk", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--base-sha256", required=True)
    parser.add_argument("--ramdisk-address", type=lambda value: int(value, 0), required=True)
    parser.add_argument("--boot-signing-key", required=True, type=Path)
    parser.add_argument("--partition-bytes", type=int, required=True)
    arguments = parser.parse_args()
    build(arguments.base, arguments.base_sha256, arguments.ramdisk, arguments.ramdisk_address,
          arguments.boot_signing_key, arguments.output, arguments.partition_bytes)
