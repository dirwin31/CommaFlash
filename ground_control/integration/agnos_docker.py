"""Import a complete ARM64 AGNOS system partition as a local Docker image."""

import argparse
import hashlib
import subprocess
from pathlib import Path

SHA_LABEL = "org.starpilot.agnos.system-sha256"
EXTRACT = """mkdir /stock
mount -t ext4 -o ro,noload,loop /system.img /stock
trap 'umount /stock' EXIT
test -f /stock/AGNOS
test -s /stock/VERSION
tar --numeric-owner --xattrs --xattrs-include='*' --acls --one-file-system -C /stock -cf - .
"""


def build(system, tag, expected_sha256=None):
    system = system.resolve(strict=True)
    if not system.is_file():
        raise ValueError("Use an expanded AGNOS system image file")
    with system.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("The AGNOS image differs from the expected raw SHA-256")
    label = '{{index .Config.Labels "' + SHA_LABEL + '"}}'
    existing = subprocess.run(["docker", "image", "inspect", "--format", label, tag], capture_output=True, text=True)
    if existing.returncode == 0 and existing.stdout.strip() == digest:
        return

    extract = ["docker", "run", "--rm", "--platform", "linux/arm64", "--privileged", "--network", "none",
               "--mount", f"type=bind,src={system},dst=/system.img,readonly", "ground-control-builder", "sh", "-ec", EXTRACT]
    with subprocess.Popen(extract, stdout=subprocess.PIPE) as image:
        imported = subprocess.run(["docker", "import", "--platform", "linux/arm64", "--change",
                                   f"LABEL {SHA_LABEL}={digest}", "-"], stdin=image.stdout, capture_output=True, text=True)
        image.stdout.close()
        if image.wait() != 0:
            raise ValueError("Could not archive the complete AGNOS filesystem")
        if imported.returncode != 0:
            raise ValueError(f"Docker could not import AGNOS: {imported.stderr.strip()}")
    image_id = imported.stdout.strip()
    subprocess.run(["docker", "run", "--rm", "--network", "none", image_id, "/bin/sh", "-ec",
                    "test -f /AGNOS; test -s /VERSION; test -u /usr/bin/sudo; "
                    "test -x /usr/local/venv/bin/python3; test -x /sbin/init"], check=True)
    subprocess.run(["docker", "tag", image_id, tag], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("system", type=Path, help="expanded AGNOS system partition image")
    parser.add_argument("--tag", default="ground-control-agnos-stock:local")
    parser.add_argument("--sha256", help="expected raw SHA-256 from the signed release")
    args = parser.parse_args()
    try:
        build(args.system, args.tag, args.sha256)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")
    print(args.tag)


if __name__ == "__main__":
    main()
