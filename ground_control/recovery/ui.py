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
# Layouts use the comma four's screen and scale up to the comma 3 and 3X.
DESIGN_WIDTH, DESIGN_HEIGHT = 536, 240
MARGIN = 16
CONTENT = DESIGN_WIDTH - 2 * MARGIN
BACKLIGHT = Path("/sys/class/backlight/panel0-backlight")
KEY_ROWS = (
    ("qwertyuiop", "asdfghjkl", "zxcvbnm"),
    ("QWERTYUIOP", "ASDFGHJKL", "ZXCVBNM"),
    ("1234567890", "!@#$%^&*()", "-_=+[]{};:"),
    ("'\"\\|,.<>/?", "`~"),
)
KEY_LABELS = ("ABC", "123", "More", "abc")  # Each names the keyboard that follows.


def wake_panel(backlight=BACKLIGHT):
    """Light the panel as comma's UI does. Nothing else does this in the recovery ramdisk."""
    try:
        (backlight / "bl_power").write_text("0")
        maximum = int((backlight / "max_brightness").read_text().strip())
        (backlight / "brightness").write_text(str(maximum * 65 // 100))
    except (OSError, ValueError):
        pass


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
        self.lib.gc_measure.argtypes = (ctypes.c_int, ctypes.c_char_p)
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
        wake_panel()

    def close(self):
        self.lib.gc_close()
        if self.display_connection is not None:
            self.display_connection.close()

    def rect(self, x, y, width, height, color):
        self.lib.gc_rect(x, y, width, height, color)

    def text(self, x, baseline, size, text, color=TEXT):
        self.lib.gc_text(x, baseline, size, text.encode("ascii", "replace"), color)

    def measure(self, size, text):
        return self.lib.gc_measure(size, text.encode("ascii", "replace"))

    def present(self):
        self.lib.gc_present()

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
        self.scale = min(display.width / DESIGN_WIDTH, display.height / DESIGN_HEIGHT)
        self.left = int((display.width - DESIGN_WIDTH * self.scale) / 2)
        self.top = int((display.height - DESIGN_HEIGHT * self.scale) / 2)
        self.installing = False

    def submit(self, message, job, result, after_error, *, retry=None):
        self.press = None
        self.slider = Slide()
        self.transfer = ("", 0, 0)
        self.installing = False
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
        self.installing = True

    def ready_to_reboot(self, _):
        self.stage = "reboot"

    def box(self, x, y, width, height):
        """Convert a design rectangle to screen edges."""
        return (self.left + int(x * self.scale), self.top + int(y * self.scale),
                self.left + int((x + width) * self.scale), self.top + int((y + height) * self.scale))

    def fill(self, x, y, width, height, color):
        left, top, right, bottom = self.box(x, y, width, height)
        self.display.rect(left, top, right - left, bottom - top, color)

    def fit(self, text, size, width):
        """Shorten text that would run past its space."""
        pixels, limit = int(size * self.scale), int(width * self.scale)
        if self.display.measure(pixels, text) <= limit:
            return text
        while text and self.display.measure(pixels, text + "...") > limit:
            text = text[:-1]
        return text + "..."

    def label(self, x, baseline, text, size=16, color=TEXT, width=None):
        text = self.fit(text, size, DESIGN_WIDTH - MARGIN - x if width is None else width)
        self.display.text(self.left + int(x * self.scale), self.top + int(baseline * self.scale),
                          int(size * self.scale), text, color)

    def centered(self, x, y, width, height, text, size, color=TEXT):
        text = self.fit(text, size, width - 8)
        left, top, right, bottom = self.box(x, y, width, height)
        pixels = int(size * self.scale)
        self.display.text((left + right - self.display.measure(pixels, text)) // 2,
                          (top + bottom) // 2 + pixels * 3 // 8, pixels, text, color)

    def paragraph(self, x, baseline, text, size=16, color=MUTED, width=None, lines=4):
        width = DESIGN_WIDTH - MARGIN - x if width is None else width
        pixels = int(size * self.scale)
        rows = []
        for word in text.split():
            joined = f"{rows[-1]} {word}" if rows else word
            if rows and self.display.measure(pixels, joined) <= int(width * self.scale):
                rows[-1] = joined
            else:
                rows.append(word)
        for index, row in enumerate(rows[:lines]):
            self.label(x, baseline + index * (size + 6), row, size, color, width)

    def button(self, x, y, width, height, label, action, primary=False, size=16):
        self.fill(x, y, width, height, PRIMARY if primary else CARD)
        self.centered(x, y, width, height, label, size)
        self.buttons.append((self.box(x, y, width, height), action))

    def row(self, y, height, entries, size=16):
        """Lay out equal-width buttons from (label, action, primary) entries."""
        gap = 8
        width = (CONTENT - gap * (len(entries) - 1)) / len(entries)
        for index, (label, action, primary) in enumerate(entries):
            self.button(MARGIN + index * (width + gap), y, width, height, label, action, primary, size)

    def header(self, text):
        self.label(MARGIN, 26, text, 20, width=380)
        if self.stage == "password":
            self.button(424, 4, 96, 32, "Back", lambda: self.show_networks(self.networks), size=14)
        elif self.reason == "agnos" and self.stage in ("networks", "channel", "review", "error"):
            self.button(424, 4, 96, 32, "Exit", self.stop, size=14)

    def draw(self):
        self.buttons.clear()
        self.track = None
        self.display.rect(0, 0, self.display.width, self.display.height, BACKGROUND)
        draw = getattr(self, f"draw_{self.stage}", None)
        if draw is None:
            self.header("Ground Control")
        else:
            draw()
        self.display.present()

    def draw_wait(self):
        self.header("Ground Control")
        message, done, total = self.transfer
        self.label(MARGIN, 76, message or self.message, 18)
        if total > 0:
            done = max(0, min(done, total))
            self.fill(MARGIN, 94, CONTENT, 14, CARD)
            self.fill(MARGIN, 94, CONTENT * done / total, 14, PRIMARY)
            self.label(MARGIN, 134, f"{done * 100 // total}%", 16, MUTED)
        if self.installing:
            self.label(MARGIN, 162, "Keep external power connected.", 16, MUTED)
        if self.cancellation and self.cancellation.available():
            self.row(182, 46, [("Cancel", self.cancellation.cancel, False)])

    def draw_error(self):
        self.header("Ground Control")
        self.paragraph(MARGIN, 72, self.error, 18)
        if self.retry is not None:
            self.row(182, 46, [("Try again", self.retry, False)])
        elif self.error.startswith("Wi-Fi could not start"):
            self.label(MARGIN, 212, "Use USB recovery", 18, MUTED)
        else:
            self.row(182, 46, [("Scan Wi-Fi", self.scan, False)])

    def draw_networks(self):
        self.header("Connect to Wi-Fi")
        for index, network in enumerate(self.networks[self.page:self.page + 3]):
            self.button(MARGIN, 42 + 46 * index, CONTENT, 40, network.name,
                        lambda selected=network: self.choose(selected))
        if not self.networks:
            self.label(MARGIN, 90, "No supported networks found", 16, MUTED)
        entries = []
        if self.page:
            entries.append(("Previous", lambda: self.change_page(-3), False))
        if len(self.networks) > self.page + 3:
            entries.append(("More networks", lambda: self.change_page(3), False))
        entries.append(("Scan again", self.scan, False))
        self.row(188, 44, entries)

    def draw_password(self):
        self.header(self.network.name)
        self.label(MARGIN, 54, "Password  " + "*" * len(self.password), 16, MUTED)
        rows = KEY_ROWS[self.keys]
        pitch = 126 / len(rows)
        for index, row in enumerate(rows):
            cell = CONTENT / len(rows[0])
            for column, key in enumerate(row):
                self.button(MARGIN + cell * column, 62 + pitch * index, cell - 3, pitch - 4, key,
                            lambda value=key: self.enter(value), size=18)
        self.row(192, 44, [(KEY_LABELS[self.keys], self.cycle_keys, False),
                           ("Space", lambda: self.enter(" "), False), ("Delete", self.backspace, False),
                           ("Join", self.connect, True)])

    def draw_channel(self):
        self.header("Choose a StarPilot release")
        self.row(60, 100, [("Stable", lambda: self.channel("stable"), True),
                           ("Testing", lambda: self.channel("testing"), False)], size=24)
        self.row(182, 46, [("Change Wi-Fi", self.scan, False)])

    def draw_review(self):
        release, plan = self.selected, self.plan
        self.header("Verified " + release.channel.title())
        facts = [release.model, f"AGNOS {release.agnos_version}", f"Revision {release.revision[:12]}"]
        if plan is not None:
            facts.append(f"Slot {plan.original.upper()} to {plan.target.upper()}")
        for index, fact in enumerate(facts):
            self.label(MARGIN, 54 + 21 * index, fact, 14, width=204)
        column = 228
        if plan is None:
            self.paragraph(column, 54, self.admission_error, 15, lines=5)
        else:
            if self.offline:
                self.paragraph(column, 54, "Resume the saved installation with its saved Wi-Fi profile.", 15)
            else:
                self.label(column, 54, "Erases software, settings,", 15)
                self.label(column, 75, "recordings, accounts, SSH keys", 15)
                self.label(column, 96, "and other saved Wi-Fi.", 15)
                self.label(column, 117, "Keeps Wi-Fi: " + self.network.name, 15, MUTED)
            extra = {(True, True): "Reformats userdata, erases recording drive.",
                     (True, False): "Userdata will be reformatted.",
                     (False, True): "Also erases the recording drive."}.get((plan.reformat, plan.media))
            if extra:
                self.label(column, 138, extra, 13, MUTED)
            self.draw_slider("Slide to resume" if self.offline else
                             "Slide to reformat and install" if plan.reformat else "Slide to erase and install")
        if not self.offline:
            self.row(200, 36, [("Choose another release", lambda: self.joined(None), False)], size=14)
        elif plan is None:
            self.row(200, 36, [("Check again", self.begin, False)], size=14)

    def draw_slider(self, text):
        top, height = 146, 48
        self.track = self.box(MARGIN, top, CONTENT, height)
        left, upper, right, lower = self.track
        handle = lower - upper
        self.display.rect(left, upper, right - left, handle, PRIMARY)
        self.centered(MARGIN + height, top, CONTENT - height, height, text, 18)
        start = left if self.slider.position is None else max(left, min(self.slider.position - handle // 2, right - handle))
        self.display.rect(start, upper, handle, handle, TEXT)
        self.display.text(start + handle // 3, upper + handle * 2 // 3, int(22 * self.scale), ">", BACKGROUND)

    def draw_reboot(self):
        self.header("Installation staged")
        self.label(MARGIN, 80, "StarPilot checks its first boot after restart.", 18)
        self.label(MARGIN, 108, "Keep external power connected.", 18, MUTED)
        self.row(164, 60, [("Reboot into StarPilot", self.recovery.reboot, True)], size=20)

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
