"""The built-in display as the owner sees it: a portrait panel mounted landscape."""

import ctypes
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from ground_control.recovery.install import Review
from ground_control.recovery.network import Network
from ground_control.recovery.ui import Display, Screen
from ground_control.test_transaction import fixture_release

ROOT = Path(__file__).resolve().parent
FONT = ROOT.parent / "assets/sora.ttf"
PANELS = {"comma four": (240, 536), "comma 3X": (1080, 2160)}
EVENT = struct.Struct("=qqHHi")  # struct input_event on a 64-bit kernel
EV_SYN, EV_ABS, SLOT, POSITION_X, POSITION_Y, TRACKING_ID = 0, 3, 0x2F, 0x35, 0x36, 0x39


def toolchain():
    if not (shutil.which("cc") and shutil.which("pkg-config")):
        return None
    result = subprocess.run(["pkg-config", "--cflags", "--libs", "libdrm", "freetype2"], text=True, capture_output=True)
    return result.stdout.split() if result.returncode == 0 else None


class MemoryDisplay(Display):
    """The production drawing and touch code over a memory panel."""

    def __init__(self, library, panel, flipped=False):
        self.lib = library
        self.lib.gc_text.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
        self.lib.gc_rect.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint32)
        self.lib.gc_measure.argtypes = (ctypes.c_int, ctypes.c_char_p)
        self.lib.gc_touch.argtypes = (ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int))
        self.lib.gc_test_panel.restype = ctypes.c_uint32
        self.lib.gc_test_canvas.restype = ctypes.c_void_p
        self.panel, self.flipped = panel, flipped
        reader, self.writer = os.pipe()
        os.set_blocking(reader, False)
        self.reader = reader
        assert self.lib.gc_test_open(*panel, flipped, bytes(FONT), reader) == 0
        self.width, self.height = self.lib.gc_width(), self.lib.gc_height()
        self.written = []

    def close(self):
        self.lib.gc_test_close()
        os.close(self.reader)
        os.close(self.writer)

    def text(self, x, baseline, size, text, color=0xF2F7F4):
        self.written.append((x, baseline, size, text))
        super().text(x, baseline, size, text, color)

    def panel_point(self, left, top):
        """Where a point the owner sees lands on the panel, per comma's display driver."""
        width, height = self.panel
        return (top, height - 1 - left) if self.flipped else (width - 1 - top, left)

    def finger(self, left=None, top=None):
        """Touch or lift at a point the owner sees, then return what the UI reads."""
        events = [(EV_ABS, SLOT, 0)]
        if left is None:
            events.append((EV_ABS, TRACKING_ID, -1))
        else:
            panel_x, panel_y = self.panel_point(left, top)
            events += [(EV_ABS, TRACKING_ID, 1), (EV_ABS, POSITION_X, panel_x), (EV_ABS, POSITION_Y, panel_y)]
        events.append((EV_SYN, 0, 0))
        os.write(self.writer, b"".join(EVENT.pack(0, 0, *event) for event in events))
        return self.poll()


def review_fixture(media=False, reformat=False):
    return Review(fixture_release(), "comma mici", "userdata", "a", "b", reformat, False, "uuid" if media else "")


def screens(display):
    """Yield every page with the longest content it needs to hold."""
    recovery = Mock()
    screen = Screen(display, recovery, "agnos")
    network = Network(b"An unusually long wireless network name", "WPA2 Personal", -40)
    screen.networks = [network] * 7
    screen.network = network
    screen.page = 3
    screen.selected = fixture_release()
    screen.admission_error = "Installation requires external power, a parked device and stopped userdata writers"
    screen.error = "Could not verify the saved installation. Use USB recovery if this persists."
    screen.retry = None
    screen.message = "Downloading xbl_config"
    for stage in ("networks", "channel", "error", "reboot"):
        screen.stage = stage
        yield stage, screen
    screen.stage = "password"
    screen.password = "x" * 24
    for keys in range(4):
        screen.keys = keys
        yield f"password-{keys}", screen
    screen.stage = "wait"
    screen.installing = True
    screen.transfer = ("Downloading system", 3, 4)
    screen.cancellation = Mock()
    yield "wait", screen
    screen.stage = "review"
    for name, plan, offline in (("review", review_fixture(media=True, reformat=True), False),
                                ("resume", review_fixture(), True), ("blocked", None, False)):
        screen.plan, screen.offline = plan, offline
        yield name, screen
    screen.executor.shutdown()


