"""Receive one offroad UI frame notification from the trial checkout."""

import os
import pwd
import secrets
import socket
import stat
import struct
import subprocess
import tempfile
from pathlib import Path
from signal import SIGKILL, SIGTERM

from .release import require, verify_checkout

SOCKET_ENV = "GROUND_CONTROL_TRIAL_SOCKET"
TOKEN_ENV = "GROUND_CONTROL_TRIAL_TOKEN"
CREDENTIALS = struct.Struct("=iii")
RUNTIME = Path("/run/ground-control-trial")
COMPLETE_MARKER = "complete"


class TrialSignal:
    def __init__(self, uid, gid, directory=RUNTIME):
        self.uid = uid
        try:
            directory.mkdir(mode=0o711)
            directory.chmod(0o711)
        except FileExistsError:
            pass
        status = directory.lstat()
        require(stat.S_ISDIR(status.st_mode) and status.st_uid == os.geteuid() and status.st_mode & 0o022 == 0,
                "Unsafe trial socket directory")
        self.location = tempfile.TemporaryDirectory(prefix="trial-", dir=directory)
        location = Path(self.location.name)
        location.chmod(0o711)
        self.path = location / "ui.sock"
        self.token = secrets.token_bytes(32)
        self.channel = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            self.channel.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
            self.channel.bind(str(self.path))
            os.chown(self.path, uid, gid)
            self.path.chmod(0o200)
        except BaseException:
            self.close()
            raise

    def environment(self):
        return {SOCKET_ENV: str(self.path), TOKEN_ENV: self.token.hex()}

    def confirmed(self, timeout=0):
        self.channel.settimeout(timeout)
        try:
            message, credentials, flags, _ = self.channel.recvmsg(32, socket.CMSG_SPACE(CREDENTIALS.size))
        except (TimeoutError, BlockingIOError):
            return False
        if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or not secrets.compare_digest(self.token, message):
            return False
        return any(level == socket.SOL_SOCKET and kind == socket.SCM_CREDENTIALS
                   and CREDENTIALS.unpack(data[:CREDENTIALS.size])[1] == self.uid
                   for level, kind, data in credentials if len(data) >= CREDENTIALS.size)

    def close(self):
        self.channel.close()
        self.location.cleanup()

    def allow_updates(self):
        marker = self.path.with_name(COMPLETE_MARKER)
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        os.close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def verify_trial_support(checkout, release):
    verify_checkout(checkout, release)
    launch = checkout / "launch_chffrplus.sh"
    ui = checkout / "openpilot/selfdrive/ui/ui.py"
    require("function ground_control_trial" in launch.read_text()
            and "after_trial_frame" in ui.read_text(), "StarPilot revision does not support deferred boot success")


class TrialBoot:
    """Supervise the normal StarPilot launcher as the AGNOS comma account."""

    def __init__(self, checkout, release):
        self.checkout = checkout
        self.release = release
        self.signal = None
        self.process = None
        self.presented = False

    def start(self):
        require(self.process is None, "StarPilot trial is already running")
        require(Path("/VERSION").read_text().strip() == self.release.agnos_version,
                "Trial boot has the wrong AGNOS version")
        verify_trial_support(self.checkout, self.release)
        comma = pwd.getpwnam("comma")
        signal = TrialSignal(comma.pw_uid, comma.pw_gid)
        try:
            self.process = subprocess.Popen(
                ["/usr/sbin/runuser", "-u", "comma", "--", str(self.checkout / "launch_openpilot.sh")],
                cwd=self.checkout, env=os.environ | signal.environment(), start_new_session=True,
            )
        except BaseException:
            signal.close()
            raise
        self.signal = signal

    def healthy(self):
        if self.signal is None or self.process is None or self.process.poll() is not None:
            return False
        if not self.presented:
            self.presented = self.signal.confirmed()
        return self.presented

    def close(self):
        if self.signal is not None:
            self.signal.close()
            self.signal = None

    def stop(self):
        """End the trial StarPilot, which has its own session, and free the display."""
        if self.process is not None and self.process.poll() is None:
            for number in (SIGTERM, SIGKILL):
                os.killpg(self.process.pid, number)
                try:
                    self.process.wait(timeout=10)
                    break
                except subprocess.TimeoutExpired:
                    continue
        self.close()

    def allow_updates(self):
        require(self.signal is not None and self.presented, "StarPilot trial did not present a frame")
        self.signal.allow_updates()
