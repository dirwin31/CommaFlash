"""Build the signed-release verifier and transaction agent for AGNOS boot."""

import argparse
import io
import shutil
import subprocess
import tempfile
import zipapp
import zipfile
from pathlib import Path

from .recovery.assets import UI_MODULES, build_display
from .release import MAX_DESCRIPTOR, atomic_file, require

MODULES = ("__init__.py", "install.py", "partitions.py", "release.py", "resume.py", "slots.py", "transaction.py",
           "trial.py", "userdata.py", "wifi.py", "writers.py")


def bundled_file(archive, path, limit, context):
    name = path.rsplit("/", 1)[-1]
    require(archive.namelist().count(path) == 1, f"{context} needs exactly one bundled {name}")
    info = archive.getinfo(path)
    require(0 < info.file_size <= limit and info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            and not info.flag_bits & 1, f"Invalid {context} {name}")
    return archive.read(info)


def verify_resume_public_key(capsule, public_key, context):
    try:
        with zipfile.ZipFile(io.BytesIO(capsule)) as archive:
            key = bundled_file(archive, "ground_control/release.pub.pem", MAX_DESCRIPTOR, f"{context} resume worker")
    except zipfile.BadZipFile as error:
        raise ValueError(f"Invalid {context} resume archive") from error
    require(key == public_key, f"{context} and its resume worker have different release public keys")


def build(output, public_key, screen=False):
    """The installer's capsule carries the screen. Recovery's cannot: its boot partition is nearly full."""
    subprocess.run(["openssl", "pkey", "-pubin", "-in", public_key, "-noout"], check=True)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory, "root")
        package = root / "ground_control"
        package.mkdir(parents=True)
        for module in MODULES:
            shutil.copyfile(Path(__file__).with_name(module), package / module)
        shutil.copyfile(public_key, package / "release.pub.pem")
        if screen:
            (package / "recovery").mkdir()
            for module in ("assets.py", *UI_MODULES):
                shutil.copyfile(Path(__file__).with_name("recovery") / module, package / "recovery" / module)
            (package / "assets").mkdir()
            build_display(package / "assets", for_agnos=True)
        atomic_file(output, lambda target: zipapp.create_archive(root, target, main="ground_control.resume:main",
                                                                compressed=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--public-key", type=Path, required=True)
    args = parser.parse_args()
    build(args.output, args.public_key)
