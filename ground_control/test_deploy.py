import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from . import deploy
from .deploy import COMMON_CHECKS, INSTALL_CHECKS, POWER_CUTS, RECOVERY_CHECKS, Github, collect, qualify
from .release import Artifact, MODELS, PARTITIONS

BASE = "https://flash.example.org/ground-control"


def sha(data):
    return hashlib.sha256(data).hexdigest()


class DeploymentTests(unittest.TestCase):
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
            with self.assertRaisesRegex(ValueError, "qualification must match"):
                qualify(publication, {})
            legacy = {**pointer, "models": {
                model: {"slots": ["a", "b"], "entry_points": ["factory", "settings"],
                        "checks": {check: True for check in COMMON_CHECKS | RECOVERY_CHECKS}}
                for model in MODELS
            }}
            qualify(replace(publication, recovery=False), legacy)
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
            command = [sys.executable, "-m", "ground_control.deploy", directory, "--channel", "stable",
                       "--base", BASE, "--public-key", public, "--qualification", report]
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

    def test_serving_dry_run_and_activation_wait_for_upstream_bytes(self):
        publication = deploy.Publication("a" * 40, "b" * 64, {}, {}, False, {})
        args = ["deploy", "candidate", "--channel", "stable", "--base", BASE, "--public-key", "public.pem"]
        with (
            patch.object(deploy, "collect", return_value=publication),
            patch.object(deploy, "verify_serving") as serving,
            patch.object(deploy, "verify_upstream") as upstream,
            patch.object(deploy, "verify_current_revision"),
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
            github.assert_not_called()
            upstream.side_effect = ValueError("No AGNOS mirror served the signed bytes")
            with patch.object(sys, "argv", [*args, "--upload", "--activate", "--qualification", "report.json",
                                          "--repo", "StarPilotHQ/flash"]):
                with self.assertRaises(SystemExit) as stopped:
                    deploy.main()
                self.assertEqual(stopped.exception.code, 1)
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
