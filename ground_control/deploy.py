"""Verify and distribute an approved Ground Control release through GitHub Releases."""

import argparse
import base64
import hashlib
import ipaddress
import json
import lzma
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
import zlib
from dataclasses import dataclass, field
from http.client import IncompleteRead
from pathlib import Path
from urllib.parse import urlsplit

from .bench import qualification_layout, qualification_preservation, qualification_readback
from .build_installer import CHECKOUT_INSTALLER, MAX_INSTALLER, installer_recovery_config, verify_installer
from .recovery.wifi_cache import bundled_stack
from .recovery.boot_image import BOOT_PARTITION_BYTES, verify_boot_signature, verify_recovery_tools
from .release import (
    MODELS, MAX_DESCRIPTOR, Artifact, HTTPSRedirect, Image, Release, digest, expand_image, file_matches, https,
    materialize_checkout, require, transfer_verified, verify_descriptor,
)

CHANNEL_BRANCH = "ground-control-channels"
STAR_PILOT = "https://github.com/StarPilotHQ/StarPilot.git"
INSTALL_CHECKS = {
    "writers_stopped", "inactive_slot_readback", "userdata_and_recordings", "wifi_reconnected", "trial_boot",
}
COMMON_CHECKS = INSTALL_CHECKS | {"power_loss_resume", "usb_fallback"}
RECOVERY_CHECKS = {
    "cached_wifi_without_system_slots",
    "bootloader_and_memory", "startup_gesture", "display_and_touch", "broken_system", "missing_userdata",
    "corrupt_userdata", "userdata_reformat", "recovery_network", "download_resume", "recovery_update_resume",
    "cold_boot_and_normal_handoff", "usb_fallback",
}
POWER_CUTS = {"partition_write", "userdata_cleanup", "checkout_promotion", "activation", "first_boot", "after_format"}
ENTRY_POINTS = ("factory", "settings")
TARGET_SLOTS = ("a", "b")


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
    upstream: dict[Artifact, str]
    recovery_boots: dict[Image, str] = field(default_factory=dict)
    variants: dict[str, Release] = field(default_factory=dict)


def read_json(path, limit=4096):
    with path.open("rb") as source:
        value = source.read(limit + 1)
    require(len(value) <= limit, f"Metadata file {path.name} is too large")
    return json.loads(value)


