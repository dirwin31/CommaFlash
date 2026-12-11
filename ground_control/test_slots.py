import struct
import tempfile
import unittest
import zlib
from unittest.mock import Mock, patch

from . import slots
from .slots import SUCCESS, UNBOOTABLE, boot_flags


class SlotFlagsTests(unittest.TestCase):
    def test_slot_success_must_be_recorded_in_both_gpt_copies(self):
        with patch.object(slots, "read_flags") as read:
            read.return_value = ({"b": SUCCESS}, {"b": 0})
            self.assertFalse(slots.successful("b"))
            read.return_value = ({"b": SUCCESS}, {"b": SUCCESS | UNBOOTABLE})
            self.assertFalse(slots.successful("b"))
            read.return_value = ({"b": SUCCESS}, {"b": SUCCESS})
            self.assertTrue(slots.successful("b"))

    def test_a_new_writer_stops_slot_flag_changes(self):
        for write in (slots.make_unbootable, slots.select):
            with (
                self.subTest(operation=write.__name__),
                patch.object(slots, "running_slot", return_value="a"),
                patch.object(slots, "selected_slot", return_value="a"),
                patch.object(slots, "abctl") as abctl,
            ):
                guard = Mock(side_effect=ValueError("Something started writing"))
                with self.assertRaisesRegex(ValueError, "Something started writing"):
                    write("b", guard)
                guard.assert_called_once_with()
                abctl.assert_not_called()

    def test_activation_retry_requires_disabled_or_fresh_flags_in_both_copies(self):
        fresh = slots.PRIORITY | slots.ACTIVE | slots.RETRIES
        for primary, backup in ((UNBOOTABLE, UNBOOTABLE), (UNBOOTABLE, fresh), (fresh, fresh)):
            with patch.object(slots, "read_flags", return_value=({"b": primary}, {"b": backup})):
                slots.verify_activation_retry("b")
        for changed in (fresh & ~(1 << 51), fresh | SUCCESS, fresh | UNBOOTABLE, 0):
            with patch.object(slots, "read_flags", return_value=({"b": fresh}, {"b": changed})):
                with self.assertRaisesRegex(ValueError, "flags differ from the activation request"):
                    slots.verify_activation_retry("b")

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
