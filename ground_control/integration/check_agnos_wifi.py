"""Copy recovery's Wi-Fi stack out of a real AGNOS system image and start it as far as a container can.

This shows that the copied files are enough for AGNOS's wifi.sh to run every daemon. It cannot show that the
modem boots or that wlan0 appears: only a device can. Run from the repository root:

  python3 -m ground_control.integration.check_agnos_wifi .work/staged-stable/system
"""

import argparse
import subprocess
from pathlib import Path

from .check_agnos_screen import ROOT, docker, import_rootfs

DAEMONS = ("rmt_storage", "tftp_server", "pdmappersvc", "cnss_daemon")
RUN = r"""
import os, signal, stat, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, "/workspace")
from ground_control.recovery import modem, wifi_cache

stack = Path("/tmp/stack")
if Path("/wifi-stack.tar.gz").exists():
    wifi_cache.unpack(Path("/wifi-stack.tar.gz").read_bytes(), stack)
else:
    modem.copy_stack(Path("/"), stack)
# Record when the loader hands control to each real daemon. Some exit before a /proc poll sees them.
(stack / "usr/bin/systemd-cat").write_text(
    '#!/bin/bash\nshift 2\nexport LD_DEBUG=libs LD_DEBUG_OUTPUT=/tmp/wifi-loader\nexec "$@"\n'
)
size = sum(path.lstat().st_size for path in stack.rglob("*") if not path.is_dir())
print(f"copied {size // 1024} KiB")
for program in modem.PROGRAMS:
    listing = subprocess.run(["chroot", stack, modem.LOADER, "--list", program], capture_output=True, text=True)
    assert listing.returncode == 0 and "not found" not in listing.stdout, (program, listing.stdout, listing.stderr)

# Stand-ins for the device nodes wifi.sh touches.
os.mknod(stack / "dev/null", stat.S_IFCHR | 0o666, os.makedev(1, 3))
for name in ("dev/ipa", "dev/subsys_modem", "sys/kernel/boot_wlan/boot_wlan",
             *(f"dev/block/bootdevice/by-name/{label}" for label in modem.EFS)):
    (stack / name).parent.mkdir(parents=True, exist_ok=True)
    (stack / name).touch()
log = Path("/tmp/wifi.log")
with log.open("wb") as output:
    process = subprocess.Popen(["chroot", stack, modem.SCRIPT], stdout=output, stderr=output,
                               env={"PATH": "/usr/sbin:/usr/bin"}, start_new_session=True)
    time.sleep(5)
    assert process.poll() is None, "wifi.sh exited"
    os.killpg(process.pid, signal.SIGKILL)
    process.wait()
text = log.read_text(errors="replace")
print(text[:3000])
for broken in ("command not found", "error while loading shared libraries", "systemd-cat:", "bad interpreter"):
    assert broken not in text, broken
for line in ("ipa: booted", "wlan: booted", "modem: booted"):
    assert line in text, line
started = {Path(line.split("transferring control:", 1)[1].strip()).name
           for trace in (stack / "tmp").glob("wifi-loader.*") for line in trace.read_text().splitlines()
           if "transferring control:" in line}
missing = [name for name in sys.argv[1:] if name not in started]
assert not missing, f"never started: {missing}"
print("PASS: wifi.sh runs from the copied files and starts " + ", ".join(sys.argv[1:]))
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("system", type=Path, help="expanded AGNOS system partition image")
    parser.add_argument("--tag", default="ground-control-agnos-rootfs", help="image to import into, or reuse")
    parser.add_argument("--wifi-stack", type=Path, help="test the packaged stack instead of copying from the system")
    arguments = parser.parse_args()
    mounts = ["-v", f"{arguments.wifi_stack.resolve(strict=True)}:/wifi-stack.tar.gz:ro"] if arguments.wifi_stack else []
    import_rootfs(arguments.system.resolve(strict=True), arguments.tag)
    result = docker("run", "--rm", "--platform", "linux/arm64", "--network", "none", "-v", f"{ROOT}:/workspace:ro",
                    *mounts, arguments.tag, "/usr/local/venv/bin/python3", "-I", "-B", "-c", RUN, *DAEMONS, check=False)
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
