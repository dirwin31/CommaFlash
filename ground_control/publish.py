"""Build the signed Ground Control descriptor from a pinned StarPilot release."""

import argparse
import hashlib
import json
import lzma
import re
import shutil
import subprocess
import tempfile
import urllib.request
from http.client import IncompleteRead
from pathlib import Path

from .recovery.wifi_cache import bundled_stack
from .build_installer import CHECKOUT_INSTALLER, verify_installer
from .release import (
    CHUNK, MAX_ARTIFACT, PARTITIONS, HTTPSRedirect, Image, atomic_file,
    download, expand_image, git, https, materialize_checkout, require, tree_budget, verify_descriptor,
)

from .recovery.boot_image import BOOT_PARTITION_BYTES, build as build_boot_image, verify_boot_signature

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
        except (OSError, EOFError, IncompleteRead, ValueError, lzma.LZMAError) as error:
            errors.append(str(error))
        finally:
            raw.unlink(missing_ok=True)
            archive.unlink(missing_ok=True)
    raise ValueError(f"No verified source for {name}: " + " | ".join(errors))


def recovery_boot(stock, directory, ramdisk, address, boot_key, artifact_base):
    raw = directory / "stock-boot.img"
    archive = directory / "stock-boot.xz"
    candidate = directory / "recovery-boot.img"
    image = Image.parse("boot", stock)
    download(image.artifact, archive)
    expand_image(archive, image, raw)
    verify_boot_signature(raw, recovery=False)
    build_boot_image(raw, image.raw_sha256, ramdisk, address, boot_key, candidate, BOOT_PARTITION_BYTES)
    verify_boot_signature(candidate)
    with candidate.open("rb") as source:
        raw_hash = hashlib.file_digest(source, "sha256").hexdigest()
    name = f"boot-recovery-{raw_hash}.xz"
    compressed = directory / name
    with candidate.open("rb") as source, lzma.open(compressed, "wb") as target:
        shutil.copyfileobj(source, target)
    with compressed.open("rb") as source:
        transport = hashlib.file_digest(source, "sha256").hexdigest()
    result = {"urls": [f"{artifact_base}/files/{transport}/boot.xz"], "size": compressed.stat().st_size, "sha256": transport,
              "sparse": False, "decoded_sha256": raw_hash, "raw_size": candidate.stat().st_size, "raw_sha256": raw_hash}
    raw.unlink()
    archive.unlink()
    candidate.unlink()
    return result


