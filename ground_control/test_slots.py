import struct
import tempfile
import unittest
import zlib

from .slots import SUCCESS, UNBOOTABLE, boot_flags


class SlotFlagsTests(unittest.TestCase):
    def test_checked_gpt_reads_both_boot_flags(self):
        sector = 4096
        with tempfile.TemporaryFile() as disk:
            disk.truncate(3 * sector)
            entries = bytearray(256)
            for offset, label, flags in ((0, "boot_a", SUCCESS), (128, "boot_b", UNBOOTABLE)):
                entries[offset] = 1
                struct.pack_into("<Q72s", entries, offset + 48, flags, label.encode("utf-16le"))
            header = bytearray(sector)
            struct.pack_into("<8sIII", header, 0, b"EFI PART", 0x10000, 92, 0)
            struct.pack_into("<QIII", header, 72, 2, 2, 128, zlib.crc32(entries))
            struct.pack_into("<I", header, 16, zlib.crc32(header[:92]))
            disk.seek(sector)
            disk.write(header + entries)
            disk.flush()
            self.assertEqual(boot_flags(disk.fileno(), sector, 1), {"a": SUCCESS, "b": UNBOOTABLE})
            disk.seek(2 * sector)
            disk.write(b"\0")
            disk.flush()
            with self.assertRaisesRegex(ValueError, "entry checksum mismatch"):
                boot_flags(disk.fileno(), sector, 1)
