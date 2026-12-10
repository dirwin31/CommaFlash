"""Build the signed-release verifier and transaction agent for AGNOS boot."""

import argparse
import shutil
import subprocess
import tempfile
import zipapp
from pathlib import Path

from .release import atomic_file

MODULES = ("__init__.py", "install.py", "partitions.py", "release.py", "resume.py", "slots.py", "transaction.py",
           "trial.py", "userdata.py", "wifi.py")


def build(output, public_key, admission=None):
    subprocess.run(["openssl", "pkey", "-pubin", "-in", public_key, "-noout"], check=True)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory, "root")
        package = root / "ground_control"
        package.mkdir(parents=True)
        for module in MODULES:
            shutil.copyfile(Path(__file__).with_name(module), package / module)
        shutil.copyfile(public_key, package / "release.pub.pem")
        if admission is not None:
            shutil.copyfile(admission, package / "admission")
        atomic_file(output, lambda target: zipapp.create_archive(root, target, main="ground_control.resume:main",
                                                                compressed=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--public-key", type=Path, required=True)
    parser.add_argument("--admission", type=Path)
    args = parser.parse_args()
    build(args.output, args.public_key, args.admission)