def require_publishable_endpoint(base):
    url = urlsplit(base)
    host = (url.hostname or "").lower().rstrip(".")
    reserved = ("example.org", "example.com", "example.net", "localhost", "example", "invalid", "test", "local")
    require(https(base) and url.path.rstrip("/") == "/ground-control" and not url.query and url.port != 0
            and not any(host == name or host.endswith("." + name) for name in reserved),
            "Use a real HTTPS release endpoint for upload. Keep fixture hosts in the isolated bench export.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return
    require(address.is_global, "Use a public release address for upload")


def collect(directory, public_key, channel, base):
    require(https(base) and base.rstrip("/").endswith("/ground-control") and "?" not in base,
            "Use the HTTPS ground-control endpoint")
    base = base.rstrip("/")
    metadata = File.from_path(directory / "release.json")
    signature = File.from_path(directory / "release.sig")
    require(metadata.size <= MAX_DESCRIPTOR and signature.size == 64, "Release metadata exceeds the size limit")
    data, sig = metadata.path.read_bytes(), signature.path.read_bytes()
    variants = {model: verify_descriptor(data, sig, public_key, channel, model) for model in MODELS}
    release = next(iter(variants.values()))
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
    upstream = {}
    recovery_boots = {}
    for model, variant in variants.items():
        for image in variant.images:
            if release.recovery and image.name == "boot":
                include(f"boot-recovery-{image.raw_sha256}.xz", "boot.xz", image.artifact)
                recovery_boots.setdefault(image, model)
            else:
                upstream.setdefault(image.artifact, f"{image.name} for {model}")
    record = json.loads(data)
    if "installer" in record:
        installer = Artifact.parse(record["installer"])
        require(installer.size <= MAX_INSTALLER, "Factory installer exceeds the size limit")
        include("installer", "installer", installer)
        binary = (directory / "installer").read_bytes()
        verify_installer(binary, public_key, base)
        if release.recovery:
            stack = bundled_stack(binary)
            expected = hashlib.sha256(stack).hexdigest() if stack else None
            require(record.get("wifi_stack_sha256") == expected, "Recovery Wi-Fi archive differs from signed release")
        pointer["installer_sha256"] = installer.sha256
    require(read_json(directory / "channel.json") == pointer, "Channel pointer differs from signed metadata")
    return Publication(release.revision, release.descriptor_sha256, releases, pointer, release.recovery, upstream,
                       recovery_boots, variants)


def qualification_template(publication):
    require(digest(publication.pointer.get("installer_sha256")),
            "A hardware qualification report requires a signed factory installer")
    if publication.recovery:
        models = {
            model: {
                "installs": {
                    entry: {slot: dict.fromkeys(INSTALL_CHECKS) for slot in TARGET_SLOTS}
                    for entry in ENTRY_POINTS
                },
                "power_cuts": dict.fromkeys(POWER_CUTS),
                "checks": dict.fromkeys(RECOVERY_CHECKS),
            }
            for model in MODELS
        }
    else:
        models = {
            model: {"slots": list(TARGET_SLOTS), "entry_points": list(ENTRY_POINTS), "checks": dict.fromkeys(COMMON_CHECKS)}
            for model in MODELS
        }
    return {**publication.pointer, "models": models}


def qualify(publication, evidence):
    installer = publication.pointer.get("installer_sha256")
    require(type(evidence) is dict and digest(installer) and evidence.get("descriptor_sha256") == publication.descriptor
            and evidence.get("installer_sha256") == installer,
            "Hardware qualification must match the exact release and installer")
    models = evidence.get("models")
    require(type(models) is dict and set(models) == set(MODELS), "Hardware qualification must cover all supported models")
    for model, result in models.items():
        require(type(result) is dict, f"Hardware qualification is missing for {model}")
        if publication.recovery:
            qualify_recovery(model, result)
        else:
            require(result.get("slots") == list(TARGET_SLOTS) and result.get("entry_points") == list(ENTRY_POINTS),
                    f"Hardware qualification is incomplete for {model}")
            require_passed(result.get("checks"), COMMON_CHECKS, model)


def require_passed(results, checks, context):
    require(type(results) is dict, f"Hardware qualification is missing for {context}")
    failed = sorted(check for check in checks if results.get(check) is not True)
    require(not failed, f"Hardware qualification is incomplete for {context} ({', '.join(failed)})")


def qualify_recovery(model, result):
    installs = result.get("installs")
    require(type(installs) is dict and set(installs) == set(ENTRY_POINTS),
            f"Hardware qualification must cover both entry points for {model}")
    for entry_point, targets in installs.items():
        require(type(targets) is dict and set(targets) == set(TARGET_SLOTS),
                f"Hardware qualification must cover both target slots for {model} from {entry_point}")
        for target, checks in targets.items():
            require_passed(checks, INSTALL_CHECKS, f"{model} from {entry_point} to slot {target}")
    require_passed(result.get("power_cuts"), POWER_CUTS, f"{model} during interrupted installation")
    require_passed(result.get("checks"), RECOVERY_CHECKS, f"{model} in recovery")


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
            if asset.name == "installer":
                url = f"{base}/{publication.revision}/{publication.descriptor}/installer"
            try:
                transfer_verified(opener, url, asset)
            except (OSError, IncompleteRead, ValueError) as error:
                raise ValueError(f"Could not verify public release bytes for {asset.name}: {error}") from error


def verify_upstream(publication):
    opener = urllib.request.build_opener(HTTPSRedirect())
    for artifact, label in publication.upstream.items():
        for url in artifact.urls:
            try:
                transfer_verified(opener, url, artifact)
                break
            except (OSError, IncompleteRead, ValueError):
                continue
        else:
            raise ValueError(f"No AGNOS mirror served the signed bytes for {label}")


def signed_factory_installer(publication):
    sha256 = publication.pointer.get("installer_sha256")
    assets = publication.releases.get(f"gc-file-{sha256}", ())
    require(digest(sha256) and len(assets) == 1 and assets[0].name == "installer" and assets[0].sha256 == sha256,
            "The signed candidate must include a factory installer")
    return assets[0]


def verify_checkout_installer(publication):
    """Rebuild the pinned checkout offline and verify the installer Settings will open."""
    installer = signed_factory_installer(publication)
    require(publication.variants, "The signed candidate has no checkout metadata")
    release = next(iter(publication.variants.values()))
    pack, = publication.releases[f"gc-file-{release.checkout.sha256}"]
    with tempfile.TemporaryDirectory() as work:
        checkout = Path(work).resolve() / "checkout"
        materialize_checkout(pack.path, release, checkout)
        settings_installer = checkout / CHECKOUT_INSTALLER
        require(settings_installer.is_file() and settings_installer.resolve(strict=True) == settings_installer
                and os.access(settings_installer, os.X_OK), "The signed checkout lacks an executable Settings installer")
        require(file_matches(settings_installer, installer.size, installer.sha256),
                "The Settings and signed factory installers differ")


def verify_recovery_prerequisites(publication, *, check_tools=True):
    require(publication.recovery_boots, "The signed candidate has no recovery boot image")
    if check_tools:
        installer = signed_factory_installer(publication)
        with installer.path.open("rb") as source:
            binary = source.read(MAX_INSTALLER + 1)
        require(len(binary) <= MAX_INSTALLER and len(binary) == installer.size
                and hashlib.sha256(binary).hexdigest() == installer.sha256, "Factory installer differs from its signed declaration")
        public_key, release_url = installer_recovery_config(binary)
    with tempfile.TemporaryDirectory() as work:
        raw = Path(work, "boot.img")
        for image, model in publication.recovery_boots.items():
            require(image.raw_size <= BOOT_PARTITION_BYTES, f"Recovery boot image exceeds the {model} boot partition")
            asset, = publication.releases[f"gc-file-{image.artifact.sha256}"]
            try:
                expand_image(asset.path, image, raw)
                verify_boot_signature(raw)
                if check_tools:
                    verify_recovery_tools(raw, public_key, release_url)
            except (OSError, EOFError, ValueError, lzma.LZMAError, zlib.error, subprocess.SubprocessError) as error:
                raise ValueError(f"{model} recovery boot image: {error}") from error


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
    parser.add_argument("--verify-serving", action="store_true", help="check staged public assets and AGNOS mirrors")
    parser.add_argument("--verify-checkout", action="store_true",
                        help="rebuild the signed checkout offline and verify the Settings installer")
    parser.add_argument("--verify-boot-signatures", action="store_true",
                        help="verify recovery boot signatures against the AGNOS boot public key")
    parser.add_argument("--verify-recovery-tools", action="store_true",
                        help="verify recovery boot signatures and the bundled slot tool and release settings")
    report = parser.add_mutually_exclusive_group()
    report.add_argument("--qualification", type=Path, help="validate this hardware report against the signed candidate")
    report.add_argument("--qualification-template", action="store_true", help="print an empty report for the signed candidate")
    report.add_argument("--qualification-layout", type=Path, help="check a read-only probe layout against the signed candidate")
    report.add_argument("--qualification-readback", type=Path, help="validate bench read-back against the signed candidate")
    report.add_argument("--qualification-preservation", type=Path, nargs=2, metavar=("BASELINE", "TRIAL"),
                        help="compare protected partitions before and after a recovery install")
    args = parser.parse_args()
    try:
        bundle = collect(args.directory, args.public_key, args.channel, args.base)
        require(not args.activate or args.upload and args.qualification is not None,
                "Channel activation requires upload and hardware qualification")
        report_requested = args.qualification_template or any(
            path is not None for path in (args.qualification_layout, args.qualification_readback,
                                          args.qualification_preservation)
        )
        require(not report_requested or not args.upload, "Hardware report generation cannot upload a release")
        if args.upload:
            require_publishable_endpoint(args.base)
        if args.qualification is not None:
            qualify(bundle, read_json(args.qualification, MAX_DESCRIPTOR))
        if args.verify_recovery_tools or (args.activate and bundle.recovery):
            verify_recovery_prerequisites(bundle)
        elif args.verify_boot_signatures:
            verify_recovery_prerequisites(bundle, check_tools=False)
        if args.verify_checkout or args.activate:
            verify_checkout_installer(bundle)
        if args.activate:
            if bundle.recovery:
                require(bundled_stack(signed_factory_installer(bundle).path.read_bytes()) is not None,
                        "Activation requires a signed recovery Wi-Fi stack")
            verify_current_revision(args.channel, bundle.revision)
        if args.upload:
            require(args.repo is not None, "Choose a GitHub release repository")
            github = Github(args.repo, args.target)
            for tag, files in bundle.releases.items():
                github.asset_release(tag, files)
        if args.upload or args.verify_serving:
            verify_serving(args.base, bundle)
        if args.activate or args.verify_serving:
            verify_upstream(bundle)
        if args.activate:
            verify_current_revision(args.channel, bundle.revision)
            github.activate(args.channel, bundle.pointer)
        result = bundle.pointer
        if args.qualification_template:
            result = qualification_template(bundle)
        elif args.qualification_layout is not None:
            result = qualification_layout(bundle, args.qualification_layout)
        elif args.qualification_readback is not None:
            result = qualification_readback(bundle, args.qualification_readback)
        elif args.qualification_preservation is not None:
            result = qualification_preservation(bundle, *args.qualification_preservation)
        print(json.dumps(result, sort_keys=True, indent=2 if report_requested else None))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
