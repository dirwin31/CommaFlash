"""Capture read-only hashes of the pending trial slot before its first boot."""

import argparse
import json
import re
import subprocess
from pathlib import Path

from . import slots, userdata
from .install import private_stage, trusted_file
from .partitions import InactivePartitions, hardware_model
from .recovery.provision import PinnedRelease
from .release import Artifact, digest, require, unique_object
from .transaction import JOURNAL_FILE, Journal, Phase


def capture_readback(release, installer_sha256, journal_path):
    require(digest(installer_sha256), "Bench read-back requires a signed factory installer")
    journal = Journal.read(journal_path)
    boot = slots.boot_state()
    require(journal.phase == Phase.TRIAL and release.model == journal.model == hardware_model()
            and release.descriptor_sha256 == journal.descriptor_sha256
            and (boot.running, boot.selected, boot.boot_id) == (journal.original, journal.target, journal.boot_id),
            "Bench read-back requires the scheduled trial on the original boot")
    require(type(journal.transaction_id) is str and re.fullmatch(r"[a-f0-9]{32}", journal.transaction_id),
            "Invalid bench transaction identifier")
    slots.verify_selection(journal.target)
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
        "schema": 1, "revision": release.revision, "descriptor_sha256": release.descriptor_sha256,
        "installer_sha256": installer_sha256, "channel": release.channel, "model": release.model,
        "transaction_id": journal.transaction_id, "running_slot": journal.original, "inactive_slot": journal.target,
        "images": images,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-key", type=Path, required=True, help="trusted Ground Control release public key")
    args = parser.parse_args()
    try:
        stage = private_stage(userdata.DATA, create=False)
        channel = trusted_file(stage / "channel", 16).strip().decode()
        pinned = PinnedRelease.read(stage / "pinned-release", args.public_key, channel, hardware_model())
        installer = Artifact.parse(json.loads(pinned.descriptor, object_pairs_hook=unique_object)["installer"])
        result = capture_readback(pinned.release, installer.sha256, stage / JOURNAL_FILE)
        print(json.dumps(result, sort_keys=True, indent=2))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
