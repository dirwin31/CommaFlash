"""Assemble boot lab inputs with an ephemeral test-only trust key."""

import argparse
import json
import lzma
import random
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

from ground_control.release import CHUNK, MODELS, PARTITIONS, git, tree_budget
from ground_control.test_release import sha

from .runtime import assemble

FIXTURE_ADMISSION = r"""#!/bin/busybox sh
set -eu
test "$(/bin/busybox tr -d '\000' </sys/firmware/devicetree/base/model)" = linux,dummy-virt
/bin/busybox grep -qw ground_control.test_install=1 /proc/cmdline
case "${1:-}" in
    --protocol) printf 'ground-control-admission 2\n';;
    --confirm-trial) printf 'parked external-power\n';;
    '') printf 'parked external-power writers-stopped\n';;
    *) exit 1;;
esac
"""

TRIAL_INIT = """#!/bin/busybox sh
set -eu
export PATH=/bin:/usr/bin:/usr/sbin
export TMPDIR=/run
export PYTHONDONTWRITEBYTECODE=1
test "$(/bin/busybox tr -d '\\000' </sys/firmware/devicetree/base/model)" = linux,dummy-virt
/bin/busybox mount -t ext4 /dev/vda3 /data
/bin/busybox mount -t ext4 /dev/vda4 /cache
/bin/busybox mkdir -m 0700 /run/ground-control-fixture
/bin/busybox chown 1000:1000 /run/ground-control-fixture
if /bin/busybox grep -qw ground_control.test_recordings=1 /proc/cmdline; then
  for attempt in $(/bin/busybox seq 1 10); do
    [ -b /dev/nvme0n1 ] && break
    /bin/busybox sleep 1
  done
  /bin/busybox mount -t ext4 /dev/nvme0n1 /data/media
fi
cd /recovery
/usr/bin/python3 /recovery/test_install.py trial || printf 'GROUND-CONTROL-BOOT install trial-failed\\n'
exec /bin/busybox poweroff -f
"""
TRIAL_UI = """import os
import socket
import stat
import time
from pathlib import Path

def after_trial_frame():
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
        channel.sendto(bytes.fromhex(os.environ["GROUND_CONTROL_TRIAL_TOKEN"]), os.environ["GROUND_CONTROL_TRIAL_SOCKET"])

marker = Path(os.environ["GROUND_CONTROL_TRIAL_SOCKET"]).with_name("complete")
assert not marker.exists()
after_trial_frame()
deadline = time.monotonic() + 10
while not marker.exists() and time.monotonic() < deadline:
    time.sleep(0.05)
status = marker.lstat()
assert stat.S_ISREG(status.st_mode) and status.st_uid == 0 and not status.st_mode & 0o022
assert b"/data/.ground-control/resume.pyz" not in Path("/data/continue.sh").read_bytes()
Path("/run/ground-control-fixture/normal-updates").touch()
"""


def artifact(directory, data):
    digest = sha(data)
    (directory / digest).write_bytes(data)
    return {"urls": [f"https://127.0.0.1:18443/{digest}"], "size": len(data), "sha256": digest}


def image(directory, raw, mirror):
    compressed = artifact(directory, lzma.compress(raw))
    if mirror:
        compressed["urls"].insert(0, compressed["urls"][0] + "?mirror=primary")
    return {
        **compressed, "sparse": False, "raw_size": len(raw),
        "raw_sha256": sha(raw), "decoded_sha256": sha(raw),
    }


def checkout(source, assets):
    source.mkdir()
    git(source, "init", "-q", "--template=")
    launcher = source / "launch_openpilot.sh"
    launcher.write_text("#!/bin/sh\nexec /usr/bin/python3 openpilot/selfdrive/ui/ui.py\n")
    launcher.chmod(0o755)
    (source / "launch_chffrplus.sh").write_text("function ground_control_trial { :; }\n")
    ui = source / "openpilot/selfdrive/ui/ui.py"
    ui.parent.mkdir(parents=True)
    ui.write_text(TRIAL_UI)
    (source / "fixture-data").write_bytes(random.Random(1).randbytes(2 * CHUNK))
    git(source, "add", ".")
    git(source, "-c", "user.name=Boot Test", "-c", "user.email=boot-test@example.org", "commit", "-qm", "Boot fixture")
    revision = git(source, "rev-parse", "HEAD").strip().decode()
    pack = subprocess.check_output(["git", "-C", source, "pack-objects", "--revs", "--stdout"],
                                   input=f"{revision}\n".encode())
    size, entries = tree_budget(source, revision)
    return revision, {**artifact(assets, pack), "expanded_size": size, "entries": entries}


