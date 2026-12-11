"""Capture inactive-slot read-back and recovery partition preservation evidence."""

import argparse
import json
import os
import re
import subprocess
from contextlib import ExitStack
from pathlib import Path

from . import slots, userdata
from .install import private_stage, trusted_file
from .partitions import (
    InactivePartitions, hardware_model, independent_recovery, mount_devices, partition_digest,
    partition_named, partition_table, validate_extent,
)
from .recovery.provision import PinnedRelease
from .release import Artifact, MAX_DESCRIPTOR, PARTITIONS, digest, require, unique_object
from .transaction import JOURNAL_FILE, Journal, Phase


def candidate_fields(release, installer_sha256):
    require(digest(installer_sha256), "Bench read-back requires a signed factory installer")
    return {
        "revision": release.revision, "descriptor_sha256": release.descriptor_sha256,
        "installer_sha256": installer_sha256, "channel": release.channel, "model": release.model,
    }


def pending_trial(release, journal_path):
    journal = Journal.read(journal_path)
    boot = slots.boot_state()
    require(journal.phase == Phase.TRIAL and release.model == journal.model == hardware_model()
            and release.descriptor_sha256 == journal.descriptor_sha256
            and (boot.running, boot.selected, boot.boot_id) == (journal.original, journal.target, journal.boot_id),
            "Bench read-back requires the scheduled trial on the original boot")
    require(type(journal.transaction_id) is str and re.fullmatch(r"[a-f0-9]{32}", journal.transaction_id),
            "Invalid bench transaction identifier")
    slots.verify_selection(journal.target)
    return journal, boot


def capture_readback(release, installer_sha256, journal_path):
    candidate = candidate_fields(release, installer_sha256)
    journal, boot = pending_trial(release, journal_path)
    layout = InactivePartitions(release.images, journal.target)
    images = {}
    for image in release.images:
        layout.check()
        actual = layout.image_digest(journal.target, image)
        require(actual is not None, f"Could not read the complete signed extent for {image.name}")
        images[image.name] = {"bytes": image.raw_size, "sha256": actual}
    layout.check()
    require(slots.boot_state() == boot and Journal.read(journal_path) == journal,
            "The trial or transaction changed during bench read-back")
    slots.verify_selection(journal.target)
    return {
        "schema": 1, **candidate, "transaction_id": journal.transaction_id,
        "running_slot": journal.original, "inactive_slot": journal.target,
        "images": images,
    }


def protected_layout(original):
    table = partition_table()
    mounts = mount_devices()
    labels = (*(f"{name}_{original}" for name in PARTITIONS), "persist")
    volumes = {label: partition_named(label, table) for label in labels}
    for volume in volumes.values():
        validate_extent(volume, table, mounts)
    return volumes


def capture_preservation(release, installer_sha256, journal_path=None):
    require(independent_recovery() and release.model == hardware_model(),
            "Partition preservation capture requires independent recovery on the selected model")
    candidate = candidate_fields(release, installer_sha256)
    if journal_path is None:
        journal, boot = None, slots.boot_state()
        require(boot.running == boot.selected, "A preservation baseline requires the original slot to be selected")
    else:
        journal, boot = pending_trial(release, journal_path)
    volumes = protected_layout(boot.running)
    with ExitStack() as stack:
        sources = {label: stack.enter_context(os.fdopen(volume.open(os.O_RDONLY | os.O_EXCL), "rb"))
                   for label, volume in volumes.items()}
        require(protected_layout(boot.running) == volumes, "Protected partition layout changed")
        hashes = {}
        for label, volume in volumes.items():
            sha256 = partition_digest(sources[label], volume.size)
            require(sha256 is not None, f"Could not read the complete {label} partition")
            hashes[label] = {"parent": volume.parent.name, "start_bytes": volume.start,
                             "bytes": volume.size, "sha256": sha256}
        require(protected_layout(boot.running) == volumes and slots.boot_state() == boot,
                "Boot state or protected partition layout changed during capture")
        if journal is not None:
            require(pending_trial(release, journal_path) == (journal, boot),
                    "The trial or transaction changed during preservation capture")
    return {"schema": 1, **candidate, "boot_id": boot.boot_id, "running_slot": boot.running,
            "selected_slot": boot.selected, "transaction_id": journal.transaction_id if journal else None,
            "partitions": hashes}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-key", type=Path, required=True, help="trusted Ground Control release public key")
    capture = parser.add_mutually_exclusive_group()
    capture.add_argument("--preservation-baseline", type=Path, metavar="RELEASE_JSON",
                         help="capture protected partitions before installation with the signed release.json and release.sig")
    capture.add_argument("--preservation-trial", action="store_true",
                         help="capture protected partitions after scheduling the trial, before leaving recovery")
    parser.add_argument("--channel", choices=("stable", "testing"), help="channel for the preservation baseline")
    args = parser.parse_args()
    if (args.channel is not None) != (args.preservation_baseline is not None):
        parser.error("--channel is required with --preservation-baseline")
    try:
        model = hardware_model()
        if args.preservation_baseline is not None:
            with args.preservation_baseline.open("rb") as descriptor, \
                 args.preservation_baseline.with_suffix(".sig").open("rb") as signature:
                pinned = PinnedRelease.verify(descriptor.read(MAX_DESCRIPTOR + 1), signature.read(65),
                                              args.public_key, args.channel, model)
            journal = None
        else:
            stage = private_stage(userdata.DATA, create=False)
            channel = trusted_file(stage / "channel", 16).strip().decode()
            pinned = PinnedRelease.read(stage / "pinned-release", args.public_key, channel, model)
            journal = stage / JOURNAL_FILE
        installer = Artifact.parse(json.loads(pinned.descriptor, object_pairs_hook=unique_object)["installer"])
        if args.preservation_baseline is not None or args.preservation_trial:
            result = capture_preservation(pinned.release, installer.sha256, journal)
        else:
            result = capture_readback(pinned.release, installer.sha256, journal)
        print(json.dumps(result, sort_keys=True, indent=2))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
