#!/usr/bin/env python3
"""Run the patched StarPilot Settings handoff against AGNOS's units under a real systemd.

Run from the repository root after building ground-control-builder:

  docker build -t ground-control-settings-test -f ground_control/integration/Dockerfile.settings-test .
  python3 ground_control/integration/check_settings_handoff.py
"""

import argparse
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

INTEGRATION = Path(__file__).resolve().parent
REPOSITORY = INTEGRATION.parent.parent
PATCHES = {"stable": "starpilot-settings.patch", "testing": "starpilot-settings-testing.patch"}
LAB = Path("/var/lib/gc-lab")
CHECKOUT = Path("/data/openpilot")
INSTALLER = CHECKOUT / "openpilot/starpilot/ground-control-installer"
UNIT = "ground-control-installer.service"
STOCK_BOOT = """test -f /AGNOS
mkdir -p /var/log/journal
# The container has no Qualcomm devices. Use its own ephemeral mounts and leave board startup stopped.
: > /etc/fstab
for unit in boot.service systemd-remount-fs.service systemd-udev-trigger.service systemd-udevd.service \
            systemd-udevd-control.socket systemd-udevd-kernel.socket; do
  ln -sf /dev/null "/etc/systemd/system/$unit"
done
exec /lib/systemd/systemd --unit=basic.target
"""

# Verbatim from agnos-builder 5b193a45b93a1587517b08ade4a3e915121ed3e0, userspace/root/usr/lib/systemd/system.
COMMA_SERVICE = """[Unit]
DefaultDependencies=no
After=boot.service
Before=shutdown.target
Conflicts=shutdown.target

[Service]
Type=oneshot
RemainAfterExit=true
User=comma
Slice=app.slice
# below 0, so the kernel's lowmemorykiller never picks the app
OOMScoreAdjust=-500
ExecStart=/usr/comma/run_in_app_group.sh /usr/bin/tmux new-session -s comma -d /usr/comma/comma.sh
# TODO: send SIGTERM first, then kill after a timeout
ExecStop=/bin/bash -c "/usr/bin/tmux kill-session -t comma"
TimeoutStopSec=1
LimitRTPRIO=100
LimitNICE=-10

[Install]
WantedBy=multi-user.target
"""
MAGIC_SERVICE = """[Unit]
Description=Magic
DefaultDependencies=no
After=boot.service
Before=shutdown.target
Conflicts=shutdown.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=comma
Slice=app.slice
# below 0, so the kernel's lowmemorykiller never picks the app
OOMScoreAdjust=-500
PermissionsStartOnly=true
ExecStartPre=-/bin/bash -c "mkdir -p /data/misc/display; echo 0 > /data/misc/display/sdm_dbg_cfg.txt; echo 0 > /data/misc/display/gbm_dbg_cfg.txt"

# debugfs is root only, so this hands magic the screen calibration node as fd 3. not every panel has it
OpenFile=/sys/kernel/debug/dsi_dwo_video_display/mipi_command:mipi_command:graceful
ExecStart=/usr/comma/run_in_app_group.sh /usr/local/venv/bin/python -u /usr/comma/magic.py
Restart=on-failure
RestartSec=1

[Install]
WantedBy=multi-user.target
"""

