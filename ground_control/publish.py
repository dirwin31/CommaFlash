"""Build the signed Ground Control descriptor from a pinned StarPilot release."""

import argparse
import hashlib
import json
import lzma
import re
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from .release import (
    CHUNK, MAX_ARTIFACT, PARTITIONS, HTTPSRedirect, Image, atomic_file,
    expand_image, git, https, require, tree_budget, verify_descriptor,
)

HARDWARE = "openpilot/common/hardware/comma"


def image_descriptor(name, entry, directory):
    urls = [entry["url"], *entry.get("fallback_urls", [])]
    urls = [url.replace("https://www.dropbox.com/", "https://dl.dropboxusercontent.com/", 1)
            if url.startswith("https://www.dropbox.com/") else url for url in urls]
    require(entry["has_ab"] is True and all(map(https, urls)), "Unsupported AGNOS source")
    opener = urllib.request.build_opener(HTTPSRedirect())
    archive = directory / "image.xz"
    raw = directory / "image.raw"
    errors = []
    for url in urls:
        try:
            count = 0
            sha = hashlib.sha256()
            with opener.open(url, timeout=30) as source, archive.open("wb") as target:
                while data := source.read(CHUNK):
                    count += len(data)
                    require(count <= MAX_ARTIFACT, "AGNOS archive exceeds size limit")
                    sha.update(data)
                    target.write(data)
            value = {
                "urls": urls,
                "size": count,
                "sha256": sha.hexdigest(),
                "sparse": entry["sparse"],
                "decoded_sha256": entry["hash"],
                "raw_size": entry["size"],
                "raw_sha256": entry["hash_raw"],
            }
            expand_image(archive, Image.parse(name, value), raw)
            return value
        except (OSError, EOFError, ValueError, lzma.LZMAError) as error:
            errors.append(str(error))
        finally:
            raw.unlink(missing_ok=True)
            archive.unlink(missing_ok=True)
    raise ValueError(f"No verified source for {name}: " + " | ".join(errors))


def publish(repo, output, channel, artifact_base, signing_key, public_key):
    require(https(artifact_base) and "?" not in artifact_base, "Artifact base must be an HTTPS directory")
    require(git(repo, "rev-parse", "--is-shallow-repository").strip() == b"true", "Use a fresh shallow clone")
    require(git(repo, "branch", "--show-current").strip().decode() == channel, "Checkout branch differs from channel")
    require(git(repo, "remote", "get-url", "origin").strip().decode().removesuffix(".git").lower()
            == "https://github.com/starpilothq/starpilot", "Use the official StarPilot release checkout")
    revision = git(repo, "rev-parse", "HEAD").strip().decode()
    expanded_size, entries = tree_budget(repo, revision)
    env = git(repo, "show", f"{revision}:launch_env.sh").decode()
    match = re.search(r"^\s*export AGNOS_VERSION=[\"']?(\d+(?:\.\d+)+)[\"']?\s*$", env, re.M)
    require(match, "Release does not declare an AGNOS version")
    with tempfile.TemporaryDirectory(dir=output.parent) as work:
        directory = Path(work)
        pack = directory / "checkout.pack"
        with pack.open("wb") as target:
            subprocess.run(
                ["git", "-C", repo, "pack-objects", "--revs", "--stdout"],
                input=(revision + "\n").encode(), stdout=target, check=True,
            )
        require(pack.stat().st_size <= MAX_ARTIFACT, "Checkout pack exceeds size limit")
        with pack.open("rb") as source:
            pack_hash = hashlib.file_digest(source, "sha256").hexdigest()
        descriptor = {
            "schema": 1,
            "minimum_installer": 1,
            "channel": channel,
            "revision": revision,
            "agnos_version": match[1],
            "checkout": {
                "urls": [f"{artifact_base.rstrip('/')}/{revision}/checkout.pack"],
                "sha256": pack_hash,
                "size": pack.stat().st_size,
                "expanded_size": expanded_size,
                "entries": entries,
            },
            "images": {},
        }
        image_cache = {}
        for family, filename in (("main", "agnos.json"), ("c3", "agnos-c3.json")):
            manifest = json.loads(git(repo, "show", f"{revision}:{HARDWARE}/{filename}"))
            require(len(manifest) == len(PARTITIONS) and {entry["name"] for entry in manifest} == set(PARTITIONS),
                    "Incomplete upstream manifest")
            images = descriptor["images"][family] = {}
            for entry in manifest:
                key = json.dumps(entry, sort_keys=True)
                if key not in image_cache:
                    image_cache[key] = image_descriptor(entry["name"], entry, directory)
                images[entry["name"]] = image_cache[key]
        data = json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode() + b"\n"
        json_path = directory / "release.json"
        signature_path = directory / "release.sig"
        atomic_file(json_path, lambda target: target.write(data))
        subprocess.run(
            ["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", signing_key, "-in", json_path, "-out", signature_path],
            check=True,
        )
        release = verify_descriptor(data, signature_path.read_bytes(), public_key, channel, "comma tici")
        pointer = {"revision": revision, "descriptor_sha256": release.descriptor_sha256}
        atomic_file(directory / "channel.json", lambda target: target.write(json.dumps(pointer).encode() + b"\n"))
        require(not output.exists(), "Release output directory already exists")
        directory.rename(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--channel", required=True, choices=("stable", "testing"))
    parser.add_argument("--artifact-base", required=True)
    parser.add_argument("--signing-key", required=True, type=Path)
    parser.add_argument("--public-key", required=True, type=Path)
    arguments = parser.parse_args()
    publish(arguments.repo, arguments.output, arguments.channel, arguments.artifact_base,
            arguments.signing_key, arguments.public_key)
