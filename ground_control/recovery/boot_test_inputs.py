"""Assemble boot lab inputs with an ephemeral test-only trust key."""

import argparse
import json
import lzma
import subprocess
import tempfile
from pathlib import Path

from ground_control.release import MODELS, PARTITIONS
from ground_control.test_release import artifact, sha

from .runtime import assemble


def image(raw):
    return {
        **artifact(lzma.compress(raw)), "sparse": False, "raw_size": len(raw),
        "raw_sha256": sha(raw), "decoded_sha256": sha(raw),
    }


def build(output):
    descriptor = {
        "schema": 1, "minimum_installer": 2, "channel": "stable",
        "revision": "1" * 40, "agnos_version": "1.2", "recovery": True,
        "checkout": {**artifact(b"boot lab checkout"), "expanded_size": 4096, "entries": 1},
        "images": {
            family: {name: image(f"{family}/{name}".encode()) for name in PARTITIONS}
            for family in sorted(set(MODELS.values()))
        },
    }
    with tempfile.TemporaryDirectory(prefix="ground-control-boot-key-") as scratch:
        private, public = Path(scratch) / "private.pem", Path(scratch) / "public.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", private], check=True)
        subprocess.run(["openssl", "pkey", "-in", private, "-pubout", "-out", public], check=True)
        assemble(output / "bundle", public, "https://example.org/boot-fixture", 1767225600)
        release = output / "release"
        release.mkdir()
        manifest = release / "release.json"
        manifest.write_text(json.dumps(descriptor))
        subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", private,
                        "-in", manifest, "-out", release / "release.sig"], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)
