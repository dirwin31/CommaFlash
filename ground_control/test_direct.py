"""Exercise GitHub recovery against small Git packs, XZ streams and disposable volumes."""

import base64
import hashlib
import io
import itertools
import json
import lzma
import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from . import direct, github_source as github, userdata
from .download_check import StockImage
from .recovery.cancel import Cancellation, InstallCancelled
from .recovery.options import Options, derive_key, valid_field
from .release import PARTITIONS, git
from .test_download_check import manifest, response
from .transaction import BootState


class SourceTests(unittest.TestCase):
    def test_setup_cannot_start_fork_before_reboot(self):
        with self.assertRaises(ValueError):
            direct.launcher("bad")
        script = direct.launcher("a"*36)
        self.assertLess(script.index(b"sleep infinity"), script.index(b"launch_openpilot.sh"))
        subprocess.run(["bash", "-n"], input=script, check=True)

    def test_pending_including_malformed_markers_blocks_recovery(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "is_mount", return_value=True):
            cache = Path(tmp)
            directory = cache / "ground-control"
            directory.mkdir()
            for value in (b"", b"invalid", b"trial-b\n"):
                (directory / "pending").write_bytes(value)
                with self.assertRaisesRegex(ValueError, "pending"):
                    direct.check_cache(cache, cache.stat().st_dev)

    def test_rules(self):
        for options in (Options(False), Options(install=True), Options(ssh="user"), Options(owner="x--x"),
                        Options(branch="other"), Options(owner="abc", branch="a/../x"), Options(erase=True, ssid="x")):
            with self.subTest(options=options), self.assertRaises(ValueError):
                options.validate()
        self.assertFalse(valid_field("ssid", "é" * 17))
        self.assertFalse(valid_field("key", "z" * 64))
        self.assertTrue(valid_field("branch", "topic/feature-v1"))
        self.assertEqual(derive_key("IEEE", "password"),
                         "f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e")

    def test_bootloader_and_pinned_ref(self):
        def fetch(url, **kwargs):
            if url.endswith("repos/tester/openpilot"):
                return response(b'{"full_name":"tester/renamed","private":false}')
            if "/git/ref/" in url:
                ref = "refs/heads/" + url.split("/heads/")[1]
                return response(json.dumps(dict(ref=ref, object=dict(type="commit", sha="a"*40))).encode())
            self.assertIn("/" + "a"*40 + "/", url)
            if url.endswith("launch_env.sh"):
                return response(b"export AGNOS_VERSION=20.8.4")
            family = "c3" if "-c3." in url else "main"
            if bad and "tester/renamed" in url:
                family = "wrong"
            return response(json.dumps(manifest(family)).encode())

        opener = Mock()
        opener.open.side_effect = fetch
        options = Options(owner="tester", branch="test/dev")
        bad = False
        for model in ("comma tici", "comma tizi", "comma mici"):
            source = github.resolve(opener, options, model)
            self.assertEqual(source.repo, "tester/renamed")
            self.assertEqual(source.version, "20.8.4")
            self.assertEqual(len(source.images), 7)
        bad = True
        with self.assertRaisesRegex(ValueError, "bootloader"):
            github.resolve(opener, options, "comma tici")

    def test_comma_chain_and_suffixed_version(self):
        def rows(hashes):
            data = manifest("main")
            for row in data:
                if row["name"] in PARTITIONS[:5]:
                    row["hash_raw"] = hashes[PARTITIONS.index(row["name"])]
            return response(json.dumps(data).encode())

        def fetch(url, **kwargs):
            if url.endswith("repos/tester/openpilot"):
                return response(b'{"full_name":"tester/openpilot","private":false}')
            if "/git/ref/" in url:
                ref = "refs/heads/" + url.split("/heads/")[1]
                return response(json.dumps(dict(ref=ref, object=dict(type="commit", sha="a"*40))).encode())
            if url.endswith("launch_env.sh"):
                return response(b'  export AGNOS_VERSION="20.8-sunnypilot.1"')
            if "tester" in url:
                return rows(github.COMMA)
            return response(json.dumps(manifest("c3" if "-c3." in url else "main")).encode())

        opener = Mock()
        opener.open.side_effect = fetch
        options = Options(owner="tester", branch="staging")
        for model in ("comma tizi", "comma mici"):
            self.assertEqual(github.resolve(opener, options, model).version, "20.8-sunnypilot.1")
        with self.assertRaisesRegex(ValueError, "bootloader"):
            github.resolve(opener, options, "comma tici")

    def test_new_comma_bootloader_needs_no_code_change(self):
        def fetch(url, **kwargs):
            if url.endswith("repos/tester/openpilot"):
                return response(b'{"full_name":"tester/openpilot","private":false}')
            if "/git/ref/" in url:
                ref = "refs/heads/" + url.split("/heads/")[1]
                branches.append(url)
                return response(json.dumps(dict(ref=ref, object=dict(type="commit", sha="a"*40))).encode())
            if url.endswith("launch_env.sh"):
                return response(b"export AGNOS_VERSION=99.1")
            if "tester" in url or "commaai" in url:
                return response(json.dumps(manifest("future")).encode())
            return response(json.dumps(manifest("c3" if "-c3." in url else "main")).encode())

        opener = Mock()
        opener.open.side_effect = fetch
        for model in ("comma tici", "comma tizi", "comma mici"):
            branches = []
            github.resolve(opener, Options(owner="tester", branch="staging"), model)
            self.assertTrue(branches[-1].endswith("commaai/openpilot/git/ref/heads/release-" + model.split()[-1]))

    def test_git_lfs(self):
        payload = b"#!/bin/sh\n" + bytes(2000)
        oid = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp).resolve()
            git(tree, "init", "-q")
            (tree / ".gitattributes").write_text("updater filter=lfs -text\n")
            (tree / ".lfsconfig").write_text("[lfs]\n  url = https://example.com/lfs\n")
            updater = tree / "updater"
            pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(payload)}\n"
            updater.write_text(pointer)
            updater.chmod(0o755)
            git(tree, "add", ".")
            batch = dict(objects=[dict(oid=oid, actions=dict(download=dict(href="https://example.com/o")))])
            opener = Mock()
            opener.open.side_effect = [response(json.dumps(batch).encode()), response(payload[:-1] + b"x")]
            with self.assertRaisesRegex(ValueError, "verification"):
                github.download_lfs(opener, tree, "tester/openpilot", lambda text: None)
            self.assertEqual(updater.read_text(), pointer)
            opener.open.side_effect = [response(json.dumps(batch).encode()), response(payload)]
            github.download_lfs(opener, tree, "tester/openpilot", lambda text: None)
            self.assertEqual(updater.read_bytes(), payload)
            self.assertTrue(os.access(updater, os.X_OK))
            self.assertIn(f"size: {len(payload)}".encode(), git(tree, "ls-files", "--debug", "updater"))
            self.assertEqual(git(tree, "show", ":updater").decode(), pointer)
            self.assertEqual((tree / ".git/lfs/objects" / oid[:2] / oid[2:4] / oid).read_bytes(), payload)

    def test_ssh(self):
        key = "ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes(32)).decode()
        opener = Mock()
        opener.open.return_value = response(json.dumps([{"key": key + " comment"}, {"key": key}]).encode())
        self.assertEqual(github.keys_for(opener, "alice"), (key,))
        opener.open.return_value = response(b'[{"key":"ssh-rsa YWJj"}]')
        with self.assertRaises(ValueError):
            github.keys_for(opener, "alice")

    def test_git_pack_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "src"
            repo.mkdir()
            git(repo, "init", "-q")
            launcher = repo / "launch_openpilot.sh"
            launcher.write_text("#!/bin/sh\nexit 42\n")
            launcher.chmod(0o755)
            git(repo, "add", ".")
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "fixture")
            revision = git(repo, "rev-parse", "HEAD").decode().strip()
            pack = subprocess.check_output(["git", "-C", repo, "pack-objects", "--stdout", "--revs"],
                                           input=(revision + "\n").encode())
            opener = Mock()
            opener.open.return_value = io.BytesIO(b"00000008NAK\n" + pack)
            tree = root / "tree"
            github.checkout(opener, tree, "tester/openpilot", revision, "test/dev", lambda text: None)
            self.assertEqual(git(tree, "branch", "--show-current").strip(), b"test/dev")
            self.assertEqual((tree / launcher.name).read_bytes(), launcher.read_bytes())