# comma.sh execs /data/continue.sh when it exists. The idle loop stands in for StarPilot.
COMMA_SH = f"""#!/bin/bash
echo "comma-start" >> {LAB}/events
[ -f /data/continue.sh ] && exec /data/continue.sh
exec /usr/comma/starpilot.sh
"""
STARPILOT_SH = f"""#!/bin/bash
while true; do
  if [ -f /tmp/gc-launch ]; then
    rm -f /tmp/gc-launch
    PYTHONPATH={CHECKOUT} python3 -c 'from openpilot.starpilot.ground_control import launch; launch()' >> {LAB}/ui.log 2>&1
  fi
  sleep 0.1
done
"""
STAGE_LAUNCHER = f"""#!/bin/bash
echo "continue-ran" >> {LAB}/events
exec /usr/comma/starpilot.sh
"""
STUB_INSTALLER = f"""#!/bin/bash
mode=$(cat {LAB}/mode)
sleep 0.5
echo "installer-start mode=$mode uid=$(id -u) args=$# comma=$(systemctl is-active comma.service)" \\
  "magic=$(systemctl is-active magic.service) starpilot=$(pgrep -cf '^/bin/bash /usr/comma/starpilot.sh')" >> {LAB}/events
case $mode in
  exit0) exit 0 ;;
  exit1) exit 1 ;;
  hold) exec sleep 300 ;;
  reboot) systemctl reboot; exec sleep 300 ;;
  reboot-failure) trap 'exit 1' TERM; systemctl reboot; sleep 300 & wait ;;
esac
"""
MAGIC_PY = """import socket, time
server = socket.socket(socket.AF_UNIX)
server.bind("/tmp/drmfd.sock")
server.listen(1)
while True:
    time.sleep(60)
"""
UI_STATE = """class _Messages:
    def all_checks(self, _services):
        return True


class _State:
    sm = _Messages()

    def is_offroad(self):
        return True


ui_state = _State()
"""


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def added_file(patch, path):
    """Return a file the patch creates."""
    lines = patch.read_text().splitlines()
    start = lines.index(f"+++ b/{path}") + 1
    require(lines[start].startswith("@@ -0,0 +1,"), f"{patch.name} does not create {path}")
    expected = int(lines[start].split("+1,")[1].split()[0])
    body = lines[start + 1:start + 1 + expected]
    require(len(body) == expected and all(line.startswith("+") for line in body), f"Bad hunk length for {path}")
    return "".join(line[1:] + "\n" for line in body)


def put(path, text, mode=0o644):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)


def guest_setup(channel, stock_installer=None):
    """Replace the programs that need a board and configure the installer fixture."""
    run = subprocess.run
    if stock_installer is None:
        run(["useradd", "-m", "comma"], check=True)
        put("/etc/sudoers.d/comma", "comma ALL=(ALL) NOPASSWD: ALL\n", 0o440)
        put("/AGNOS", "")
        Path("/usr/local/venv/bin").mkdir(parents=True)
        Path("/usr/local/venv/bin/python").symlink_to("/usr/bin/python3")
        Path("/usr/local/venv/bin/python3").symlink_to("/usr/bin/python3")
        put("/etc/systemd/system/comma.service", COMMA_SERVICE)
        put("/etc/systemd/system/magic.service", MAGIC_SERVICE)
    LAB.mkdir(parents=True)
    put(LAB / "events", "", 0o666)
    put(LAB / "mode", "exit0\n")
    put(LAB / "ui.log", "", 0o666)
    put("/usr/comma/run_in_app_group.sh", '#!/bin/bash\nexec "$@"\n', 0o755)
    put("/usr/comma/comma.sh", COMMA_SH, 0o755)
    put("/usr/comma/starpilot.sh", STARPILOT_SH, 0o755)
    put("/usr/comma/magic.py", MAGIC_PY)

    package = CHECKOUT / "openpilot"
    for directory in ("selfdrive/ui", "starpilot"):
        (package / directory).mkdir(parents=True)
    for directory in ("", "selfdrive", "selfdrive/ui", "starpilot"):
        put(package / directory / "__init__.py", "")
    put(package / "selfdrive/ui/ui_state.py", UI_STATE)
    put(package / "starpilot/ground_control.py",
        added_file(INTEGRATION / PATCHES[channel], "openpilot/starpilot/ground_control.py"))
    trial = (INTEGRATION / "starpilot-trial.patch").read_text()
    require("b/openpilot/starpilot/ground_control_trial.py" in trial, "Trial patch lacks its gate module")
    put(package / "starpilot/ground_control_trial.py",
        added_file(INTEGRATION / "starpilot-trial.patch", "openpilot/starpilot/ground_control_trial.py"))
    put(INSTALLER, STUB_INSTALLER, 0o755)
    run(["chown", "-R", "comma:comma", "/data"], check=True)

    if stock_installer is None:
        with tempfile.TemporaryDirectory() as work:
            private, public = Path(work, "private.pem"), Path(work, "public.pem")
            run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", private], check=True)
            run(["openssl", "pkey", "-in", private, "-pubout", "-out", public], check=True)
            run([sys.executable, "-B", "-m", "ground_control.build_installer", LAB / "real-installer", "--public-key", public,
                 "--release-base", "https://example.org/ground-control"], cwd=REPOSITORY, check=True)
    else:
        shutil.copyfile(stock_installer, LAB / "real-installer")
        (LAB / "real-installer").chmod(0o755)
    run(["systemctl", "daemon-reload"], check=True)
    run(["systemctl", "start", "magic.service", "comma.service"], check=True)