def publish(repo, output, channel, artifact_base, signing_key, public_key, *, ramdisk=None,
            boot_signing_key=None, ramdisk_address=None):
    recovery = ramdisk is not None
    require(recovery == (boot_signing_key is not None) == (ramdisk_address is not None),
            "Recovery publication requires a ramdisk, boot signing key and load address")
    require(https(artifact_base) and "?" not in artifact_base, "Artifact base must be an HTTPS directory")
    require(git(repo, "rev-parse", "--is-shallow-repository").strip() == b"true", "Use a fresh shallow clone")
    require(git(repo, "branch", "--show-current").strip().decode() == channel, "Checkout branch differs from channel")
    require(git(repo, "remote", "get-url", "origin").strip().decode().removesuffix(".git").lower()
            == "https://github.com/starpilothq/starpilot", "Use the official StarPilot release checkout")
    revision = git(repo, "rev-parse", "HEAD").strip().decode()
    artifact_base = artifact_base.rstrip("/")
    git_dir = Path(git(repo, "rev-parse", "--absolute-git-dir").strip().decode())
    shallow = sorted((git_dir / "shallow").read_text().splitlines())
    require(1 <= len(shallow) <= 64 and all(re.fullmatch(r"[a-f0-9]{40}", commit) for commit in shallow),
            "Checkout has invalid shallow history")
    for commit in shallow:
        git(repo, "merge-base", "--is-ancestor", commit, revision)
    expanded_size, entries = tree_budget(repo, revision)
    launch = git(repo, "show", f"{revision}:launch_chffrplus.sh")
    ui = git(repo, "show", f"{revision}:openpilot/selfdrive/ui/ui.py")
    supports_trial = b"function ground_control_trial" in launch and b"after_trial_frame" in ui
    if recovery:
        manager = git(repo, "show", f"{revision}:openpilot/system/manager/process_config.py")
        require(supports_trial and b'if ! ground_control_trial && [ -f "${DIR}/.overlay_init" ]' in launch
                and b'if ! ground_control_trial && ! "$DIR/scripts/install_boot_logo.sh"' in launch
                and b"trial_updates_allowed()" in manager,
                "Recovery releases require the StarPilot trial update and boot-logo interlocks")
        pandad = git(repo, "show", f"{revision}:openpilot/selfdrive/pandad/pandad.py")
        require(b'"openpilot.selfdrive.pandad.pandad", panda_start_allowed' in manager
                and b"def main() -> None:\n  if not trial_updates_allowed():" in pandad,
                "Recovery releases require the StarPilot trial Panda startup interlock")
        settings = git(repo, "show", f"{revision}:openpilot/starpilot/ground_control.py")
        settings_handoff = (b"trial_updates_allowed()", b'"--property=Conflicts=comma.service"',
                            b'"--property=After=comma.service"',
                            b'"--property=ExecStopPost=-/bin/sh -c ', b"systemctl reset-failed comma.service",
                            b"systemctl --no-block --job-mode=fail start comma.service")
        require(all(check in settings for check in settings_handoff),
                "Recovery releases require Settings to restore StarPilot after the installer exits")
        installer_entry = git(repo, "ls-tree", revision, "--", CHECKOUT_INSTALLER)
        require(installer_entry.startswith(b"100755 blob "), "Recovery releases require an executable StarPilot installer")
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
        installer = None
        try:
            binary = git(repo, "show", f"{revision}:{CHECKOUT_INSTALLER}", stderr=subprocess.DEVNULL)
        except subprocess.CalledProcessError:
            binary = None
        require(not recovery or binary is not None, "Recovery releases require the factory and Settings installer")
        if binary is not None:
            verify_installer(binary, public_key, artifact_base)
            (directory / "installer").write_bytes(binary)
            installer_hash = hashlib.sha256(binary).hexdigest()
            installer = {"urls": [f"{artifact_base}/files/{installer_hash}/installer"],
                         "size": len(binary), "sha256": installer_hash}
        descriptor = {
            "schema": 1,
            "minimum_installer": 2 if recovery or shallow != [revision] else 1,
            "recovery": recovery,
            "trial_protocol": 1 if supports_trial else 0,
            "channel": channel,
            "revision": revision,
            "agnos_version": match[1],
            "checkout": {
                "urls": [f"{artifact_base}/files/{pack_hash}/checkout.pack"],
                "sha256": pack_hash,
                "size": pack.stat().st_size,
                "expanded_size": expanded_size,
                "entries": entries,
                "shallow": shallow,
            },
            "images": {},
        }
        if installer is not None:
            descriptor["installer"] = installer
            stack = bundled_stack(binary)
            if recovery and stack is not None:
                descriptor["wifi_stack_sha256"] = hashlib.sha256(stack).hexdigest()
        image_cache = {}
        boots = {}
        for family, filename in (("main", "agnos.json"), ("c3", "agnos-c3.json")):
            manifest = json.loads(git(repo, "show", f"{revision}:{HARDWARE}/{filename}"))
            require(len(manifest) == len(PARTITIONS) and {entry["name"] for entry in manifest} == set(PARTITIONS),
                    "Incomplete upstream manifest")
            images = descriptor["images"][family] = {}
            for entry in manifest:
                key = json.dumps(entry, sort_keys=True)
                if key not in image_cache:
                    image_cache[key] = image_descriptor(entry["name"], entry, directory)
                if recovery and entry["name"] == "boot":
                    if key not in boots:
                        boots[key] = recovery_boot(image_cache[key], directory, ramdisk, ramdisk_address,
                                                   boot_signing_key, artifact_base)
                    images["boot"] = boots[key]
                else:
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
        with tempfile.TemporaryDirectory(dir=output.parent) as verified:
            materialize_checkout(pack, release, Path(verified, "checkout"))
        pointer = {"revision": revision, "descriptor_sha256": release.descriptor_sha256}
        if installer is not None:
            pointer["installer_sha256"] = installer["sha256"]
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
    parser.add_argument("--ramdisk", type=Path)
    parser.add_argument("--ramdisk-address", type=lambda value: int(value, 0))
    parser.add_argument("--boot-signing-key", type=Path)
    arguments = parser.parse_args()
    publish(arguments.repo, arguments.output, arguments.channel, arguments.artifact_base,
            arguments.signing_key, arguments.public_key, ramdisk=arguments.ramdisk,
            boot_signing_key=arguments.boot_signing_key, ramdisk_address=arguments.ramdisk_address)
