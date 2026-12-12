import gzip
import hashlib
import io
import json
import lzma
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from . import bench_export, deploy
from .deploy import COMMON_CHECKS, INSTALL_CHECKS, POWER_CUTS, RECOVERY_CHECKS, Github, collect, qualify
from .install import RESUME_MEMBERS
from .recovery import boot_image
from .recovery.boot_image import ABCTL_ENTRY, HEADER, SIGNATURE_BYTES, align
from .recovery.build import Newc
from .release import Artifact, Image, MODELS, PARTITIONS, Release, git, tree_budget

BASE = "https://flash.example.org/ground-control"


def sha(data):
    return hashlib.sha256(data).hexdigest()


class DeploymentTests(unittest.TestCase):
    def test_checkout_installer_must_match_the_executable_factory_asset(self):
        variants = {
            "matching": "",
            "different bytes": "Settings and signed factory installers differ",
            "without execute bit": "lacks an executable Settings installer",
            "symbolic link": "lacks an executable Settings installer",
        }
        for case, error in variants.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as work:
                directory = Path(work)
                detached = directory / "installer"
                detached.write_bytes(b"one signed installer")
                factory = deploy.File.from_path(detached)
                source = directory / "source"
                source.mkdir()
                git(source, "init", "-q", "--template=")
                launcher = source / "launch_openpilot.sh"
                launcher.write_text("#!/bin/sh\n")
                launcher.chmod(0o755)
                installer = source / "openpilot/starpilot/ground-control-installer"
                installer.parent.mkdir(parents=True)
                if case == "symbolic link":
                    retained = source / "fixture-installer"
                    retained.write_bytes(detached.read_bytes())
                    retained.chmod(0o755)
                    installer.symlink_to("../../fixture-installer")
                else:
                    installer.write_bytes(b"two signed installer" if case == "different bytes" else detached.read_bytes())
                    installer.chmod(0o644 if case == "without execute bit" else 0o755)
                git(source, "add", ".")
                git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "commit", "-qm", "Fixture")
                revision = git(source, "rev-parse", "HEAD").strip().decode()
                packed = directory / "checkout.pack"
                packed.write_bytes(subprocess.check_output(
                    ["git", "-C", source, "pack-objects", "--revs", "--stdout"], input=f"{revision}\n".encode(),
                ))
                pack = deploy.File.from_path(packed)
                size, entries = tree_budget(source, revision)
                release = Release("b" * 64, "stable", revision, "1.2", Artifact((BASE,), pack.size, pack.sha256),
                                  size, entries, (), model="comma mici")
                publication = deploy.Publication(revision, release.descriptor_sha256, {
                    f"gc-file-{factory.sha256}": (factory,), f"gc-file-{pack.sha256}": (pack,),
                }, {"installer_sha256": factory.sha256}, True, {}, variants={release.model: release})
                if error:
                    with self.assertRaisesRegex(ValueError, error):
                        deploy.verify_checkout_installer(publication)
                else:
                    deploy.verify_checkout_installer(publication)

    def test_serving_plan_uses_only_signed_files_and_checks_exact_qualification(self):
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            public, private = directory / "public.pem", directory / "private.pem"
            subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", private], check=True)
            subprocess.run(["openssl", "pkey", "-in", private, "-pubout", "-out", public], check=True)

            def local(name, data, public_name=None):
                (directory / name).write_bytes(data)
                return {"sha256": sha(data), "size": len(data),
                        "urls": [f"{BASE}/files/{sha(data)}/{public_name or name}"]}

            def images(family):
                entries = {}
                for name in PARTITIONS:
                    content = f"{family}/{name}".encode()
                    raw = sha(content)
                    if name == "boot":
                        entry = local(f"boot-recovery-{raw}.xz", content, "boot.xz")
                    else:
                        entry = {"urls": ["https://example.org/stock"], "size": len(content), "sha256": raw}
                    entries[name] = dict(entry, sparse=False, decoded_sha256=raw, raw_sha256=raw, raw_size=len(content))
                return entries

            revision = "a" * 40
            binary = io.BytesIO(bytes([127,69,76,70,2,1,0,0,0,0,0,0,0,0,0,0,2,0,183,0]))
            binary.seek(0, 2)
            with zipfile.ZipFile(binary, mode="a") as payload:
                payload.writestr("ground_control/assets/release.pub.pem", public.read_bytes())
                payload.writestr("ground_control/assets/release-url", BASE + "\n")
            installer = local("installer", binary.getvalue())
            descriptor = {
                "schema": 1, "minimum_installer": 2, "trial_protocol": 1, "recovery": True,
                "channel": "stable", "revision": revision, "agnos_version": "20.8.3",
                "checkout": dict(local("checkout.pack", b"checkout"), expanded_size=100, entries=10),
                "installer": installer, "images": {family: images(family) for family in ("c3", "main")},
            }
            data = json.dumps(descriptor).encode()
            release = directory / "release.json"
            release.write_bytes(data)
            subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", private,
                            "-in", release, "-out", directory / "release.sig"], check=True)
            pointer = {"revision": revision, "descriptor_sha256": sha(data), "installer_sha256": installer["sha256"]}
            (directory / "channel.json").write_text(json.dumps(pointer))
            publication = collect(directory, public, "stable", BASE)
            self.assertEqual(publication.pointer, pointer)
            self.assertEqual(len(publication.releases), 5)
            self.assertEqual(len(publication.upstream), 2 * (len(PARTITIONS) - 1))
            self.assertEqual(len(publication.recovery_boots), 2)
            site = directory / "site"
            with (patch.object(bench_export, "verify_checkout_installer") as verify_checkout,
                  patch.object(bench_export, "verify_recovery_prerequisites") as verify_recovery):
                bench_export.export(site, {"stable": directory}, public, BASE)
                verify_checkout.assert_called_once_with(publication)
                verify_recovery.assert_called_once_with(publication)
            root = site / "ground-control"
            immutable = root / revision / pointer["descriptor_sha256"]
            self.assertEqual(json.loads((root / "channels/stable.json").read_bytes()), pointer)
            self.assertEqual((immutable / "release.json").read_bytes(), data)
            self.assertEqual((immutable / "release.sig").read_bytes(), (directory / "release.sig").read_bytes())
            for route in (root / "installer", immutable / "installer", root / "files" / installer["sha256"] / "installer"):
                self.assertEqual(route.read_bytes(), binary.getvalue())
            self.assertFalse((root / "channels/testing.json").exists())
            self.assertFalse(any(site.rglob("*.pem")))
            with self.assertRaisesRegex(ValueError, "new bench export directory"):
                bench_export.export(site, {"stable": directory}, public, BASE)
            with self.assertRaisesRegex(ValueError, "at the root of the bench hostname"):
                bench_export.export(directory / "other-site", {"stable": directory}, public,
                                    "https://flash.example.org/bench/ground-control")
            with self.assertRaisesRegex(ValueError, "qualification must match"):
                qualify(publication, {})
            legacy = {**pointer, "models": {
                model: {"slots": ["a", "b"], "entry_points": ["factory", "settings"],
                        "checks": {check: True for check in COMMON_CHECKS | RECOVERY_CHECKS}}
                for model in MODELS
            }}
            legacy_publication = replace(publication, recovery=False)
            qualify(legacy_publication, legacy)
            legacy_template = deploy.qualification_template(legacy_publication)
            for model, result in legacy_template["models"].items():
                self.assertEqual(result["slots"], legacy["models"][model]["slots"])
                self.assertEqual(result["entry_points"], legacy["models"][model]["entry_points"])
                self.assertEqual(result["checks"], dict.fromkeys(COMMON_CHECKS))
            with self.assertRaisesRegex(ValueError, "both entry points for comma tici"):
                qualify(publication, legacy)
            evidence = {**pointer, "models": {
                model: {
                    "installs": {
                        entry: {slot: dict.fromkeys(INSTALL_CHECKS, True) for slot in ("a", "b")}
                        for entry in ("factory", "settings")
                    },
                    "power_cuts": dict.fromkeys(POWER_CUTS, True),
                    "checks": dict.fromkeys(RECOVERY_CHECKS, True),
                }
                for model in MODELS
            }}
            qualify(publication, evidence)
            four = evidence["models"]["comma mici"]
            factory = four["installs"]["factory"]
            result = factory.pop("b")
            with self.assertRaisesRegex(ValueError, "both target slots for comma mici from factory"):
                qualify(publication, evidence)
            factory["b"] = result
            result["inactive_slot_readback"] = False
            with self.assertRaisesRegex(ValueError, "comma mici from factory to slot b .*inactive_slot_readback"):
                qualify(publication, evidence)
            result["inactive_slot_readback"] = True
            four["power_cuts"].pop("after_format")
            with self.assertRaisesRegex(ValueError, "comma mici during interrupted installation .*after_format"):
                qualify(publication, evidence)
            four["power_cuts"]["after_format"] = True

            report = directory / "qualification.json"
            base_command = [sys.executable, "-m", "ground_control.deploy", directory, "--channel", "stable",
                            "--base", BASE, "--public-key", public]
            template = subprocess.run([*base_command, "--qualification-template"], text=True, capture_output=True,
                                      check=True)

            def pending(value):
                return {key: pending(child) for key, child in value.items()} if isinstance(value, dict) else None

            draft = json.loads(template.stdout)
            self.assertEqual(draft, {**pointer, "models": pending(evidence["models"])})
            layout = directory / "layout.tsv"
            rows = ["ground-control-layout\t1", "model\tcomma tici", "running_slot\ta", "mount\t8:1"]
            for index, (slot, image) in enumerate(((slot, image) for slot in ("a", "b") for image in PARTITIONS), 1):
                rows.append(f"partition\tsda{index}\tsda\t8:{index}\t{index * 32}\t16\t{image}_{slot}")
            layout.write_text("\n".join(rows) + "\n")
            observed = subprocess.run([*base_command, "--qualification-layout", layout],
                                      text=True, capture_output=True, check=True)
            result = json.loads(observed.stdout)
            self.assertEqual({key: result[key] for key in pointer}, pointer)
            self.assertEqual(result["layout_sha256"], sha(layout.read_bytes()))
            self.assertEqual((result["model"], result["channel"], result["inactive_slot"]), ("comma tici", "stable", "b"))
            abl = result["partitions"]["b"]["abl"]
            self.assertEqual(abl["image_sha256"], sha(b"c3/abl"))
            self.assertEqual(abl["partition_bytes"], 16 * 512)
            self.assertNotIn("models", result)
            with self.subTest(layout="inactive partition mounted"):
                layout.write_text("\n".join([*rows, "mount\t8:8"]) + "\n")
                with self.assertRaisesRegex(ValueError, "xbl_b partition is mounted"):
                    deploy.qualification_layout(publication, layout)
            with self.subTest(layout="overlaps an unlabeled partition"):
                overlap = "partition\tsda15\tsda\t8:15\t263\t8\t"
                layout.write_text("\n".join([*rows, overlap]) + "\n")
                with self.assertRaisesRegex(ValueError, "xbl_b partition overlaps"):
                    deploy.qualification_layout(publication, layout)
            with self.subTest(layout="duplicate device"):
                duplicate = "partition\tother\tsda\t8:8\t4096\t8\t"
                layout.write_text("\n".join([*rows, duplicate]) + "\n")
                with self.assertRaisesRegex(ValueError, "duplicate devices"):
                    deploy.qualification_layout(publication, layout)
            with self.subTest(layout="image exceeds partition"):
                variant = publication.variants["comma tici"]
                images = (replace(variant.images[0], raw_size=16 * 512 + 1), *variant.images[1:])
                too_large = replace(publication, variants={"comma tici": replace(variant, images=images)})
                layout.write_text("\n".join(rows) + "\n")
                with self.assertRaisesRegex(ValueError, "Insufficient partition capacity for xbl"):
                    deploy.qualification_layout(too_large, layout)
            upload = subprocess.run([*base_command, "--qualification-layout", layout, "--upload"],
                                    text=True, capture_output=True)
            self.assertEqual(upload.returncode, 1)
            self.assertIn("Hardware report generation cannot upload a release", upload.stderr)

            readback = directory / "readback.json"
            captured = {
                **pointer, "schema": 1, "channel": "stable", "model": "comma tici",
                "transaction_id": "a" * 32, "running_slot": "a", "inactive_slot": "b",
                "images": {
                    image.name: {"bytes": image.raw_size, "sha256": image.raw_sha256}
                    for image in publication.variants["comma tici"].images
                },
            }
            readback.write_text(json.dumps(captured))
            command = [*base_command, "--qualification-readback", readback]
            compared = subprocess.run(command, text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(compared.stdout), {**captured, "readback_sha256": sha(readback.read_bytes())})
            for key in ("bytes", "sha256"):
                incorrect = {**captured, "images": {**captured["images"], "abl": {**captured["images"]["abl"], key: None}}}
                readback.write_text(json.dumps(incorrect))
                with self.subTest(readback=key), self.assertRaisesRegex(ValueError, "differs from the signed abl image"):
                    deploy.qualification_readback(publication, readback)
            readback.write_text(json.dumps({**captured, "descriptor_sha256": "e" * 64}))
            with self.assertRaisesRegex(ValueError, "must match the exact signed release"):
                deploy.qualification_readback(publication, readback)
            readback.write_text(json.dumps(captured))
            upload_readback = subprocess.run([*command, "--upload"], text=True, capture_output=True)
            self.assertEqual(upload_readback.returncode, 1)
            self.assertIn("Hardware report generation cannot upload a release", upload_readback.stderr)

            report.write_text(template.stdout)
            command = [*base_command, "--qualification", report]
            unfinished = subprocess.run(command, text=True, capture_output=True)
            self.assertEqual(unfinished.returncode, 1)
            self.assertIn("Hardware qualification is incomplete", unfinished.stderr)
            with self.assertRaisesRegex(ValueError, "qualification must match"):
                qualify(replace(publication, descriptor="0" * 64), draft)

            report.write_text(json.dumps(evidence))
            validated = subprocess.run(command, text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(validated.stdout), pointer)
            four["checks"]["userdata_reformat"] = False
            report.write_text(json.dumps(evidence))
            rejected = subprocess.run(command, text=True, capture_output=True)
            self.assertEqual(rejected.returncode, 1)
            self.assertIn("comma mici in recovery (userdata_reformat)", rejected.stderr)
            (directory / "checkout.pack").write_bytes(b"different")
            with self.assertRaisesRegex(ValueError, "signed declaration"):
                collect(directory, public, "stable", BASE)

    def test_public_serving_checks_signed_bodies_and_retries_agnos_mirrors(self):
        revision, descriptor = "a" * 40, "b" * 64
        checkout = deploy.File(Path("checkout.pack"), "checkout.pack", 4, sha(b"pack"))
        installer = deploy.File(Path("installer"), "installer", 3, sha(b"elf"))
        stock = Artifact(("https://primary.example/stock", "https://mirror.example/stock"), 3, sha(b"img"))
        publication = deploy.Publication(revision, descriptor, {
            f"gc-file-{checkout.sha256}": (checkout,),
            f"gc-file-{installer.sha256}": (installer,),
        }, {}, True, {stock: "system for comma tici"})
        checkout_url = f"{BASE}/files/{checkout.sha256}/checkout.pack"
        installer_url = f"{BASE}/{revision}/{descriptor}/installer"
        payloads = {checkout_url: b"pack", installer_url: b"elf", stock.urls[0]: b"bad", stock.urls[1]: b"img"}
        opener = Mock()
        opener.open.side_effect = lambda url, **_: io.BytesIO(payloads[url])
        with patch.object(deploy.urllib.request, "build_opener", return_value=opener):
            deploy.verify_serving(BASE, publication)
            deploy.verify_upstream(publication)
            self.assertEqual([call.args[0] for call in opener.open.call_args_list],
                             [checkout_url, installer_url, *stock.urls])
            payloads[checkout_url] = b"fake"
            with self.assertRaisesRegex(ValueError, "public release bytes for checkout.pack"):
                deploy.verify_serving(BASE, publication)
            payloads[stock.urls[1]] = b"img with extra data"
            with self.assertRaisesRegex(ValueError, "signed bytes for system for comma tici"):
                deploy.verify_upstream(publication)

    def test_verifies_boot_signature_and_required_recovery_tools(self):
        with tempfile.TemporaryDirectory() as work, patch.object(boot_image, "ABCTL_SHA256", sha(b"test")):
            directory = Path(work)
            public, private, other = (directory / name for name in ("public.pem", "private.pem", "other.pem"))
            for key in (private, other):
                subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048",
                                "-out", key], check=True, capture_output=True)
            subprocess.run(["openssl", "pkey", "-in", private, "-pubout", "-out", public], check=True)
            tools = {ABCTL_ENTRY: 0o755}
            release_key = b"fixture public key"
            other_release_key = b"other public key"
            release_url = (BASE + "\n").encode()

            def resume_capsule(key):
                buffer = io.BytesIO()
                with zipfile.ZipFile(buffer, "w") as capsule:
                    for name in RESUME_MEMBERS:
                        capsule.writestr(name, key if name.endswith("/release.pub.pem") else b"fixture")
                return buffer.getvalue()

            for case, path, mode in (("valid", None, None), ("missing slot tool", ABCTL_ENTRY, None),
                                     ("writable executable", ABCTL_ENTRY, 0o777),
                                     ("different slot tool", None, None), ("wrong signer", None, None),
                                     ("modified signed payload", None, None), ("modified signature padding", None, None),
                                     ("different factory resume key", None, None),
                                     ("different recovery resume key", None, None),
                                     ("different recovery key", None, None),
                                     ("different endpoint on another model", None, None),
                                     ("linked recovery endpoint", None, None)):
                with self.subTest(case=case), patch.object(boot_image, "AGNOS_BOOT_PUBLIC_KEY", public):
                    entries = tools.copy()
                    if path is not None:
                        if mode is None:
                            entries.pop(path)
                        else:
                            entries[path] = mode
                    content = io.BytesIO()
                    cpio = Newc(content)
                    for parent in ("usr", "usr/sbin", "recovery"):
                        cpio.entry(parent, stat.S_IFDIR | 0o755)
                    tool_data = {ABCTL_ENTRY: b"fake" if case == "different slot tool" else b"test"}
                    for name, perms in entries.items():
                        cpio.entry(name, stat.S_IFREG | perms, 4)
                        content.write(tool_data[name])
                    recovery_key = other_release_key if case == "different recovery key" else release_key
                    worker_key = other_release_key if case == "different recovery resume key" else recovery_key
                    recovery_worker = resume_capsule(worker_key)
                    endpoint = b"https://mirror.example.org/ground-control\n" if case == "different endpoint on another model" else release_url
                    for name, data in (("resume.pyz", recovery_worker), ("release.pub.pem", recovery_key),
                                       ("release-url", endpoint)):
                        mode_type = stat.S_IFLNK if name == "release-url" and case == "linked recovery endpoint" else stat.S_IFREG
                        cpio.entry(f"recovery/{name}", mode_type | 0o644, len(data))
                        content.write(data.ljust(align(len(data), 4), b"\0"))
                    cpio.entry("TRAILER!!!")
                    ramdisk = gzip.compress(content.getvalue())
                    page = 4096
                    header = HEADER.pack(b"ANDROID!", 1, 0, len(ramdisk), 0, 0, 0, 0, page, 0, 0)
                    body = header.ljust(2 * page, b"\0") + ramdisk.ljust(align(len(ramdisk), page), b"\0")
                    key = other if case == "wrong signer" else private
                    signature = subprocess.run(
                        ["openssl", "pkeyutl", "-sign", "-inkey", key,
                         "-pkeyopt", "digest:sha256", "-pkeyopt", "rsa_padding_mode:pkcs1"],
                        input=hashlib.sha256(body).digest(), check=True, capture_output=True,
                    ).stdout
                    if case == "modified signed payload":
                        body = body[:page] + b"\x01" + body[page + 1:]
                    raw = body + signature.ljust(SIGNATURE_BYTES, b"\0")
                    if case == "modified signature padding":
                        raw = raw[:-1] + b"\x01"
                    packed = directory / f"{case}.xz"
                    packed.write_bytes(lzma.compress(raw))
                    asset = deploy.File.from_path(packed)
                    image = Image("boot", Artifact((BASE,), asset.size, asset.sha256), False, sha(raw), len(raw), sha(raw))
                    factory_path = directory / "installer"
                    with zipfile.ZipFile(factory_path, "w") as factory:
                        factory.writestr("ground_control/assets/release.pub.pem", release_key)
                        factory.writestr("ground_control/assets/release-url", release_url)
                        worker_key = other_release_key if case == "different factory resume key" else release_key
                        factory.writestr("ground_control/assets/resume.pyz", resume_capsule(worker_key))
                    factory = deploy.File.from_path(factory_path)
                    assets = {
                        f"gc-file-{asset.sha256}": (asset,), f"gc-file-{factory.sha256}": (factory,),
                    }
                    boots = {image: "comma mici"}
                    if case == "different endpoint on another model":
                        assets[f"gc-file-{first_asset.sha256}"] = (first_asset,)
                        boots = {first_image: "comma tici", **boots}
                    bundle = deploy.Publication("a" * 40, "b" * 64, assets,
                                                {"installer_sha256": factory.sha256}, True, {}, boots)
                    if case == "valid":
                        deploy.verify_recovery_prerequisites(bundle)
                        first_image, first_asset = image, asset
                        continue
                    if case == "missing slot tool":
                        deploy.verify_recovery_prerequisites(bundle, check_tools=False)
                    errors = {
                        "missing slot tool": f"root-owned executable /{ABCTL_ENTRY}",
                        "writable executable": f"root-owned executable /{ABCTL_ENTRY}",
                        "different slot tool": "pinned AGNOS slot tool",
                        "wrong signer": "AGNOS boot signature verification failed",
                        "modified signed payload": "AGNOS boot signature verification failed",
                        "modified signature padding": "Invalid AGNOS boot signature padding",
                        "different factory resume key": "Factory installer and its resume worker have different release public keys",
                        "different recovery resume key": "Recovery and its resume worker have different release public keys",
                        "different recovery key": "Recovery and the signed factory installer have different release public keys",
                        "different endpoint on another model": "comma mici recovery boot image: .* different release endpoints",
                        "linked recovery endpoint": "Recovery ramdisk needs a root-owned /recovery/release-url",
                    }
                    with self.assertRaisesRegex(ValueError, errors[case]):
                        deploy.verify_recovery_prerequisites(bundle)

    def test_upload_rejects_fixture_endpoints(self):
        for host in ("flash.example.org", "EXAMPLE.COM.", "localhost", "127.0.0.1", "[::1]", "192.168.0.3", "lab.test"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                deploy.require_publishable_endpoint(f"https://{host}/ground-control")
        deploy.require_publishable_endpoint("https://releases.company.com/ground-control")

    def test_serving_dry_run_and_activation_wait_for_recovery_tools_and_upstream_bytes(self):
        publication = deploy.Publication("a" * 40, "b" * 64, {}, {}, True, {})
        args = ["deploy", "candidate", "--channel", "stable", "--base", BASE, "--public-key", "public.pem"]
        with (
            patch.object(deploy, "collect", return_value=publication),
            patch.object(deploy, "verify_serving") as serving,
            patch.object(deploy, "verify_upstream") as upstream,
            patch.object(deploy, "verify_current_revision"),
            patch.object(deploy, "verify_recovery_prerequisites") as prerequisites,
            patch.object(deploy, "verify_checkout_installer") as checkout,
            patch.object(deploy, "qualify"),
            patch.object(deploy, "read_json"),
            patch.object(deploy, "Github") as github,
            patch("sys.stdout", new_callable=io.StringIO),
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            with patch.object(sys, "argv", [*args, "--verify-serving"]):
                deploy.main()
            serving.assert_called_once_with(BASE, publication)
            upstream.assert_called_once_with(publication)
            prerequisites.assert_not_called()
            github.assert_not_called()
            with patch.object(sys, "argv", [*args, "--verify-boot-signatures"]):
                deploy.main()
            prerequisites.assert_called_once_with(publication, check_tools=False)
            prerequisites.reset_mock()
            github.assert_not_called()
            with patch.object(sys, "argv", [*args, "--verify-checkout"]):
                deploy.main()
            checkout.assert_called_once_with(publication)
            github.assert_not_called()
            with (
                patch.object(sys, "argv", [*args, "--qualification-template", "--upload", "--repo", "StarPilotHQ/flash"]),
                self.assertRaises(SystemExit) as stopped,
            ):
                deploy.main()
            self.assertEqual(stopped.exception.code, 1)
            github.assert_not_called()
            args[args.index(BASE)] = "https://releases.company.com/ground-control"
            activation = [*args, "--upload", "--activate", "--qualification", "report.json",
                          "--repo", "StarPilotHQ/flash"]
            prerequisites.side_effect = ValueError("Missing recovery tool")
            with patch.object(sys, "argv", activation), self.assertRaises(SystemExit) as stopped:
                deploy.main()
            self.assertEqual(stopped.exception.code, 1)
            github.assert_not_called()
            prerequisites.side_effect = None
            checkout.side_effect = ValueError("Settings installer differs")
            with patch.object(sys, "argv", activation), self.assertRaises(SystemExit) as stopped:
                deploy.main()
            self.assertEqual(stopped.exception.code, 1)
            github.assert_not_called()
            checkout.side_effect = None
            upstream.side_effect = ValueError("No AGNOS mirror served the signed bytes")
            with (
                patch.object(sys, "argv", activation), self.assertRaises(SystemExit) as stopped,
                patch.object(deploy, "signed_factory_installer"), patch.object(deploy, "bundled_stack", return_value=b"stack"),
            ):
                deploy.main()
            self.assertEqual(stopped.exception.code, 1)
            upstream.assert_called_with(publication)
            github.return_value.activate.assert_not_called()

    def test_immutable_release_verifies_existing_asset_and_pointer_uses_compare_and_swap(self):
        class FixtureGithub(Github):
            def __init__(self):
                super().__init__("StarPilotHQ/flash", "main")
                self.calls = []
                self.assets = []

            def command(self, *args, **kwargs):
                self.calls.append(args)
                if args[1] == "view":
                    return {"databaseId": 12}
                raise AssertionError("Unexpected attempt to upload existing asset")

            def api(self, path, method="GET", body=None, allow_missing=False):
                self.calls.append((method, path, body))
                if path == "releases/12":
                    return {"id": 12, "draft": False, "assets": self.assets}
                if path.startswith("git/ref/heads/"):
                    return {"object": {"sha": "abc"}}
                if method == "GET" and path.startswith("contents/"):
                    return {"sha": "old-blob", "content": "e30="}
                if method == "PUT":
                    return {"commit": {}}
                raise AssertionError(path)

        from .deploy import File
        fixture = FixtureGithub()
        asset = File(Path("checkout.pack"), "checkout.pack", 5, "a" * 64)
        fixture.assets.append({"name": asset.name, "size": asset.size, "digest": "sha256:" + asset.sha256,
                               "state": "uploaded"})
        fixture.asset_release("gc-file-" + asset.sha256, (asset,))
        fixture.assets[0]["digest"] = "sha256:" + "b" * 64
        with self.assertRaisesRegex(ValueError, "Immutable asset mismatch"):
            fixture.asset_release("gc-file-" + asset.sha256, (asset,))
        fixture.activate("stable", {"revision": "a" * 40})
        method, path, payload = fixture.calls[-1]
        self.assertEqual((method, path), ("PUT", "contents/ground-control/channels/stable.json"))
        self.assertEqual(payload["sha"], "old-blob")
