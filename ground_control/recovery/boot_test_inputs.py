"""Assemble boot lab inputs with an ephemeral test-only trust key."""

import argparse
import json
import lzma
import random
import subprocess
import tempfile
from pathlib import Path

from ground_control.release import CHUNK, MODELS, PARTITIONS, git, tree_budget
from ground_control.test_release import sha

from .runtime import assemble


def artifact(directory, data):
    digest = sha(data)
    (directory / digest).write_bytes(data)
    return {"urls": [f"https://127.0.0.1:18443/{digest}"], "size": len(data), "sha256": digest}


def image(directory, raw, mirror):
    compressed = artifact(directory, lzma.compress(raw))
    if mirror:
        compressed["urls"].insert(0, compressed["urls"][0] + "?mirror=primary")
    return {
        **compressed, "sparse": False, "raw_size": len(raw),
        "raw_sha256": sha(raw), "decoded_sha256": sha(raw),
    }


def checkout(source, assets):
    source.mkdir()
    git(source, "init", "-q", "--template=")
    launcher = source / "launch_openpilot.sh"
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o755)
    (source / "fixture-data").write_bytes(random.Random(1).randbytes(2 * CHUNK))
    git(source, "add", launcher.name, "fixture-data")
    git(source, "-c", "user.name=Boot Test", "-c", "user.email=boot-test@example.org", "commit", "-qm", "Boot fixture")
    revision = git(source, "rev-parse", "HEAD").strip().decode()
    pack = subprocess.check_output(["git", "-C", source, "pack-objects", "--revs", "--stdout"],
                                   input=f"{revision}\n".encode())
    size, entries = tree_budget(source, revision)
    return revision, {**artifact(assets, pack), "expanded_size": size, "entries": entries}


def build(output):
    with tempfile.TemporaryDirectory(prefix="ground-control-boot-key-") as scratch:
        private, public = Path(scratch) / "private.pem", Path(scratch) / "public.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", private], check=True)
        subprocess.run(["openssl", "pkey", "-in", private, "-pubout", "-out", public], check=True)
        assemble(output / "bundle", public, "https://example.org/boot-fixture", 1767225600)
        release = output / "release"
        https = release / "https-fixture"
        assets = https / "assets"
        assets.mkdir(parents=True)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                        "-noenc", "-days", "7", "-subj", "/CN=Ground Control Boot Fixture",
                        "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", https / "server.key", "-out", https / "server.pem"],
                       check=True, capture_output=True)
        revision, checkout_artifact = checkout(Path(scratch) / "source", assets)
        large_image = random.Random(0).randbytes(2 * CHUNK)
        descriptor = {
            "schema": 1, "minimum_installer": 2, "channel": "stable",
            "revision": revision, "agnos_version": "1.2", "recovery": True,
            "checkout": checkout_artifact,
            "images": {
                family: {name: image(assets, (large_image if name == "xbl_config" else b"")
                                     + f"{family}/{name}".encode(), mirror=name == "xbl")
                         for name in PARTITIONS}
                for family in sorted(set(MODELS.values()))
            },
        }
        manifest = release / "release.json"
        manifest.write_text(json.dumps(descriptor))
        subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", private,
                        "-in", manifest, "-out", release / "release.sig"], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)