class Lab:
    def __init__(self, image, channel, stock_installer=None):
        self.name = f"gc-settings-{uuid.uuid4().hex[:10]}"
        self.channel = channel
        self.image = image
        self.stock_installer = stock_installer

    def docker(self, *arguments, check=True, timeout=120):
        return subprocess.run(["docker", *arguments], check=check, timeout=timeout, text=True, capture_output=True)

    def shell(self, command, user="root", check=True):
        return self.docker("exec", "-u", user, self.name, "bash", "-c", command, check=check).stdout.strip()

    def __enter__(self):
        mounts = ["--tmpfs", "/run", "--tmpfs", "/run/lock", "-v", f"{REPOSITORY}:/workspace:ro"]
        command = ["/lib/systemd/systemd"]
        guest = []
        if self.stock_installer is not None:
            mounts += ["--tmpfs", "/data:exec", "--tmpfs", "/cache", "--tmpfs", "/tmp:exec,mode=1777",
                       "-v", f"{self.stock_installer}:/lab-installer:ro"]
            command = ["/bin/sh", "-ec", STOCK_BOOT]
            guest = ["--stock-installer", "/lab-installer"]
        self.docker("run", "-d", "--name", self.name, "--privileged", "--cgroupns=private", "--network", "none",
                    *mounts, self.image, *command)
        try:
            if self.stock_installer is None:
                self.wait("systemd startup", lambda: self.shell("systemctl is-system-running", check=False)
                          in ("running", "degraded"))
            else:
                self.wait("systemd startup", lambda: self.active("basic.target") == "active")
            setup = self.docker("exec", self.name, "python3", "-B",
                                "/workspace/ground_control/integration/check_settings_handoff.py", "--guest", self.channel,
                                *guest, check=False, timeout=300)
            if setup.returncode != 0:
                logs = self.shell("journalctl -b -u comma.service -u magic.service --no-pager", check=False)
                raise AssertionError(f"Could not initialize the Settings lab\n{setup.stdout}{setup.stderr}\n{logs}")
            self.wait("StarPilot start", lambda: self.events().count("comma-start") == 1)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc):
        self.docker("rm", "-f", self.name, check=False)

    def wait(self, label, condition, seconds=30):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.2)
        logs = self.shell(f"cat {LAB}/ui.log; journalctl -b -n 30 --no-pager", check=False)
        raise AssertionError(f"Timed out waiting for {label}\n{logs}")

    def events(self):
        return self.shell(f"cat {LAB}/events", check=False).splitlines()

    def active(self, unit):
        return self.shell(f"systemctl is-active {unit}", check=False)

    def property(self, unit, name):
        return self.shell(f"systemctl show -P {name} {unit}")

    def launch(self, mode):
        """Press the Settings button from inside comma.service."""
        self.shell(f"echo {mode} > {LAB}/mode; : > {LAB}/events")
        self.shell("touch /tmp/gc-launch", user="comma")

    def installer_line(self):
        return next((line for line in self.events() if line.startswith("installer-start")), None)

    def restored(self, magic):
        self.wait("StarPilot restoration", lambda: "comma-start" in self.events() and self.active("comma.service") == "active"
                  and self.property(UNIT, "LoadState") == "not-found")
        time.sleep(1)
        require(self.events().count("comma-start") == 1, f"StarPilot restarted more than once: {self.events()}")
        require(self.property("magic.service", "MainPID") == magic, "The display broker was restarted")


def handoff_line(lab, mode):
    lab.wait(f"installer start ({mode})", lambda: lab.installer_line() is not None)
    line = lab.installer_line()
    expected = f"installer-start mode={mode} uid=0 args=0 comma=inactive magic=active starpilot=0"
    require(line == expected, f"Unexpected handoff state\n  got      {line}\n  expected {expected}")


