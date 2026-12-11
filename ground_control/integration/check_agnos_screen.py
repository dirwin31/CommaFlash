"""Run the packaged screens against a real AGNOS system image, up to where they need a panel.

The builder image has libraries AGNOS does not, so only this shows that the packaged screen loads.
Run from the repository root after building ground-control-builder, with an expanded system image:

  python3 -m ground_control.integration.check_agnos_screen .work/staged-stable/system
"""

import argparse
import subprocess
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BUILDER = "ground-control-builder"
EXTRACT = """set -e
mkdir /rootfs
for name in usr etc system; do debugfs -R "rdump /$name /rootfs" /system.img >/dev/null 2>&1; done
test -x /rootfs/usr/bin/bash
cd /rootfs
for name in bin sbin lib; do ln -s usr/$name $name; done
mkdir -p proc sys dev tmp root run
chmod 1777 tmp
tar -C /rootfs -cf - .
"""
LOAD = """import importlib, sys, tempfile, zipfile
from pathlib import Path
package, entry, *show = sys.argv[1:]
sys.path.insert(0, package)
importlib.import_module(entry)
from ground_control.recovery.assets import FONTS
from ground_control.recovery.display import load_screen
with tempfile.TemporaryDirectory() as directory:
    with zipfile.ZipFile(package) as archive:
        for name in archive.namelist():
            if name.startswith("ground_control/assets/"):
                (Path(directory) / Path(name).name).write_bytes(archive.read(name))
    lib = load_screen(Path(directory))
    for index, name in enumerate(FONTS):
        assert lib.gc_font(index, bytes(Path(directory) / name)) == 0, name
    assert lib.gc_measure(0, 60, "Ground Control".encode()) > 0
print(f"{entry}: imports, screen.so and fonts load")
if show:
    from ground_control import resume
    assert not resume.show_screen(resume.ScreenJob()), "A container has no panel"
"""
# The installer is never published, so a throwaway key and a reserved host name are enough.
BUILD = """set -e
python3 -B -m ground_control.build_preview /out/preview
openssl genrsa -out /tmp/key.pem 2048 2>/dev/null
openssl rsa -in /tmp/key.pem -pubout -out /tmp/key.pub.pem 2>/dev/null
python3 -B -m ground_control.build_installer /out/installer --public-key /tmp/key.pub.pem \\
  --release-base https://example.invalid/ground-control
python3 -B -m ground_control.recovery.runtime /out/recovery --public-key /tmp/key.pub.pem \\
  --release-base https://example.invalid/ground-control --build-epoch 1767225600
python3 -B -c 'from pathlib import Path; from ground_control.recovery.install import resume_capsule; \
Path("/out/recovery-resume").write_bytes(resume_capsule(Path("/out/recovery/payload")))'
"""


def docker(*arguments, **options):
    return subprocess.run(["docker", *arguments], **options)


def import_rootfs(system, tag):
    if docker("image", "inspect", tag, capture_output=True).returncode == 0:
        return
    extract = subprocess.Popen(["docker", "run", "--rm", "--platform", "linux/arm64", "--network", "none",
                                "-v", f"{system}:/system.img:ro", BUILDER, "sh", "-c", EXTRACT],
                               stdout=subprocess.PIPE)
    docker("import", "--platform", "linux/arm64", "-", tag, stdin=extract.stdout, check=True)
    if extract.wait():
        docker("image", "rm", tag)
        raise SystemExit("Could not extract the AGNOS system image")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("system", type=Path, help="expanded AGNOS system partition image")
    parser.add_argument("--tag", default="ground-control-agnos-rootfs", help="image to import into, or reuse")
    arguments = parser.parse_args()
    import_rootfs(arguments.system.resolve(strict=True), arguments.tag)
    with tempfile.TemporaryDirectory(dir=ROOT / ".work") as directory:
        docker("run", "--rm", "--platform", "linux/arm64", "--network", "none", "-v", f"{ROOT}:/workspace:ro",
               "-v", f"{directory}:/out", BUILDER, "sh", "-c", BUILD, check=True)
        (Path(directory) / "load.py").write_text(LOAD)
        run = ["run", "--rm", "--platform", "linux/arm64", "--network", "none", "-v", f"{directory}:/out:ro",
               arguments.tag]
        # The installer carries the worker that AGNOS runs from /data after an interruption.
        with zipfile.ZipFile(Path(directory) / "installer") as installer:
            (Path(directory) / "resume").write_bytes(installer.read("ground_control/assets/resume.pyz"))
        for name, entry in (("preview", "ground_control.recovery.preview"), ("installer", "ground_control.mounted"),
                            ("resume", "ground_control.resume"), ("recovery-resume", "ground_control.resume")):
            docker(*run, "/usr/local/venv/bin/python3", "-I", "/out/load.py", f"/out/{name}", entry, check=True)
        for name in ("resume", "recovery-resume"):
            opened = docker(*run, "/usr/local/venv/bin/python3", "-I", "/out/load.py", f"/out/{name}",
                            "ground_control.recovery.ui", "show", capture_output=True, text=True, check=True)
            if "The touchscreen was not detected" not in opened.stdout:
                raise SystemExit(f"FAIL: {name} stopped early\n{opened.stdout}{opened.stderr}")
        started = docker(*run, "/out/preview", capture_output=True, text=True)
        # A container has no panel, so getting as far as looking for the touchscreen is a pass.
        if "The touchscreen was not detected" not in started.stderr:
            raise SystemExit(f"FAIL: the preview stopped early\n{started.stdout}{started.stderr}")
        print("PASS: the packages load on this AGNOS system and stop only for lack of a panel")


if __name__ == "__main__":
    main()
