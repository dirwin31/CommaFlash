"""Verify and distribute an approved Ground Control release through GitHub Releases."""

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .build_installer import verify_installer
from .release import (
    MODELS, MAX_DESCRIPTOR, Artifact, HTTPSRedirect, digest, https, require, verify_descriptor,
)

CHANNEL_BRANCH = "ground-control-channels"
STAR_PILOT = "https://github.com/StarPilotHQ/StarPilot.git"
COMMON_CHECKS = {
    "power_and_offroad", "inactive_slot_readback", "userdata_and_recordings", "wifi_reconnected",
    "power_loss_resume", "trial_boot", "usb_fallback",
}
RECOVERY_CHECKS = {"startup_gesture", "display_and_touch", "broken_system", "userdata_reformat", "recovery_network"}


@dataclass(frozen=True)
class File:
    path: Path
    name: str
    size: int
    sha256: str

    @classmethod
    def from_path(cls, path, name=None):
        require(path.is_file() and not path.is_symlink(), f"Missing release file {path.name}")
        with path.open("rb") as stream:
            sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
        return cls(path, name or path.name, path.stat().st_size, sha256)


@dataclass(frozen=True)
class Publication:
    revision: str
    descriptor: str
    releases: dict
    pointer: dict
    recovery: bool


def read_json(path, limit=4096):
    with path.open("rb") as source:
        value = source.read(limit + 1)
    require(len(value) <= limit, f"Metadata file {path.name} is too large")
    return json.loads(value)


def collect(directory, public_key, channel, base):
    require(https(base) and base.rstrip("/").endswith("/ground-control") and "?" not in base,
            "Use the HTTPS ground-control endpoint")
    base = base.rstrip("/")
    metadata = File.from_path(directory / "release.json")
    signature = File.from_path(directory / "release.sig")
    require(metadata.size <= MAX_DESCRIPTOR and signature.size == 64, "Release metadata exceeds the size limit")
    data, sig = metadata.path.read_bytes(), signature.path.read_bytes()
    variants = [verify_descriptor(data, sig, public_key, channel, model) for model in MODELS]
    release = variants[0]
    require(release.trial_protocol == 1, "StarPilot revision lacks the first-boot handoff")
    releases = {f"gc-release-{release.revision}-{release.descriptor_sha256}": (metadata, signature)}
    pointer = {"revision": release.revision, "descriptor_sha256": release.descriptor_sha256}

    def include(source, name, declared):
        asset = File.from_path(directory / source, name)
        require((asset.size, asset.sha256) == (declared.size, declared.sha256)
                and declared.urls == (f"{base}/files/{asset.sha256}/{asset.name}",),
                f"Published file does not match its signed declaration: {source}")
        tag = f"gc-file-{asset.sha256}"
        require(tag not in releases or releases[tag] == (asset,), "Conflicting content-addressed asset")
        releases[tag] = (asset,)

    include("checkout.pack", "checkout.pack", release.checkout)
    if release.recovery:
        for variant in variants:
            boot = next(image for image in variant.images if image.name == "boot")
            include(f"boot-recovery-{boot.raw_sha256}.xz", "boot.xz", boot.artifact)
    record = json.loads(data)
    if "installer" in record:
        installer = Artifact.parse(record["installer"])
        require(installer.size <= 32 * 1024 * 1024, "Factory installer exceeds the size limit")
        include("installer", "installer", installer)
        verify_installer((directory / "installer").read_bytes(), public_key, base)
        pointer["installer_sha256"] = installer.sha256
    require(read_json(directory / "channel.json") == pointer, "Channel pointer differs from signed metadata")
    return Publication(release.revision, release.descriptor_sha256, releases, pointer, release.recovery)


def qualify(publication, evidence):
    installer = publication.pointer.get("installer_sha256")
    require(digest(installer) and evidence.get("descriptor_sha256") == publication.descriptor
            and evidence.get("installer_sha256") == installer,
            "Hardware qualification must match the exact release and installer")
    models = evidence.get("models")
    require(type(models) is dict and set(models) == set(MODELS), "Hardware qualification must cover all supported models")
    checks = COMMON_CHECKS | (RECOVERY_CHECKS if publication.recovery else set())
    for model, result in models.items():
        require(result.get("slots") == ["a", "b"] and result.get("entry_points") == ["factory", "settings"]
                and all(result.get("checks", {}).get(check) is True for check in checks),
                f"Hardware qualification is incomplete for {model}")


