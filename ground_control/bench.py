"""Validate a read-only partition layout against a signed release candidate."""

import hashlib
import json
import os
import re
from pathlib import Path

from .partitions import Partition, partition_named, validate_target
from .release import MODELS, PARTITIONS, digest, require, unique_object

LAYOUT_HEADER = ["ground-control-layout", "1"]
MAX_LAYOUT = 64 * 1024
BLOCK_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
DEVICE = re.compile(r"(0|[1-9][0-9]{0,3}):(0|[1-9][0-9]{0,6})")
SECTORS = re.compile(r"[1-9][0-9]{0,14}")
SLOT_LABELS = {f"{name}_{slot}" for name in PARTITIONS for slot in ("a", "b")}


def observed_partition(fields):
    require(len(fields) == 7, "Invalid partition layout row")
    _, node, parent, device, start, size, label = fields
    match = DEVICE.fullmatch(device)
    require(BLOCK_NAME.fullmatch(node) and BLOCK_NAME.fullmatch(parent) and node != parent
            and match and SECTORS.fullmatch(start) and SECTORS.fullmatch(size)
            and (not label or label in SLOT_LABELS), "Invalid partition layout row")
    major, minor = map(int, match.groups())
    require(major <= 4095 and minor <= 1048575, "Invalid Linux device number")
    return Partition(Path("/dev", node), os.makedev(major, minor), Path("/sys/class/block", parent),
                     label, int(start) * 512, int(size) * 512)


def read_layout(path):
    with path.open("rb") as stream:
        data = stream.read(MAX_LAYOUT + 1)
    require(len(data) <= MAX_LAYOUT, "Partition layout exceeds its size limit")
    rows = [line.split("\t") for line in data.decode("utf-8").splitlines()]
    require(len(rows) >= 3 and rows[0] == LAYOUT_HEADER, "Invalid partition layout header")
    model, running = rows[1:3]
    require(len(model) == 2 and model[0] == "model" and model[1] in MODELS, "Invalid partition layout model")
    require(running in (["running_slot", "a"], ["running_slot", "b"]), "Invalid partition layout running slot")
    partitions, mounts = [], set()
    for row in rows[3:]:
        if row[0] == "partition":
            partitions.append(observed_partition(row))
        else:
            require(len(row) == 2 and row[0] == "mount" and DEVICE.fullmatch(row[1]), "Invalid mount device row")
            mounts.add(row[1])
    require(len({item.path for item in partitions}) == len({item.device for item in partitions}) == len(partitions),
            "Partition layout contains duplicate devices")
    return model[1], running[1], partitions, mounts, hashlib.sha256(data).hexdigest()


def qualification_layout(publication, path):
    """Return candidate-bound bench evidence for both slot sizes and the inactive mount state."""
    require(digest(publication.pointer.get("installer_sha256")), "A hardware layout report requires a signed installer")
    model, running, partitions, mounts, layout_sha256 = read_layout(path)
    release = publication.variants[model]
    report = {}
    for slot in ("a", "b"):
        images = {}
        for image in release.images:
            target = partition_named(f"{image.name}_{slot}", partitions)
            validate_target(target, image, partitions, mounts if slot != running else set())
            images[image.name] = {
                "parent": target.parent.name, "start_bytes": target.start, "partition_bytes": target.size,
                "image_bytes": image.raw_size, "image_sha256": image.raw_sha256,
            }
        report[slot] = images
    return {**publication.pointer, "channel": release.channel, "model": model, "running_slot": running,
            "inactive_slot": "b" if running == "a" else "a", "layout_sha256": layout_sha256, "partitions": report}


def qualification_readback(publication, path):
    """Compare every captured extent with the selected signed release variant."""
    with path.open("rb") as stream:
        data = stream.read(MAX_LAYOUT + 1)
    require(len(data) <= MAX_LAYOUT, "Bench read-back exceeds its size limit")
    capture = json.loads(data, object_pairs_hook=unique_object)
    required = set(publication.pointer) | {
        "schema", "channel", "model", "transaction_id", "running_slot", "inactive_slot", "images",
    }
    require(type(capture) is dict and set(capture) == required and type(capture["schema"]) is int
            and capture["schema"] == 1, "Invalid bench read-back report")
    require(digest(publication.pointer.get("installer_sha256"))
            and all(capture[key] == value for key, value in publication.pointer.items()),
            "Bench read-back must match the exact signed release and installer")
    model = capture["model"]
    require(type(model) is str and model in publication.variants, "Invalid bench read-back model")
    release = publication.variants[model]
    require(capture["channel"] == release.channel, "Bench read-back channel mismatch")
    require((capture["running_slot"], capture["inactive_slot"]) in (("a", "b"), ("b", "a")),
            "Bench read-back requires an inactive target slot")
    require(type(capture["transaction_id"]) is str and re.fullmatch(r"[a-f0-9]{32}", capture["transaction_id"]),
            "Invalid bench transaction identifier")
    images = capture["images"]
    require(type(images) is dict and set(images) == set(PARTITIONS), "Bench read-back must cover all signed partitions")
    for image in release.images:
        match = images[image.name]
        require(type(match) is dict and set(match) == {"bytes", "sha256"} and type(match["bytes"]) is int
                and match["bytes"] == image.raw_size and match["sha256"] == image.raw_sha256,
                f"Bench read-back differs from the signed {image.name} image")
    return {**capture, "readback_sha256": hashlib.sha256(data).hexdigest()}
