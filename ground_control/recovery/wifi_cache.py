"""Keep signed AGNOS networking files outside both system slots."""

import hashlib
import io
import json
import struct
import tarfile
import zipfile
from pathlib import Path

from ground_control.install import trusted_file
from ground_control.release import CHUNK, MAX_DESCRIPTOR, atomic_file, digest, require
from .provision import PinnedRelease

CHECKOUT_INSTALLER = "openpilot/starpilot/ground-control-installer"
ARCHIVE = "wifi-stack.tar.gz"
ASSET = f"ground_control/assets/{ARCHIVE}"
CACHE_FILE = "ground-control-wifi"
MAX_STACK = 16 * CHUNK
HEADER = struct.Struct(">IB64s")  # Descriptor length, channel index and Ed25519 signature
CHANNELS = ("stable", "testing")
MAX_CACHE = HEADER.size + MAX_DESCRIPTOR + MAX_STACK


def bundled_stack(binary):
    with zipfile.ZipFile(io.BytesIO(binary)) as archive:
        if ASSET not in archive.namelist():
            return None
        require(archive.namelist().count(ASSET) == 1 and 0 < archive.getinfo(ASSET).file_size <= MAX_STACK,
                "Invalid installer Wi-Fi stack")
        return archive.read(ASSET)


def store(cache, checkout, pinned):
    # The checkout contains the exact factory installer for the target release.
    expected = json.loads(pinned.descriptor).get("wifi_stack_sha256")
    if expected is None:
        return
    require(digest(expected), "Invalid signed Wi-Fi stack hash")
    path = checkout / CHECKOUT_INSTALLER
    require(path.resolve(strict=True).is_relative_to(checkout.resolve(strict=True)), "Invalid installer path")
    try:
        stack = bundled_stack(trusted_file(path, 32 * CHUNK))
    except zipfile.BadZipFile as error:
        raise ValueError("Invalid Wi-Fi installer archive") from error
    require(stack and hashlib.sha256(stack).hexdigest() == expected, "Installer Wi-Fi stack differs from release")
    header = HEADER.pack(len(pinned.descriptor), CHANNELS.index(pinned.release.channel), pinned.signature)
    data = header + pinned.descriptor + stack
    target = cache / CACHE_FILE
    atomic_file(target, lambda out: out.write(data))
    require(trusted_file(target, MAX_CACHE) == data, "Recovery Wi-Fi cache read-back failed")


def load(cache, key, model):
    data = trusted_file(cache / CACHE_FILE, MAX_CACHE)
    require(len(data) >= HEADER.size, "Incomplete Wi-Fi cache header")
    size, channel, signature = HEADER.unpack_from(data)
    end = HEADER.size + size
    require(0 < size <= MAX_DESCRIPTOR and 0 < len(data) - end <= MAX_STACK, "Invalid Wi-Fi cache size")
    descriptor, stack = data[HEADER.size:end], data[end:]
    require(channel < len(CHANNELS), "Invalid cached channel")
    PinnedRelease.verify(descriptor, signature, key, CHANNELS[channel], model)
    require(hashlib.sha256(stack).hexdigest() == json.loads(descriptor).get("wifi_stack_sha256"),
            "Recovery Wi-Fi cache digest mismatch")
    return stack


def unpack(data, destination):
    """Only unpack a verified archive into a new, private directory. Create links last."""
    destination.mkdir(mode=0o700)
    links = []
    total = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for index, member in enumerate(archive):
            path = Path(member.name)
            total += member.size
            require(index < 8192 and total <= 48 * CHUNK and path.parts and not path.is_absolute()
                    and ".." not in path.parts, "Invalid recovery Wi-Fi archive")
            target = destination / path
            if member.issym():
                links.append((target, member.linkname))
            elif member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                require(member.isfile(), "Unexpected Wi-Fi archive entry")
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as source, target.open("xb") as out:
                    out.write(source.read())
                target.chmod(member.mode & 0o755)
    for target, link in links:
        target.symlink_to(link)
    require((destination / "usr/comma/wifi.sh").is_file(), "Wi-Fi startup script is missing")
