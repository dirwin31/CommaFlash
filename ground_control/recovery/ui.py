"""The recovery touchscreen flow for Wi-Fi and release selection."""

import array
import ctypes
import os
import pwd
import socket
import struct
import signal
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ground_control.release import require
from ground_control.recovery.install import Cancellation, InstallCancelled

BACKGROUND = 0x111B22
CARD = 0x24343F
PRIMARY = 0x3B635E
TEXT = 0xF2F7F4
MUTED = 0xB6CAC7
KEY_ROWS = (
    ("qwertyuiop", "asdfghjkl", "zxcvbnm"),
    ("QWERTYUIOP", "ASDFGHJKL", "ZXCVBNM"),
    ("1234567890", "!@#$%^&*()", "-_=+[]{};:", "'\"\\|,.<>/?", "`~"),
)


def borrow_drm_card():
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    descriptors = array.array("i")
    try:
        connection.settimeout(3)
        connection.connect("/tmp/drmfd.sock")
        _, uid, _ = struct.unpack("=iii", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        require(uid in (0, pwd.getpwnam("comma").pw_uid), "Unexpected AGNOS display owner")
        _, ancillary, flags, _ = connection.recvmsg(1, socket.CMSG_SPACE(descriptors.itemsize), socket.MSG_CMSG_CLOEXEC)
        for level, kind, message in ancillary:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                descriptors.frombytes(message[:len(message) - len(message) % descriptors.itemsize])
        require(not flags & socket.MSG_CTRUNC and len(descriptors) == 1, "AGNOS did not provide its display")
        return connection, descriptors.pop()
    except BaseException:
        connection.close()
        for fd in descriptors:
            os.close(fd)
        raise


class Display:
    def __init__(self, root, use_agnos_display=False):
        self.lib = ctypes.CDLL(str(root / "screen.so"))
        self.lib.gc_touch.argtypes = (ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int))
        self.lib.gc_rect.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint32)
        self.lib.gc_text.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
        self.lib.gc_open.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int)
        touchscreen = next((event for event in sorted(Path("/sys/class/input").glob("event*"))
                            if (event / "device/name").read_text().strip() == "fts_ts"), None)
        require(touchscreen is not None, "Recovery touchscreen was not detected")
        self.display_connection, card = borrow_drm_card() if use_agnos_display else (None, -1)
        try:
            result = self.lib.gc_open(b"/dev/dri/card0", f"/dev/input/{touchscreen.name}".encode(),
                                      bytes(root / "sora.ttf"), card)
        finally:
            if card >= 0:
                os.close(card)
        if result:
            self.close()
            raise ValueError(f"Recovery could not open the built-in display ({result})")
        self.width, self.height = self.lib.gc_width(), self.lib.gc_height()

    def close(self):
        self.lib.gc_close()
        if self.display_connection is not None:
            self.display_connection.close()

    def rect(self, x, y, width, height, color):
        self.lib.gc_rect(x, y, width, height, color)

    def text(self, x, baseline, size, text, color=TEXT):
        self.lib.gc_text(x, baseline, size, text.encode("ascii", "replace"), color)

    def poll(self):
        x, y = ctypes.c_int(), ctypes.c_int()
        event = self.lib.gc_touch(ctypes.byref(x), ctypes.byref(y))
        return event, x.value, y.value


class Slide:
    def __init__(self):
        self.start = None
        self.position = None

    def update(self, event, x, y, track):
        left, top, right, bottom = track
        inside = top <= y < bottom and left <= x < right
        handle = (bottom - top)
        if event == 1:
            self.start = x if inside and x <= left + handle else None
            self.position = self.start
        elif event in (2, 3) and self.start is not None:
            if not inside:
                self.start = self.position = None
                return False
            if event == 2:
                self.position = x
            else:
                confirmed = self.position is not None and x >= right - handle // 2 and self.position >= right - handle
                self.start = self.position = None
                return confirmed
        return False


