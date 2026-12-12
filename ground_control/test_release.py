"""Regression checks for signed staging and the offline checkout contract."""

import fcntl
import hashlib
import io
import json
import lzma
import os
import struct
import subprocess
import tempfile
import unittest
import zipfile
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import Mock, call, patch

from .publish import image_descriptor, publish
from .recovery import wifi_cache
from .recovery.provision import PinnedRelease
from .release import (
    PARTITIONS, Image, expand_image, git, materialize_checkout, stage_release, tree_budget, verify_descriptor,
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def artifact(data):
    return {"urls": ["https://example.org/artifact"], "size": len(data), "sha256": sha(data)}


class ReleaseTests(unittest.TestCase):
    def test_release_producer_tries_fallback_after_truncated_response(self):
        class TruncatedReply(io.BytesIO):
            def read(self, _size):
                raise IncompleteRead(b"partial", 32)

        raw = b"fixture boot image"
        compressed = lzma.compress(raw)
        primary = "https://primary.example.org/boot.xz"
        fallback = "https://fallback.example.org/boot.xz"
        entry = {
            "url": primary, "fallback_urls": [fallback], "has_ab": True, "sparse": False,
            "hash": sha(raw), "hash_raw": sha(raw), "size": len(raw),
        }
        opener = Mock()
        opener.open.side_effect = [TruncatedReply(), io.BytesIO(compressed)]
        with tempfile.TemporaryDirectory() as work, patch("ground_control.publish.urllib.request.build_opener",
                                                          return_value=opener):
            descriptor = image_descriptor("boot", entry, Path(work))
        self.assertEqual(opener.open.call_args_list, [call(primary, timeout=30), call(fallback, timeout=30)])
        self.assertEqual((descriptor["size"], descriptor["sha256"]), (len(compressed), sha(compressed)))

    def test_recovery_publication_requires_a_restoring_settings_handoff(self):
        patches = Path(__file__).with_name("integration")

        def settings(name):
            lines = (patches / name).read_text().splitlines()
            start = lines.index("+++ b/openpilot/starpilot/ground_control.py") + 2
            return "".join(line[1:] + "\n" for line in lines[start:])

        current = settings("starpilot-settings.patch")
        restore = ('"--property=ExecStopPost=-/bin/sh -c \'/usr/bin/systemctl reset-failed comma.service; '
                   'exec /usr/bin/systemctl --no-block --job-mode=fail start comma.service\'",')
        self.assertIn(restore, current)
        self.assertEqual(settings("starpilot-settings-testing.patch"), current)
        cases = {
            current: "does not declare an AGNOS version",
            # Each earlier handoff left StarPilot stopped or the button dead after one use.
            current.replace(restore, ""): "restore StarPilot",
            current.replace(restore, '"--property=OnSuccess=comma.service", "--property=OnFailure=comma.service",'):
                "restore StarPilot",
            current.replace("/usr/bin/systemctl reset-failed comma.service; ", ""): "restore StarPilot",
        }
        files = {
            "launch_chffrplus.sh": 'function ground_control_trial {\n}\n'
                                   'if ! ground_control_trial && [ -f "${DIR}/.overlay_init" ]; then :; fi\n'
                                   'if ! ground_control_trial && ! "$DIR/scripts/install_boot_logo.sh"; then :; fi\n',
            "launch_env.sh": "",
            "openpilot/selfdrive/ui/ui.py": "after_trial_frame\n",
            "openpilot/system/manager/process_config.py":
                'trial_updates_allowed()\n"openpilot.selfdrive.pandad.pandad", panda_start_allowed\n',
            "openpilot/selfdrive/pandad/pandad.py": "def main() -> None:\n  if not trial_updates_allowed():\n    return\n",
            "openpilot/starpilot/ground-control-installer": "fixture\n",
        }
        for source_text, error in cases.items():
            with self.subTest(error=error), tempfile.TemporaryDirectory() as work:
                source = Path(work, "source")
                source.mkdir()
                git(source, "init", "-q", "--template=")
                git(source, "checkout", "-qb", "stable")
                git(source, "remote", "add", "origin", "https://github.com/StarPilotHQ/StarPilot.git")
                for name, text in {**files, "openpilot/starpilot/ground_control.py": source_text}.items():
                    (source / name).parent.mkdir(parents=True, exist_ok=True)
                    (source / name).write_text(text)
                (source / "openpilot/starpilot/ground-control-installer").chmod(0o755)
                git(source, "add", ".")
                git(source, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "Fixture")
                (source / ".git/shallow").write_bytes(git(source, "rev-parse", "HEAD"))
                unused = Path(work, "unused")
                with self.assertRaisesRegex(ValueError, error):
                    publish(source, Path(work, "out"), "stable", "https://example.org/releases", unused, unused,
                            ramdisk=unused, boot_signing_key=unused, ramdisk_address=0x86000000)

    def test_signed_descriptor_to_offline_checkout(self):
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            source = directory / "source"
            source.mkdir()
            git(source, "init", "-q", "--template=")
            launcher = source / "launch_openpilot.sh"
            launcher.write_text("#!/bin/sh\n")
            launcher.chmod(0o755)
            git(source, "add", launcher.name)
            git(source, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "Fixture")
            git(source, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                "commit", "--allow-empty", "-qm", "Shallow boundary")
            boundary = git(source, "rev-parse", "HEAD").strip().decode()
            (source / ".git/shallow").write_text(boundary + "\n")
            git(source, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                "commit", "--allow-empty", "-qm", "Local integration")
            revision = git(source, "rev-parse", "HEAD").strip().decode()
            pack = directory / "checkout.pack"
            pack.write_bytes(subprocess.check_output(
                ["git", "-C", source, "pack-objects", "--revs", "--stdout"], input=f"{revision}\n".encode(),
            ))
            size, entries = tree_budget(source, revision)
            def image(raw):
                return {**artifact(lzma.compress(raw)), "sparse": False,
                        "raw_size": len(raw), "raw_sha256": sha(raw), "decoded_sha256": sha(raw)}
            descriptor = {
                "schema": 1, "minimum_installer": 2, "channel": "stable", "revision": revision,
                "agnos_version": "1.2",
                "checkout": {**artifact(pack.read_bytes()), "expanded_size": size, "entries": entries, "shallow": [boundary]},
                "images": {
                    family: {partition: image(f"{family}/{partition}".encode()) for partition in PARTITIONS}
                    for family in ("c3", "main")
                },
            }
            manifest = directory / "release.json"
            signature = directory / "release.sig"
            private = directory / "private.pem"
            public = directory / "public.pem"
            manifest.write_text(json.dumps(descriptor))
            subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", private], check=True)
            subprocess.run(["openssl", "pkey", "-in", private, "-pubout", "-out", public], check=True)
            subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", private,
                            "-in", manifest, "-out", signature], check=True)
            signed = manifest.read_bytes()
            sig = signature.read_bytes()
            release = verify_descriptor(signed, sig, public, "stable", "comma tici")
            self.assertEqual(release.images[2].raw_sha256, sha(b"c3/abl"))
            with self.assertRaisesRegex(ValueError, "channel mismatch"):
                verify_descriptor(signed, sig, public, "testing", "comma tici")
            with self.assertRaisesRegex(ValueError, "signature"):
                verify_descriptor(signed + b" ", sig, public, "stable", "comma tici")
            checkout = directory / "checkout"
            materialize_checkout(pack, release, checkout)
            self.assertEqual(git(checkout, "rev-parse", "HEAD").strip().decode(), revision)
            self.assertEqual(git(checkout, "branch", "--show-current").strip(), b"stable")
            self.assertEqual((checkout / ".git/shallow").read_text(), boundary + "\n")
            self.assertEqual((checkout / launcher.name).read_bytes(), launcher.read_bytes())
            for name in PARTITIONS:
                (directory / name).write_bytes(f"c3/{name}".encode())
            completed_archive = directory / "image.xz"
            completed_archive.write_bytes(lzma.compress(b"c3/xbl"))
            orphans = [directory / name for name in (".image.xz-o1rp1l9f", ".system-7654321_")]
            preserved = directory / ".pinned-release-shd78k0_"
            for path in (*orphans, preserved):
                path.write_bytes(b"partial")
                path.chmod(0o600)
            symlink = directory / ".checkout.pack-junk_123"
            symlink.symlink_to(launcher)
            interrupted_checkout = directory / ".checkout-open1234"
            interrupted_checkout.mkdir(mode=0o700)
            (interrupted_checkout / "foreign").symlink_to(source, target_is_directory=True)
            (interrupted_checkout / "partial-object").write_bytes(b"partial")
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    stage_release(directory, release)
                self.assertTrue(all(path.exists() for path in orphans))
                self.assertTrue(interrupted_checkout.is_dir())
                self.assertTrue(completed_archive.is_file())
            finally:
                os.close(fd)
            stage_release(directory, release, progress=lambda *_: self.fail("Prepared artifacts should be reused"))
            self.assertTrue(all(not path.exists() for path in orphans))
            self.assertFalse(interrupted_checkout.exists())
            self.assertFalse(completed_archive.exists())
            self.assertTrue(source.is_dir())
            self.assertEqual(preserved.read_bytes(), b"partial")
            self.assertTrue(symlink.is_symlink())
            self.assertEqual(symlink.read_bytes(), (checkout / launcher.name).read_bytes())
            completed_archive.symlink_to(launcher)
            with self.assertRaisesRegex(ValueError, "Unsafe compressed image workspace"):
                stage_release(directory, release)
            self.assertTrue(completed_archive.is_symlink())
            completed_archive.unlink()
            (checkout / launcher.name).write_text("modified")
            with self.assertRaisesRegex(ValueError, "unexpected files or changes"):
                stage_release(directory, release)

            with self.assertRaisesRegex(ValueError, "does not contain"):
                PinnedRelease.verify(signed, sig, public, "stable", "comma tici")
            stack = b"stock Wi-Fi fixture"
            descriptor.update(recovery=True, minimum_installer=2, wifi_stack_sha256=sha(stack))
            manifest.write_text(json.dumps(descriptor))
            subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", private,
                            "-in", manifest, "-out", signature], check=True)
            pinned = PinnedRelease.verify(manifest.read_bytes(), signature.read_bytes(), public, "stable", "comma tici")
            installer = checkout / "openpilot/starpilot/ground-control-installer"
            installer.parent.mkdir(parents=True)
            with zipfile.ZipFile(installer, "w") as archive:
                archive.writestr(wifi_cache.ASSET, stack)
            with patch.object(wifi_cache, "trusted_file", side_effect=lambda path, _: path.read_bytes()):
                wifi_cache.store(directory, checkout, pinned)
                self.assertEqual(wifi_cache.load(directory, public, "comma tici"), stack)
                path = directory / wifi_cache.CACHE_FILE
                data = path.read_bytes()
                for offset in (5, -1):
                    corrupt = bytearray(data)
                    corrupt[offset] ^= 1
                    path.write_bytes(corrupt)
                    with self.assertRaisesRegex(ValueError, "signature verification failed|digest mismatch"):
                        wifi_cache.load(directory, public, "comma tici")
            pin_path = directory / "pinned"
            pinned.save(pin_path)
            self.assertEqual(PinnedRelease.read(pin_path, public, "stable", "comma tici"), pinned)
            with self.assertRaisesRegex(ValueError, "channel mismatch"):
                PinnedRelease.read(pin_path, public, "testing", "comma tici")

    def test_sparse_hashes_and_extent_boundaries(self):
        raw = b"\0" * 4096 + b"abcd" * 1024
        sparse = (struct.pack("<I4H4I", 0xED26FF3A, 1, 0, 28, 12, 4096, 2, 2, 0)
                  + struct.pack("<2H2I", 0xCAC1, 0, 1, 4108) + raw[:4096]
                  + struct.pack("<2H2I", 0xCAC2, 0, 1, 16) + b"abcd")
        compressed = lzma.compress(sparse)
        image = Image.parse("system", {**artifact(compressed), "sparse": True, "raw_size": len(raw),
                                      "raw_sha256": sha(raw), "decoded_sha256": sha(sparse)})
        with tempfile.TemporaryDirectory() as work:
            archive = Path(work, "image.xz")
            target = Path(work, "system")
            archive.write_bytes(lzma.compress(sparse + b"trailing"))
            with self.assertRaisesRegex(ValueError, "Trailing"):
                expand_image(archive, image, target)
            self.assertFalse(target.exists())
            archive.write_bytes(compressed)
            expand_image(archive, image, target)
            self.assertEqual(target.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