def trial_system(scratch, bundle, assets):
    root = Path(scratch) / "trial-root"
    shutil.copytree(bundle / "root", root, symlinks=True)
    (root / "usr/libexec/ground-control-admission").unlink()
    for name in ("bin", "data", "cache", "dev", "proc", "sys", "run", "sbin"):
        (root / name).mkdir(exist_ok=True)
    shutil.copy2("/usr/bin/busybox", root / "bin/busybox")
    (root / "bin/sh").symlink_to("busybox")
    (root / "AGNOS").touch()
    (root / "VERSION").write_text("1.2\n")
    (root / "etc/passwd").write_text("root:x:0:0:root:/root:/bin/sh\ncomma:x:1000:1000:comma:/data:/bin/sh\n")
    init = root / "sbin/init"
    init.write_text(TRIAL_INIT)
    init.chmod(0o755)
    payload = root / "recovery"
    shutil.copytree(bundle / "payload", payload, symlinks=True)
    with zipfile.ZipFile(payload / "resume.pyz") as capsule:
        (payload / "ground_control/resume.py").write_bytes(capsule.read("ground_control/resume.py"))
    for name in ("install", "provision"):
        shutil.copyfile(Path(__file__).with_name(f"boot_test_{name}.py"), payload / f"test_{name}.py")
    system = Path(scratch) / "trial.ext4"
    with system.open("wb") as volume:
        volume.truncate(96 * CHUNK)
    subprocess.run(["mke2fs", "-q", "-t", "ext4", "-b", "4096", "-d", root, system], check=True)
    return image(assets, system.read_bytes(), mirror=False)


def build(output, abctl=None):
    with tempfile.TemporaryDirectory(prefix="ground-control-boot-key-") as scratch:
        private, public = Path(scratch) / "private.pem", Path(scratch) / "public.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", private], check=True)
        subprocess.run(["openssl", "pkey", "-in", private, "-pubout", "-out", public], check=True)
        assemble(output / "bundle", public, "https://example.org/boot-fixture", 1767225600, abctl=abctl)
        provider = output / "bundle/root/usr/libexec/ground-control-admission"
        provider.parent.mkdir(parents=True, exist_ok=True)
        provider.write_text(FIXTURE_ADMISSION)
        provider.chmod(0o700)
        release = output / "release"
        https = release / "https-fixture"
        assets = https / "assets"
        assets.mkdir(parents=True)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                        "-noenc", "-days", "7", "-subj", "/CN=Ground Control Boot Fixture",
                        "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", https / "server.key", "-out", https / "server.pem"],
                       check=True, capture_output=True)
        revision, checkout_artifact = checkout(Path(scratch) / "source", assets)
        large_image = random.Random(0).randbytes(2 * CHUNK)
        descriptor = {
            "schema": 1, "minimum_installer": 2, "channel": "stable",
            "revision": revision, "agnos_version": "1.2", "recovery": True,
            "checkout": checkout_artifact,
            "images": {
                family: {name: image(assets, (large_image if name == "xbl_config" else b"")
                                     + f"{family}/{name}".encode(), mirror=name == "xbl")
                         for name in PARTITIONS}
                for family in sorted(set(MODELS.values()))
            },
        }
        manifest = release / "release.json"
        manifest.write_text(json.dumps(descriptor))
        subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", private,
                        "-in", manifest, "-out", release / "release.sig"], check=True)
        system = trial_system(scratch, output / "bundle", assets)
        descriptor["trial_protocol"] = 1
        for channel in ("stable", "testing"):
            descriptor["channel"] = channel
            descriptor["images"] = {
                family: {
                    name: system if name == "system" else image(
                        assets, (large_image if name == "xbl_config" else b"") + f"{channel}/{family}/{name}".encode(),
                        mirror=name == "xbl",
                    )
                    for name in PARTITIONS
                }
                for family in sorted(set(MODELS.values()))
            }
            install = release / f"install-{channel}.json"
            install.write_text(json.dumps(descriptor))
            subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", private,
                            "-in", install, "-out", release / f"install-{channel}.sig"], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--abctl", type=Path)
    args = parser.parse_args()
    build(args.output, args.abctl)
