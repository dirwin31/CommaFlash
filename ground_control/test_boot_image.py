import gzip
import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from .recovery import boot_image, modem
from .recovery.boot_image import HEADER, KEEP_INITRAMFS, SIGNATURE_BYTES, SKIP_INITRAMFS, align

PAGE = 4096


class BootImageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.key = self.root / "key.pem"
        subprocess.run(["openssl", "genrsa", "-out", self.key, "2048"], check=True, capture_output=True)
        self.ramdisk = self.root / "ramdisk.gz"
        self.ramdisk.write_bytes(gzip.compress(b"ramdisk"))

    def base(self, kernel):
        header = HEADER.pack(b"ANDROID!", len(kernel), 0x80000, 0, 0, 0, 0, 0x100, PAGE, 0, 0)
        data = header.ljust(PAGE, b"\0") + kernel.ljust(align(len(kernel), PAGE), b"\0") + bytes(SIGNATURE_BYTES)
        path = self.root / "boot"
        path.write_bytes(data)
        return path, hashlib.sha256(data).hexdigest()

    def build(self, kernel):
        output = self.root / "recovery-boot"
        boot_image.build(*self.base(kernel), self.ramdisk, 0x86000000, self.key, output, 64 * 1024**2)
        return output.read_bytes()

    def test_the_kernel_keeps_the_ramdisk_the_bootloader_asks_it_to_skip(self):
        kernel = b"code" + SKIP_INITRAMFS + b"more code"
        built = self.build(kernel)
        patched = built[PAGE:PAGE + len(kernel)]
        self.assertEqual(patched, b"code" + KEEP_INITRAMFS + b"more code")
        image_id = hashlib.sha1()
        for component in (patched, self.ramdisk.read_bytes(), b""):
            image_id.update(component)
            image_id.update(len(component).to_bytes(4, "little"))
        self.assertEqual(built[576:596], image_id.digest())

    def test_refuses_a_kernel_it_cannot_patch_and_a_ramdisk_the_bootloader_rejects(self):
        for kernel in (b"no such option", SKIP_INITRAMFS * 2):
            with self.subTest(kernel=kernel), self.assertRaisesRegex(ValueError, "keep its ramdisk"):
                self.build(kernel)
        with patch.object(boot_image, "MAX_RAMDISK_BYTES", 8), self.assertRaisesRegex(ValueError, "size limit"):
            self.build(SKIP_INITRAMFS)


class SystemPathTests(unittest.TestCase):
    def test_persist_mount_supports_the_stock_squashfs_without_replaying_ext4(self):
        device = Path("/dev/sda2")
        for filesystem, options in (("squashfs", "ro,nosuid,nodev,noexec"),
                                    ("ext4", "ro,nosuid,nodev,noexec,noload")):
            with (self.subTest(filesystem=filesystem), patch.object(modem, "EFS", ()),
                  patch.object(modem.Path, "mkdir"), patch.object(modem.Path, "exists", return_value=False),
                  patch.object(modem.os.path, "ismount", return_value=False),
                  patch.object(modem.os.path, "lexists", return_value=True),
                  patch.object(modem, "blkid", return_value=filesystem), patch.object(modem, "mount") as mount):
                modem.prepare_kernel({"persist": device})
                mount.assert_called_once_with("-t", filesystem, "-o", options, device, Path("/persist"))

    def test_links_resolve_inside_the_mounted_system(self):
        with tempfile.TemporaryDirectory() as work:
            system = Path(work)
            (system / "usr/lib/real").mkdir(parents=True)
            (system / "usr/lib/real/library").write_bytes(b"from the system partition")
            (system / "lib").symlink_to("usr/lib")
            (system / "usr/lib/alias").symlink_to("/lib/real/library")
            (system / "usr/lib/loop").symlink_to("loop")
            self.assertEqual(modem.within(system, "/lib/alias"), system / "usr/lib/real/library")
            with self.assertRaisesRegex(ValueError, "Could not follow"):
                modem.within(system, "/lib/loop")