@unittest.skipUnless(os.geteuid() == 0 and Path("/proc/self/fdinfo").exists(), "Linux root in disposable Docker")
class VolumeTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.base = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.root, self.cache = self.base / "userdata", self.base / "cache"
        self.root.mkdir()
        self.cache.mkdir()
        (self.root / "old").write_text("keep")
        (self.root / "continue.sh").write_text("old")
        (self.cache / "old").write_text("keep")
        fd = os.open(self.root, userdata.DIRECTORY)
        mounts = {self.root: userdata.Mount(userdata.fd_mount(fd), "", "ext4", "")}
        os.close(fd)

        def mock(obj, name, *args, **kwargs):
            return stack.enter_context(patch.object(obj, name, *args, **kwargs))

        mock(userdata, "DATA", self.root)
        mock(userdata, "mounts_at_userdata", return_value=mounts)
        mock(userdata, "release_update_overlay")
        mock(direct, "volumes", side_effect=lambda *_: nullcontext(self.cache))
        mock(direct, "keep_awake", side_effect=nullcontext)
        mock(direct, "check_cache")
        mock(direct.writers, "require_writers_stopped")
        mock(os, "sync")
        self.inspect = mock(direct, "inspect")
        self.slots = mock(direct, "slots")
        self.boot = self.slots.boot_state.return_value = BootState("a", "a", "a"*36)
        self.layout = mock(direct, "InactivePartitions").return_value
        self.layout.image_matches.return_value = True
        raw = b"AGNOS image"
        digest = hashlib.sha256(raw).hexdigest()
        self.images = tuple(StockImage(name, ("https://example.org/image",), False, digest, len(raw), digest)
                            for name in PARTITIONS)
        compressed = lzma.compress(raw)
        self.opener = mock(direct.urllib.request, "build_opener").return_value
        self.opener.open.side_effect = lambda *a, **kw: response(compressed)

        def checkout(opener, path, *args):
            path.mkdir()
            (path / "launch_openpilot.sh").write_text("test")

        mock(github, "checkout", side_effect=checkout)

    def run_options(self, options, cancellation=None):
        source = github.Source("a"*40, "20.8.3", self.images if options.flash else (), ("key",) if options.ssh else ())
        plan = direct.Plan(options, source, "comma mici", self.boot, "filesystem", False, 123)
        self.inspect.return_value = plan
        return direct.run(plan, Mock(), cancellation or Cancellation(), False)

    def test_matrix(self):
        for flash, erase, install, ssh, wifi in itertools.product((False, True), repeat=5):
            if not erase and (not flash or install or ssh or wifi):
                continue
            with self.subTest(flash=flash, erase=erase, install=install, ssh=ssh, wifi=wifi):
                (self.root / "old").write_text("keep")
                (self.cache / "old").write_text("keep")
                self.layout.reset_mock()
                self.slots.reset_mock()
                options = Options(flash, erase, install, "tester", "topic/v1", "alice" if ssh else "",
                                  "SSID" if wifi else "", "1"*64 if wifi else "")
                self.assertEqual(self.run_options(options), "reboot")
                self.assertEqual(self.layout.write_image.call_count, 7 if flash else 0)
                self.assertEqual(self.slots.select.called, flash)
                self.assertEqual(self.slots.make_unbootable.called, flash)
                for folder in (self.root, self.cache):
                    self.assertEqual((folder / "old").exists(), not erase)
                if erase:
                    self.assertEqual((self.root / "continue.sh").exists(), install)
                    self.assertEqual((self.root / "openpilot").exists(), install)
                    self.assertEqual((self.root / "params/d/GithubUsername").exists(), ssh)
                    profile = self.root / "etc/NetworkManager/system-connections/ground-control.nmconnection"
                    self.assertEqual(profile.exists(), wifi)
                    if wifi:
                        self.assertEqual(profile.stat().st_mode & 0o777, 0o600)
                        self.assertIn("psk=" + "1"*64, profile.read_text())

    def test_cancel_or_download_error_prevents_writes(self):
        cancel = Cancellation()
        cancel.cancel()
        with self.assertRaises(InstallCancelled):
            self.run_options(Options(erase=True), cancel)
        self.opener.open.side_effect = OSError("offline")
        with self.assertRaises(ValueError):
            self.run_options(Options(erase=True))
        self.slots.make_unbootable.assert_not_called()
        self.layout.write_image.assert_not_called()
        self.assertEqual((self.root / "old").read_text(), "keep")

    def test_factory_reset_preserves_cache_and_never_writes_firmware(self):
        options = Options(flash=False, erase=True, factory_reset=True)
        self.assertEqual(self.run_options(options), "reboot")
        self.opener.open.assert_not_called()
        self.slots.make_unbootable.assert_not_called()
        self.slots.select.assert_not_called()
        self.layout.write_image.assert_not_called()
        self.assertFalse((self.root / "continue.sh").exists())
        self.assertFalse((self.root / "old").exists())
        self.assertEqual((self.cache / "old").read_text(), "keep")
        with self.assertRaises(ValueError):
            Options(erase=True, factory_reset=True).validate()

    def test_flash_only_keeps_launcher_and_cache(self):
        self.run_options(Options())
        self.assertEqual((self.root / "continue.sh").read_text(), "old")
        self.assertEqual((self.cache / "old").read_text(), "keep")
        self.slots.select.assert_called_once()
        self.assertEqual(self.slots.select.call_args.args[0], "b")

    def test_readback_failure_stops_before_erase_and_selection(self):
        self.layout.image_matches.return_value = False
        with self.assertRaisesRegex(ValueError, "readback"):
            self.run_options(Options(erase=True))
        self.slots.select.assert_not_called()
        self.assertTrue((self.root / "old").exists())
        self.assertTrue((self.cache / "old").exists())
