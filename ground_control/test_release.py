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
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import Mock, call, patch

from .publish import image_descriptor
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
            descriptor.update(recovery=True, minimum_installer=2)
            manifest.write_text(json.dumps(descriptor))
            subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", private,
                            "-in", manifest, "-out", signature], check=True)
            pinned = PinnedRelease.verify(manifest.read_bytes(), signature.read_bytes(), public, "stable", "comma tici")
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