def check_exits(image, channel, stock_installer):
    with Lab(image, channel, stock_installer) as lab:
        magic = lab.property("magic.service", "MainPID")
        require(magic != "0", "magic.service did not start")
        # Keep every case in the start-limit window without depending on lab speed.
        lab.shell("mkdir -p /run/systemd/system/comma.service.d; "
                  "printf '[Unit]\\nStartLimitIntervalSec=10min\\n' > /run/systemd/system/comma.service.d/limit.conf; "
                  "systemctl daemon-reload")
        # Running the same unit name again after a failure proves --collect leaves no stale state.
        for mode in ("exit0", "exit1", "exit1", "exit0"):
            lab.launch(mode)
            handoff_line(lab, mode)
            lab.restored(magic)
            print(f"PASS {channel}: installer {mode} restores StarPilot")

        lab.launch("hold")
        handoff_line(lab, "hold")
        lab.shell(f"systemctl kill --signal=SIGKILL {UNIT}")
        lab.restored(magic)
        print(f"PASS {channel}: a killed installer restores StarPilot")

        # Once a transaction is committed, restarting comma.service runs the stage launcher and resumes it.
        lab.docker("exec", lab.name, "bash", "-c", 'printf "%s" "$1" > /data/continue.sh; chmod 755 /data/continue.sh',
                   "_", STAGE_LAUNCHER)
        lab.launch("hold")
        handoff_line(lab, "hold")
        lab.shell(f"systemctl kill --signal=SIGKILL {UNIT}")
        lab.restored(magic)
        lab.wait("stage launcher", lambda: "continue-ran" in lab.events())
        print(f"PASS {channel}: a killed installer re-enters /data/continue.sh")
        lab.shell("rm /data/continue.sh; systemctl restart comma.service")

        lab.shell(f"printf 'not a program' > {INSTALLER}")
        lab.launch("hold")
        lab.restored(magic)
        print(f"PASS {channel}: an installer that cannot execute restores StarPilot")

        lab.shell(f"cp {LAB}/real-installer {INSTALLER}")
        lab.launch("hold")
        lab.restored(magic)
        journal = lab.shell(f"journalctl -u {UNIT} --no-pager")
        require("status=1/FAILURE" in journal.split("Started ")[-1], f"Built installer did not report its failure\n{journal}")
        print(f"PASS {channel}: the built installer ELF runs in the unit and its startup failure restores StarPilot")


def check_reboot(image, channel, mode, stock_installer):
    with Lab(image, channel, stock_installer) as lab:
        lab.launch(mode)
        code = lab.docker("wait", lab.name, timeout=60).stdout.strip()
        with tempfile.TemporaryDirectory() as work:
            lab.docker("cp", f"{lab.name}:{LAB}/events", work)
            lab.docker("cp", f"{lab.name}:/var/log/journal", work)
            events = Path(work, "events").read_text().splitlines()
            journal = lab.docker("run", "--rm", "--network", "none", "-v", f"{work}/journal:/journal:ro", image,
                                 "journalctl", "-D", "/journal", "--no-pager").stdout
        require(any(line.startswith(f"installer-start mode={mode} ") for line in events), f"Installer never ran: {events}")
        require("comma-start" not in events, f"StarPilot restarted during shutdown: {events}")
        # The kernel ends a container's PID namespace with SIGHUP when its init calls reboot(2).
        require(code == "129", f"Reboot did not complete (container exit {code})\n{journal[-3000:]}")
        require("is destructive" in journal, f"systemd did not refuse the restart job\n{journal[-4000:]}")
        result = "Failed with result 'exit-code'" in journal.split("Started ground-control-installer")[-1]
        require(result == (mode == "reboot-failure"), f"Installer ended differently from {mode}\n{journal[-4000:]}")
        print(f"PASS {channel}: {mode} completes without restarting StarPilot")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--image", default="ground-control-settings-test")
    parser.add_argument("--stock-installer", type=Path, help="use an imported stock AGNOS image and this built ELF")
    parser.add_argument("--guest", choices=PATCHES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.guest:
        guest_setup(args.guest, args.stock_installer)
        return
    stock_installer = args.stock_installer.resolve(strict=True) if args.stock_installer else None
    for channel in PATCHES:
        check_exits(args.image, channel, stock_installer)
        for mode in ("reboot", "reboot-failure"):
            check_reboot(args.image, channel, mode, stock_installer)


if __name__ == "__main__":
    main()
