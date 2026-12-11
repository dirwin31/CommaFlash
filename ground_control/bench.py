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


def qualification_preservation(publication, baseline_path, trial_path):
    """Verify preservation evidence from before and after a same-boot recovery install."""
    require(publication.recovery and digest(publication.pointer.get("installer_sha256")),
            "Partition preservation requires a signed recovery candidate and factory installer")
    fields = set(publication.pointer) | {
        "schema", "channel", "model", "boot_id", "running_slot", "selected_slot", "transaction_id", "partitions",
    }
    captures = []
    file_hashes = []
    for path in (baseline_path, trial_path):
        with path.open("rb") as source:
            raw = source.read(MAX_LAYOUT + 1)
        require(len(raw) <= MAX_LAYOUT, "Partition preservation capture exceeds its size limit")
        capture = json.loads(raw, object_pairs_hook=unique_object)
        require(type(capture) is dict and capture.keys() == fields and type(capture["schema"]) is int
                and capture["schema"] == 1, "Invalid partition preservation capture")
        require(all(capture[key] == value for key, value in publication.pointer.items()),
                "Partition preservation must match the exact signed release and installer")
        model = capture["model"]
        require(type(model) is str and model in publication.variants
                and capture["channel"] == publication.variants[model].channel,
                "Invalid partition preservation model or channel")
        require(type(capture["boot_id"]) is str and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}",
                                                               capture["boot_id"]),
                "Invalid partition preservation boot identifier")
        captures.append(capture)
        file_hashes.append(hashlib.sha256(raw).hexdigest())
    before, after = captures
    running = before["running_slot"]
    require(running in ("a", "b") and after["running_slot"] == running and before["selected_slot"] == running
            and after["selected_slot"] == ("b" if running == "a" else "a"),
            "Partition preservation requires a baseline and a scheduled inactive trial")
    require(before["boot_id"] == after["boot_id"] and before["model"] == after["model"],
            "Partition preservation captures must come from the same recovery boot and model")
    transaction_id = after["transaction_id"]
    require(before["transaction_id"] is None and type(transaction_id) is str
            and re.fullmatch(r"[a-f0-9]{32}", transaction_id), "Invalid partition preservation transaction")
    labels = (*(f"{name}_{running}" for name in PARTITIONS), "persist")
    for capture in captures:
        volumes = capture["partitions"]
        require(type(volumes) is dict and volumes.keys() == set(labels),
                "Partition preservation must cover the entire original slot and persist")
        for label in labels:
            volume = volumes[label]
            require(type(volume) is dict and volume.keys() == {"parent", "start_bytes", "bytes", "sha256"}
                    and type(volume["parent"]) is str and BLOCK_NAME.fullmatch(volume["parent"])
                    and all(type(volume[key]) is int and 0 < volume[key] < 2**63 and volume[key] % 512 == 0
                            for key in ("start_bytes", "bytes")) and digest(volume["sha256"]),
                    f"Invalid geometry or digest for {label}")
    for label in labels:
        require(before["partitions"][label] == after["partitions"][label],
                f"Protected partition {label} changed during installation")
    return {**after, "baseline_sha256": file_hashes[0], "trial_capture_sha256": file_hashes[1]}
