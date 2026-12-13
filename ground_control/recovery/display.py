"""The built-in panel and touchscreen."""

import array
import ctypes
import os
import pwd
import socket
import struct
import subprocess
from pathlib import Path

from ground_control.release import require
from ground_control.recovery import art
from ground_control.recovery.assets import FONTS, LIBRARIES

BACKLIGHT = Path("/sys/class/backlight/panel0-backlight")
INPUTS = Path("/sys/class/input")
WEIGHTS = {"regular": 0, "medium": 1, "semibold": 2, "bold": 3}
ABS_MT_POSITION_X = 0x35


def wake_panel(backlight=BACKLIGHT):
    """Light the panel as comma's UI does. Nothing else does this in the recovery ramdisk."""
    try:
        (backlight / "bl_power").write_text("0")
        maximum = int((backlight / "max_brightness").read_text().strip())
        (backlight / "brightness").write_text(str(maximum * 65 // 100))
    except (OSError, ValueError):
        pass


def find_touchscreen(inputs=INPUTS):
    """comma's panels report as fts_ts. Fall back to any other multitouch device."""
    fallback = None
    for event in sorted(inputs.glob("event*")):
        try:
            if (event / "device/name").read_text().strip() == "fts_ts":
                return event.name
            words = (event / "device/capabilities/abs").read_text().split()
            if fallback is None and int("".join(word.zfill(16) for word in words) or "0", 16) >> ABS_MT_POSITION_X & 1:
                fallback = event.name
        except (OSError, ValueError):
            continue
    return fallback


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


def bind(lib):
    number, color, text = ctypes.c_int, ctypes.c_uint32, ctypes.c_char_p
    pointer = ctypes.POINTER(ctypes.c_int)
    signatures = {
        "gc_open": (text, text, number),
        "gc_font": (number, text),
        "gc_clip": (number,) * 4,
        "gc_rect": (number, number, number, number, color, number),
        "gc_round": (number, number, number, number, number, color, number),
        "gc_line": (number, number, number, number, color),
        "gc_glow": (number, number, number, color, number),
        "gc_image": (number, number, number, number, text, number),
        "gc_measure": (number, number, text),
        "gc_text": (number, number, number, number, text, color, number),
        "gc_touch": (pointer, pointer),
    }
    for name, arguments in signatures.items():
        getattr(lib, name).argtypes = arguments
    return lib


def leave_background_group(cpusets=Path("/dev/cpusets/cgroup.procs")):
    """AGNOS keeps what systemd starts on two cores at idle I/O priority. Move out, as comma's app does."""
    try:
        cpusets.write_text(str(os.getpid()))
        subprocess.run(["/usr/bin/ionice", "-c", "best-effort", "-n", "4", "-p", str(os.getpid())], check=False)
    except OSError:
        pass  # Older AGNOS has no background group.


def load_screen(root):
    """Load screen.so, after any libraries the package carries for it."""
    for name in LIBRARIES:
        if (root / name).exists():
            ctypes.CDLL(str(root / name), mode=ctypes.RTLD_GLOBAL)
    return bind(ctypes.CDLL(str(root / "screen.so")))


class Display:
    def __init__(self, root, use_agnos_display=False):
        self.root = root
        self.images = {}
        self.display_connection = None
        self.lib = load_screen(root)
        touchscreen = find_touchscreen()
        require(touchscreen is not None, "The touchscreen was not detected")
        self.display_connection, card = borrow_drm_card() if use_agnos_display else (None, -1)
        try:
            result = self.lib.gc_open(b"/dev/dri/card0", f"/dev/input/{touchscreen}".encode(), card)
        finally:
            if card >= 0:
                os.close(card)
        if result:
            self.close()
            raise ValueError(f"Could not open the built-in display ({result})")
        self.load_fonts(root)
        self.width, self.height = self.lib.gc_width(), self.lib.gc_height()
        wake_panel()

    def load_fonts(self, root):
        for index, name in enumerate(FONTS):
            require(self.lib.gc_font(index, bytes(root / name)) == 0, f"Could not load {name}")

    def close(self):
        self.lib.gc_close()
        if self.display_connection is not None:
            self.display_connection.close()

    def clip(self, x=0, y=0, width=-1, height=-1):
        self.lib.gc_clip(x, y, width, height)

    def rect(self, x, y, width, height, color, alpha=255):
        self.lib.gc_rect(x, y, width, height, color, alpha)

    def round(self, x, y, width, height, radius, color, alpha=255):
        self.lib.gc_round(x, y, width, height, radius, color, alpha)

    def line(self, x, y, end_x, end_y, color):
        self.lib.gc_line(x, y, end_x, end_y, color)

    def glow(self, x, y, radius, color, alpha):
        self.lib.gc_glow(x, y, radius, color, alpha)

    def load(self, name):
        if name not in self.images:
            self.images[name] = art.load(self.root / f"{name}.gci")
        return self.images[name]

    def image_size(self, name):
        return self.load(name)[:2]

    def image(self, name, x, y, alpha=255):
        width, height, pixels = self.load(name)
        self.lib.gc_image(x, y, width, height, pixels, alpha)

    def measure(self, size, weight, text):
        return self.lib.gc_measure(WEIGHTS[weight], size, text.encode("utf-8", "replace"))

    def text(self, x, y, size, weight, text, color, alpha=255):
        self.lib.gc_text(x, y, WEIGHTS[weight], size, text.encode("utf-8", "replace"), color, alpha)

    def present(self):
        self.lib.gc_present()

    def poll(self):
        x, y = ctypes.c_int(), ctypes.c_int()
        event = self.lib.gc_touch(ctypes.byref(x), ctypes.byref(y))
        return event, x.value, y.value
