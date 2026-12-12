"""Run in the trusted stock ARM64 AGNOS container used for the release."""

import argparse
import tarfile
import tempfile
from pathlib import Path

from ground_control.recovery.modem import copy_stack
from ground_control.recovery.wifi_cache import MAX_STACK, unpack
from ground_control.release import require


def build(output):
    require(Path("/AGNOS").is_file(), "Build the Wi-Fi stack inside the stock AGNOS image")
    with tempfile.TemporaryDirectory() as tmp:
        stack = Path(tmp) / "stack"
        copy_stack(Path("/"), stack)
        with tarfile.open(output, "x:gz") as archive:
            for child in sorted(stack.iterdir()):
                archive.add(child, arcname=child.name)
        require(output.stat().st_size <= MAX_STACK, "Wi-Fi stack exceeds the installer budget")
        unpack(output.read_bytes(), Path(tmp) / "check")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)
