"""Exercise the pinned AGNOS slot tool with disposable GPT images."""

import argparse
import fcntl
import hashlib
import io
import json
import os
import struct
import subprocess
import tempfile
from contextlib import ExitStack, redirect_stderr
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from ground_control import slots
from ground_control.release import require

from .boot_image import MAX_ABCTL_BYTES, verify_slot_tool

DISKS = {
    "/dev/sdb": ("xbl_a", "xbl_config_a"),
    "/dev/sdc": ("xbl_b", "xbl_config_b"),
    "/dev/sde": ("boot_a", "boot_b", "abl_a", "abl_b", "persist"),
}


class SlotFixture:
    def __init__(self, directory, sector_size, original):
        self.disk_paths = {device: directory / Path(device).name for device in DISKS}
        self.sector_size = sector_size
        self.original = original
        self.running = original
        self.target = "b" if original == "a" else "a"
        self.lun = "ab".index(original) + 1
        self.fail_lun_write = False
        self.fail_primary_write = False
        self.ufs = object()
        for device, names in DISKS.items():
            disk = self.disk_paths[device]
            with disk.open("wb") as image:
                image.truncate(16 * 1024**2)
            table = "label: gpt\n" + "".join(f'size=1MiB, name="{name}"\n' for name in names)
            subprocess.run(["sfdisk", "--quiet", "--sector-size", str(sector_size), disk],
                           input=table, text=True, check=True)
        self.entries = {device: self.partition_entries(device) for device in DISKS}
        for device, entries in self.entries.items():
            with self.disk_paths[device].open("r+b") as disk:
                for entry in entries:
                    disk.seek(entry["start"] * sector_size)
                    disk.write(f'Ground Control fixture {entry["name"]}\n'.encode())

    def partition_entries(self, device):
        table = subprocess.check_output([
            "sfdisk", "--json", "--sector-size", str(self.sector_size), self.disk_paths[device],
        ])
        return json.loads(table)["partitiontable"]["partitions"]

    def payload_digests(self):
        digests = {}
        for device, entries in self.entries.items():
            with self.disk_paths[device].open("rb") as disk:
                for entry in entries:
                    disk.seek(entry["start"] * self.sector_size)
                    digests[entry["name"]] = hashlib.sha256(disk.read(entry["size"] * self.sector_size)).digest()
        return digests

    def ioctl(self, device, request, data, mutate=False):
        if request == 0x1268:
            return struct.pack("=I", self.sector_size)
        if request == slots.BLKGETSIZE64:
            fd = device if isinstance(device, int) else device.fileno()
            return struct.pack("=Q", os.fstat(fd).st_size)
        require(request == 0x5388 and mutate, "Unexpected fixture ioctl")
        opcode, attribute, length, value = struct.unpack("<IBxHI", data)
        require((attribute, length) == (0, 4), "Unexpected UFS boot-LUN query")
        if opcode == 4:
            require(device is self.ufs and value in (1, 2), "Unexpected UFS boot-LUN write")
            if self.fail_lun_write:
                raise OSError("Fixture interrupted the UFS LUN write")
            self.lun = value
        else:
            require(opcode == 3, "Unexpected UFS opcode")
        struct.pack_into("<I", data, 8, self.lun)
        return 0

    def configure(self, tool, stack):
        real_gpt = tool.GPT
        real_write_copy = real_gpt.write_copy
        interfaces = SimpleNamespace(LOCK_EX=fcntl.LOCK_EX, LOCK_SH=fcntl.LOCK_SH,
                                     flock=fcntl.flock, ioctl=self.ioctl)

        def gpt(context, path, writable=False):
            return real_gpt(context, self.disk_paths[path], writable)

        def write_copy(table, lba):
            if self.fail_primary_write and lba == 1 and Path(table.f.name) == self.disk_paths["/dev/sde"]:
                raise OSError("Fixture interrupted the primary boot GPT write")
            real_write_copy(table, lba)

        def invoke(command, target=None):
            args = ["abctl", command]
            if target is not None:
                args.append(str("ab".index(target)))
            with patch("sys.argv", args), redirect_stderr(io.StringIO()) as errors:
                status = tool.main()
            require(status == 0, f"AGNOS slot tool returned {status}: {errors.getvalue().strip()}")

        for owner, changes in (
            (tool, dict(GPT=gpt, boot_slot=lambda: self.running, open_ufs_sg=lambda _: self.ufs, fcntl=interfaces)),
            (real_gpt, dict(write_copy=write_copy)),
            (slots, dict(BOOT_DISK=self.disk_paths["/dev/sde"], UFS_BOOT_LUN=self.disk_paths["/dev/sdb"],
                         running_slot=lambda: self.running, fcntl=interfaces, abctl=invoke)),
        ):
            stack.enter_context(patch.multiple(owner, **changes))

def exercise(code, sector_size, original, interruption=None):
    tool = ModuleType("agnos_abctl")
    exec(code, tool.__dict__)
    with tempfile.TemporaryDirectory(prefix="ground-control-gpt-") as directory, ExitStack() as stack:
        fixture = SlotFixture(Path(directory), sector_size, original)
        fixture.configure(tool, stack)
        before = fixture.payload_digests()
        slots.mark_successful(original)
        slots.make_unbootable(fixture.target, lambda: None)
        require(slots.successful(original) and slots.selected_slot() == original, "Initial slot lost boot success")
        if interruption:
            fixture.fail_primary_write = interruption == "gpt"
            fixture.fail_lun_write = interruption == "lun"
            try:
                slots.select(fixture.target, lambda: None)
            except ValueError as error:
                if str(error) != "Inactive slot activation could not be verified":
                    raise
            else:
                raise ValueError("Activation accepted an incomplete slot update")
            require(slots.selected_slot() == original, "Interrupted activation changed the selected LUN")
            flags = [bool(copy[fixture.target] & slots.ACTIVE) for copy in slots.read_flags()]
            require(flags == [interruption == "lun", True], "The interruption left unexpected GPT copies")
            slots.verify_activation_retry(fixture.target)
            fixture.fail_primary_write = False
            fixture.fail_lun_write = False
            slots.make_unbootable(fixture.target, lambda: None)
        slots.select(fixture.target, lambda: None)
        fixture.running = fixture.target
        slots.mark_successful(fixture.target)
        require(slots.successful(fixture.target), "Target success did not survive GPT readback")
        require(slots.successful(original), "Slot transition lost the original boot success")
        require(all(flags[original] & slots.PRIORITY == 1 << 48 for flags in slots.read_flags()),
                "Slot transition changed the original fallback priority")
        types = {entry["name"]: entry["type"].lower() for entry in fixture.partition_entries("/dev/sde")}
        require((types[f"boot_{fixture.target}"], types[f"boot_{original}"]) == tool.TYPES["boot"],
                "Slot transition saved unexpected boot type GUIDs")
        require(fixture.payload_digests() == before, "Slot tool changed partition payload data")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("abctl", type=Path)
    args = parser.parse_args()
    with args.abctl.open("rb") as source:
        data = source.read(MAX_ABCTL_BYTES + 1)
    verify_slot_tool(data)
    code = compile(data, str(args.abctl), "exec")
    for sector_size in (512, 4096):
        for original in ("a", "b"):
            for interruption in (None, "gpt", "lun"):
                exercise(code, sector_size, original, interruption)
    print("Pinned AGNOS slot tool passed both slot directions, both sector sizes and interrupted GPT and UFS activation")


if __name__ == "__main__":
    main()
