import os
import unittest
from dataclasses import replace
from pathlib import Path

from .partitions import Partition, validate_target
from .release import Image


class PartitionTests(unittest.TestCase):
    def test_partition_capacity_mount_and_overlap(self):
        target = Partition(Path("/dev/boot_b"), os.makedev(8, 1), Path("/sys/dev/disk"), "boot_b", 4096, 8192)
        image = Image("boot", None, False, "", 8192, "")
        adjacent = replace(target, device=os.makedev(8, 2), start=4096 + 8192, label="userdata")
        validate_target(target, image, [target, adjacent], set())
        with self.assertRaisesRegex(ValueError, "mounted"):
            validate_target(target, image, [target, adjacent], {"8:1"})
        with self.assertRaisesRegex(ValueError, "overlaps"):
            validate_target(target, image, [target, replace(adjacent, start=8192)], set())
        with self.assertRaisesRegex(ValueError, "geometry"):
            validate_target(target, image, [replace(target, label="persist")], set())
        with self.assertRaisesRegex(ValueError, "capacity"):
            validate_target(target, replace(image, raw_size=8193), [target, adjacent], set())