class Screen:
    def __init__(self, display, recovery, reason):
        self.display = display
        self.recovery = recovery
        self.reason = reason
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.stage = "startup"
        self.running = True
        self.networks = []
        self.network = None
        self.offline = False
        self.page = 0
        self.password = ""
        self.keys = 0
        self.press = None
        self.buttons = []
        self.task = None
        self.result = None
        self.error = ""
        self.slider = Slide()
        self.cancellation = None
        self.track = None
        self.transfer = ("", 0, 0)
        self.width = display.width
        self.scale = max(1, min(self.width // 240, self.display.height // 520))

    def submit(self, message, job, result, after_error, *, retry=None):
        self.press = None
        self.slider = Slide()
        self.transfer = ("", 0, 0)
        self.stage = "wait"
        self.message = message
        self.result = result
        self.after_error = after_error
        self.retry = retry
        self.task = self.executor.submit(job)

    def poll_job(self):
        if self.task is None or not self.task.done():
            return
        task, self.task = self.task, None
        self.cancellation = None
        self.error = ""
        try:
            result = task.result()
        except InstallCancelled:
            self.stage = "review"
        except Exception:
            self.error = self.after_error
            self.stage = "error"
        else:
            self.result(result)

    def begin(self):
        self.offline = False
        if self.reason == "agnos":
            self.start_wifi()
        else:
            self.submit("Checking saved installation", self.recovery.saved_install, self.open_saved,
                        "Could not verify the saved installation. Use USB recovery if this persists.", retry=self.begin)

    def open_saved(self, result):
        if result is None:
            self.start_wifi()
        else:
            self.offline = True
            self.review(result)

    def start_wifi(self):
        def start():
            self.recovery.start()
            return self.recovery.wifi.scan()

        self.submit("Starting Wi-Fi", start, self.show_networks, "Wi-Fi could not start.")

    def scan(self):
        self.submit("Scanning for Wi-Fi", self.recovery.wifi.scan, self.show_networks,
                    "Wi-Fi scan failed. Try again.")

    def show_networks(self, networks):
        self.networks = networks
        self.page = 0
        self.stage = "networks"

    def choose(self, network):
        self.network = network
        self.password = ""
        self.keys = 0
        if network.security in ("Open", "Saved"):
            self.connect()
        else:
            self.stage = "password"

    def connect(self):
        network, password = self.network, self.password
        self.password = ""
        self.submit("Joining Wi-Fi", lambda: self.recovery.connect(network, password),
                    self.joined, "Could not join Wi-Fi. Check the password and try again.")

    def joined(self, _):
        self.stage = "channel"

    def channel(self, name):
        self.submit(f"Checking {name.title()}", lambda: self.recovery.select(name), self.review,
                    "Could not verify the release. Check Wi-Fi and try again.")

    def review(self, result):
        self.selected, self.plan, self.admission_error = result
        self.stage = "review"

    def report(self, message, done=0, total=0):
        self.transfer = (message, done, total)

    def install(self):
        plan = self.plan
        cancellation = self.cancellation = Cancellation()
        self.submit("Preparing installation", lambda: self.recovery.install(plan, self.report, cancellation),
                    self.ready_to_reboot, "Installation paused. Try again or use USB recovery.",
                    retry=self.begin if self.offline else None)

    def ready_to_reboot(self, _):
        self.stage = "reboot"

    def button(self, x, y, width, height, label, action, primary=False):
        self.display.rect(x, y, width, height, PRIMARY if primary else CARD)
        self.display.text(x + max(4, 5 * self.scale), y + (height + 12 * self.scale) // 2,
                          12 * self.scale, label)
        self.buttons.append(((x, y, x + width, y + height), action))

    def title(self, text, y, size=22, color=TEXT):
        self.display.text(16 * self.scale, y * self.scale, size * self.scale, text, color)

    def line_button(self, y, label, action, primary=False):
        inset = 16 * self.scale
        self.button(inset, y * self.scale, self.width - 2 * inset, 38 * self.scale, label, action, primary)

    def draw(self):
        self.buttons.clear()
        self.track = None
        self.display.rect(0, 0, self.width, self.display.height, BACKGROUND)
        self.title("Ground Control", 41)
        if self.stage == "wait":
            message, done, total = self.transfer
            self.title(message or self.message, 96, 15, MUTED)
            if total > 0:
                width = self.width - 32 * self.scale
                self.display.rect(16 * self.scale, 120 * self.scale, width, 8 * self.scale, CARD)
                self.display.rect(16 * self.scale, 120 * self.scale, width * min(done, total) // total, 8 * self.scale, PRIMARY)
            if self.cancellation and self.cancellation.available():
                self.line_button(170, "Cancel", self.cancellation.cancel)
        elif self.stage == "error":
            import textwrap
            for index, line in enumerate(textwrap.wrap(self.error, width=25)):
                self.title(line, 100 + 24 * index, 14, MUTED)
            if self.retry is not None:
                self.line_button(215, "Try again", self.retry)
            elif self.error.startswith("Wi-Fi could not start"):
                self.title("Use USB recovery", 190, 14, MUTED)
            else:
                self.line_button(215, "Scan Wi-Fi", self.scan)
        elif self.stage == "networks":
            self.title("Connect to Wi-Fi", 80, 16)
            for index, network in enumerate(self.networks[self.page:self.page + 6]):
                self.line_button(101 + 43 * index, network.name[:24], lambda selected=network: self.choose(selected))
            if not self.networks:
                self.title("No supported networks found", 110, 12, MUTED)
            if self.page:
                self.line_button(362, "Previous networks", lambda: self.change_page(-6))
            if len(self.networks) > self.page + 6:
                self.line_button(408, "More networks", lambda: self.change_page(6))
            self.line_button(454, "Scan again", self.scan)
        elif self.stage == "password":
            self.title(self.network.name[:19], 79, 15, MUTED)
            self.title("Wi-Fi password", 110, 16)
            self.title("*" * min(24, len(self.password)), 140, 14, MUTED)
            for index, row in enumerate(KEY_ROWS[self.keys]):
                cell = (self.width - 16 * self.scale) // len(row)
                for col, key in enumerate(row):
                    self.button(8 * self.scale + cell * col, (156 + 35 * index) * self.scale,
                                cell - 2 * self.scale, 31 * self.scale, key, lambda value=key: self.enter(value))
            self.line_button(335, "Keyboard mode", self.cycle_keys)
            self.line_button(378, "Space", lambda: self.enter(" "))
            self.line_button(421, "Delete last character", self.backspace)
            self.line_button(464, "Join Wi-Fi", self.connect, primary=True)
        elif self.stage == "channel":
            self.title("Choose StarPilot release", 86, 15)
            self.line_button(110, "Stable", lambda: self.channel("stable"), primary=True)
            self.line_button(155, "Testing", lambda: self.channel("testing"))
            self.line_button(220, "Change Wi-Fi", self.scan)
        elif self.stage == "review":
            release = self.selected
            self.title("Verified " + release.channel.title(), 88, 16)
            self.title("AGNOS " + release.agnos_version, 119, 14, MUTED)
            self.title("Revision " + release.revision[:12], 146, 13, MUTED)
            if self.plan is None:
                import textwrap
                for index, line in enumerate(textwrap.wrap(self.admission_error, width=27)[:6]):
                    self.title(line, 186 + 22 * index, 13, MUTED)
            else:
                plan = self.plan
                self.title(f"{plan.model}  {plan.original.upper()} to {plan.target.upper()}", 184, 14)
                if self.offline:
                    self.title("Resume the saved installation", 218, 13, MUTED)
                    self.title("Saved Wi-Fi profile retained", 326, 13)
                else:
                    self.title("Software, accounts and", 218, 13, MUTED)
                    self.title("recordings will be erased.", 242, 13, MUTED)
                    if plan.reformat:
                        self.title("Userdata will be reformatted.", 266, 13, MUTED)
                    self.title("Wi-Fi network to keep", 304, 13, MUTED)
                    self.title(self.network.name[:22], 326, 13)
                if plan.media:
                    self.title("Recording volume included.", 284, 13, MUTED)
                x, y = 16 * self.scale, 344 * self.scale
                self.track = (x, y, self.width - x, y + 42 * self.scale)
                self.display.rect(x, y, self.width - 2 * x, 42 * self.scale, PRIMARY)
                handle = x if self.slider.position is None else min(self.slider.position, self.width - x - 20 * self.scale)
                self.display.rect(handle, y, 20 * self.scale, 42 * self.scale, CARD)
                label = "Slide to reformat" if plan.reformat else "Slide to erase and install"
                self.title("Slide to resume" if self.offline else label, 412, 14)
            if self.offline:
                if self.plan is None:
                    self.line_button(454, "Check again", self.begin)
            else:
                self.line_button(454, "Choose another release", lambda: self.joined(None))
        elif self.stage == "reboot":
            self.title("Installation staged", 94, 16)
            self.title("StarPilot will check its first boot.", 124, 12, MUTED)
            self.line_button(150, "Reboot into StarPilot", self.recovery.reboot, primary=True)
        if self.reason == "agnos" and self.stage in ("networks", "channel", "review", "error"):
            self.line_button(494, "Exit Ground Control", self.stop)
        self.display.lib.gc_present()

    def stop(self):
        self.running = False

    def change_page(self, delta):
        self.page += delta

    def enter(self, value):
        if len(self.password) < 64:
            self.password += value

    def backspace(self):
        self.password = self.password[:-1]

    def cycle_keys(self):
        self.keys = (self.keys + 1) % len(KEY_ROWS)

    def run(self):
        self.begin()
        try:
            while self.running:
                self.poll_job()
                self.draw()
                event, x, y = self.display.poll()
                if event and self.track and self.slider.update(event, x, y, self.track):
                    self.install()
                elif event == 1:
                    self.press = (x, y)
                elif event == 3:
                    self.release(x, y)
                time.sleep(0.04)
        finally:
            self.executor.shutdown(wait=True)
            self.recovery.wifi.stop()
            self.display.close()

    def release(self, x, y):
        if self.press is not None:
            start_x, start_y = self.press
            for (left, top, right, bottom), action in self.buttons:
                if left <= x < right and top <= y < bottom and left <= start_x < right and top <= start_y < bottom:
                    action()
                    break
        self.press = None


def hold():
    while True:
        signal.pause()