@unittest.skipUnless(toolchain(), "Needs a C compiler with libdrm and FreeType headers")
class ScreenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.TemporaryDirectory()
        library = Path(cls.build.name, "screen_test.so")
        subprocess.run(["cc", "-O2", "-Wall", "-Wextra", "-Werror", "-fPIC", "-shared",
                        ROOT / "recovery/screen_test.c", "-o", library, *toolchain()], check=True)
        cls.library = ctypes.CDLL(str(library))

    @classmethod
    def tearDownClass(cls):
        cls.build.cleanup()

    def display(self, panel, flipped=False):
        display = MemoryDisplay(self.library, panel, flipped)
        self.addCleanup(display.close)
        return display

    def test_drawing_and_touch_share_the_mounted_orientation(self):
        for flipped in (False, True):
            with self.subTest(flipped=flipped):
                display = self.display((240, 536), flipped)
                self.assertEqual((display.width, display.height), (536, 240))
                display.rect(10, 20, 1, 1, 0xABCDEF)
                display.present()
                self.assertEqual(self.library.gc_test_panel(*((20, 525) if flipped else (219, 10))), 0xABCDEF)
                self.assertEqual(display.finger(10, 20), (1, 10, 20))
                self.assertEqual(display.finger(500, 200), (2, 500, 200))
                self.assertEqual(display.finger(), (3, 500, 200))

    def test_orientation_follows_the_board_identifier(self):
        with tempfile.TemporaryDirectory() as work:
            for content, expected in (("1\n", 1), ("0\n", 0), ("2\n", 0), ("board", -1)):
                source = Path(work, "som_id")
                source.write_text(content)
                self.assertEqual(self.library.gc_test_orientation(bytes(source)), expected, content)
            self.assertEqual(self.library.gc_test_orientation(bytes(Path(work, "absent"))), 0)

    def test_every_page_fits_both_screen_sizes(self):
        for model, panel in PANELS.items():
            display = self.display(panel)
            for name, screen in screens(display):
                with self.subTest(model=model, page=name):
                    display.written.clear()
                    screen.draw()
                    self.assertTrue(display.written)
                    for left, baseline, size, text in display.written:
                        self.assertGreaterEqual(left, 0, text)
                        self.assertLessEqual(left + display.measure(size, text), display.width, text)
                        self.assertTrue(0 < baseline <= display.height, text)
                    boxes = [box for box, _ in screen.buttons] + ([screen.track] if screen.track else [])
                    for index, (left, top, right, bottom) in enumerate(boxes):
                        self.assertTrue(0 <= left < right <= display.width and 0 <= top < bottom <= display.height, name)
                        for other in boxes[index + 1:]:
                            self.assertTrue(right <= other[0] or other[2] <= left or bottom <= other[1]
                                            or other[3] <= top, f"Overlapping controls on {name}")

    def test_the_erase_scope_is_never_shortened(self):
        for model, panel in PANELS.items():
            display = self.display(panel)
            for name, screen in screens(display):
                if name not in ("review", "resume", "blocked"):
                    continue
                for media, reformat in ((False, False), (False, True), (True, False), (True, True)):
                    with self.subTest(model=model, page=name, media=media, reformat=reformat):
                        if screen.plan is not None:
                            screen.plan = review_fixture(media, reformat)
                        display.written.clear()
                        screen.draw()
                        shortened = [text for *_, text in display.written
                                     if text.endswith("...") and not text.startswith("Keeps Wi-Fi: ")]
                        self.assertEqual(shortened, [])

    def test_only_a_left_to_right_swipe_confirms_the_install(self):
        for model, panel in PANELS.items():
            for flipped in (False, True):
                with self.subTest(model=model, flipped=flipped):
                    display = self.display(panel, flipped)
                    screen = next(page for name, page in screens(display) if name == "review")
                    screen.draw()
                    left, top, right, bottom = screen.track
                    handle, middle = bottom - top, (top + bottom) // 2

                    def swipe(points):
                        confirmed = False
                        for point in (*points, None):
                            event, x, y = display.finger(*point) if point else display.finger()
                            confirmed = screen.slider.update(event, x, y, screen.track) or confirmed
                        return confirmed

                    across = [(left + handle // 2, middle), ((left + right) // 2, middle), (right - handle // 4, middle)]
                    self.assertFalse(swipe(list(reversed(across))))
                    self.assertFalse(swipe([(left + handle // 2, middle), (left + handle // 2, bottom + handle)]))
                    self.assertTrue(swipe(across))
                    screen.executor.shutdown()


if __name__ == "__main__":
    unittest.main()