class Github:
    def __init__(self, repo, target):
        require(re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", repo) is not None, "Invalid GitHub repository")
        self.repo = repo
        self.target = target

    def command(self, *args, body=None, allow_missing=False):
        result = subprocess.run(["gh", *args], text=True, capture_output=True, timeout=900,
                                input=None if body is None else json.dumps(body))
        if allow_missing and result.returncode and ("HTTP 404" in result.stderr or result.stderr.strip() == "release not found"):
            return None
        if result.returncode:
            raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
        return json.loads(result.stdout) if result.stdout.lstrip().startswith(("{", "[")) else result.stdout

    def api(self, endpoint, method="GET", body=None, allow_missing=False):
        args = ("api", f"repos/{self.repo}/{endpoint}", "--method", method)
        return self.command(*args, *(("--input", "-") if body is not None else ()),
                            body=body, allow_missing=allow_missing)

    def asset_release(self, tag, files):
        view = self.command("release", "view", tag, "-R", self.repo, "--json", "databaseId", allow_missing=True)
        if view is None:
            release = self.api("releases", "POST", {"tag_name": tag, "target_commitish": self.target,
                                                     "name": tag, "draft": True, "prerelease": True,
                                                     "make_latest": "false"})
        else:
            release = self.api(f"releases/{view['databaseId']}")
        existing = {entry["name"]: entry for entry in release["assets"]}
        require(set(existing) <= {asset.name for asset in files}, f"Unexpected assets already exist in {tag}")
        for asset in files:
            if asset.name in existing:
                self.verify_asset(tag, asset, existing[asset.name])
            else:
                require(release["draft"], f"Published release {tag} is missing an immutable asset")
                # Upload filenames are fixed by the public route. Preserve local artifact names.
                with tempfile.TemporaryDirectory() as work:
                    upload = Path(work, asset.name)
                    try:
                        os.link(asset.path, upload)
                    except OSError:
                        shutil.copyfile(asset.path, upload)
                    self.command("release", "upload", tag, str(upload), "-R", self.repo)
        current = self.api(f"releases/{release['id']}")
        uploaded = {entry["name"]: entry for entry in current["assets"]}
        require(set(uploaded) == {asset.name for asset in files}, f"Incomplete release assets in {tag}")
        for asset in files:
            self.verify_asset(tag, asset, uploaded[asset.name])
        if current["draft"]:
            self.api(f"releases/{release['id']}", "PATCH", {"draft": False, "make_latest": "false"})

    @staticmethod
    def verify_asset(tag, asset, stored):
        require(stored.get("state") == "uploaded" and stored.get("size") == asset.size
                and stored.get("digest") == f"sha256:{asset.sha256}", f"Immutable asset mismatch in {tag}/{asset.name}")

    def activate(self, channel, pointer):
        branch = self.api(f"git/ref/heads/{CHANNEL_BRANCH}", allow_missing=True)
        if branch is None:
            target_sha = self.api(f"commits/{self.target}")["sha"]
            self.api("git/refs", "POST", {"ref": f"refs/heads/{CHANNEL_BRANCH}", "sha": target_sha})
        path = f"contents/ground-control/channels/{channel}.json"
        old = self.api(f"{path}?ref={CHANNEL_BRANCH}", allow_missing=True)
        content = (json.dumps(pointer, sort_keys=True) + "\n").encode()
        encoded = base64.b64encode(content).decode()
        if old and "".join(old["content"].split()) == encoded:
            return
        body = {"branch": CHANNEL_BRANCH, "content": encoded,
                "message": f"Set Ground Control {channel} to {pointer['revision']}"}
        if old:
            body["sha"] = old["sha"]
        self.api(path, "PUT", body)


def verify_serving(base, publication):
    base = base.rstrip("/")
    opener = urllib.request.build_opener(HTTPSRedirect())
    for tag, files in publication.releases.items():
        if tag.startswith("gc-release-"):
            path = f"{publication.revision}/{publication.descriptor}"
        else:
            path = f"files/{files[0].sha256}"
        for asset in files:
            url = f"{base}/{path}/{asset.name}"
            if tag.startswith("gc-release-"):
                with opener.open(url, timeout=30) as response:
                    require(response.read(asset.size + 1) == asset.path.read_bytes(),
                            f"Public release metadata does not match: {asset.name}")
            else:
                if asset.name == "installer":
                    url = f"{base}/{publication.revision}/{publication.descriptor}/installer"
                with opener.open(urllib.request.Request(url, method="HEAD"), timeout=30) as response:
                    require(response.headers.get("Content-Length") == str(asset.size),
                            f"Public asset is unavailable or has the wrong size: {asset.name}")


def verify_current_revision(channel, revision):
    live = subprocess.check_output(["git", "ls-remote", "--exit-code", STAR_PILOT,
                                    f"refs/heads/{channel}"], text=True, timeout=30)
    require(live.split()[0] == revision, "Channel moved or the revision is absent upstream")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--channel", required=True, choices=("stable", "testing"))
    parser.add_argument("--public-key", required=True, type=Path)
    parser.add_argument("--base", required=True)
    parser.add_argument("--repo")
    parser.add_argument("--target", default="main")
    parser.add_argument("--upload", action="store_true")
    parser.add_argument("--activate", action="store_true")
    parser.add_argument("--qualification", type=Path)
    args = parser.parse_args()
    try:
        bundle = collect(args.directory, args.public_key, args.channel, args.base)
        require(not args.activate or args.upload and args.qualification is not None,
                "Channel activation requires upload and hardware qualification")
        if args.activate:
            qualify(bundle, read_json(args.qualification, MAX_DESCRIPTOR))
            verify_current_revision(args.channel, bundle.revision)
        if args.upload:
            require(args.repo is not None, "Choose a GitHub release repository")
            github = Github(args.repo, args.target)
            for tag, files in bundle.releases.items():
                github.asset_release(tag, files)
            verify_serving(args.base, bundle)
            if args.activate:
                verify_current_revision(args.channel, bundle.revision)
                github.activate(args.channel, bundle.pointer)
        print(json.dumps(bundle.pointer, sort_keys=True))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
