"""The built-in display as the owner sees it: a portrait panel mounted landscape."""

import ctypes
import os
import shutil
import string
import struct
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ground_control.recovery import art, big, mici
from ground_control.recovery.assets import compile_screen, copy_art
from ground_control.recovery.display import Display, bind, find_touchscreen
from ground_control.recovery.install import Review
from ground_control.recovery.network import Network
from ground_control.recovery.preview import PreviewBackend, PreviewScreen
from ground_control.recovery.ui import Screen
from ground_control.test_transaction import fixture_release

ROOT = Path(__file__).resolve().parent
PANELS = {"comma four": (240, 536), "comma 3X": (1080, 2160)}
EVENT = struct.Struct("=qqHHi")  # struct input_event on a 64-bit kernel
EV_SYN, EV_ABS, SLOT, POSITION_X, POSITION_Y, TRACKING_ID = 0, 3, 0x2F, 0x35, 0x36, 0x39
LONG_NAME = b"An unusually long wireless network name"


def toolchain():
    if not (shutil.which("cc") and shutil.which("pkg-config")):
        return None
    result = subprocess.run(["pkg-config", "--cflags", "--libs", "libdrm", "freetype2"], text=True, capture_output=True)
    return result.stdout.split() if result.returncode == 0 else None


class MemoryDisplay(Display):
    """The production drawing and touch code over a memory panel."""

    def __init__(self, build, panel, flipped=False):
        self.root = build
        self.images = {}
        self.lib = bind(ctypes.CDLL(str(build / "screen_test.so")))
        self.lib.gc_test_panel.restype = ctypes.c_uint32
        self.lib.gc_test_canvas.restype = ctypes.c_void_p
        self.panel, self.flipped = panel, flipped
        self.reader, self.writer = os.pipe()
        os.set_blocking(self.reader, False)
        assert self.lib.gc_test_open(*panel, flipped, self.reader) == 0
        self.load_fonts(build)
        self.width, self.height = self.lib.gc_width(), self.lib.gc_height()
        self.written = []

    def close(self):
        self.lib.gc_test_close()
        os.close(self.reader)
        os.close(self.writer)

    def text(self, x, y, size, weight, text, color, alpha=255):
        self.written.append((x, y, size, weight, text))
        super().text(x, y, size, weight, text, color, alpha)

    def canvas(self):
        return ctypes.string_at(self.lib.gc_test_canvas(), self.width * self.height * 4)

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
    screen = Screen(display, Mock(), "agnos", clock=lambda: 0.0)
    network = Network(LONG_NAME, "WPA2 Personal", -40)
    screen.networks = [network] * 7
    screen.network = network
    screen.selected = fixture_release()
    screen.unavailable = "Stop what is still writing userdata: updated (2301)"
    screen.error = "Could not verify the saved installation. Use USB recovery if this persists."
    screen.detail = "Release signature did not verify against the bundled public key for this channel"
    screen.message = "Downloading xbl_config"
    for stage in ("networks", "channel", "error", "reboot"):
        screen.show(stage)
        yield stage, screen
    screen.show("password")
    screen.password = "x" * 40
    for layout in ("lower", "upper", "numbers", "specials"):
        screen.keys = layout
        yield f"password-{layout}", screen
    screen.show("wait")
    screen.installing = True
    screen.transfer = ("Downloading system", 3, 4)
    screen.cancellation = Mock()
    yield "wait", screen
    screen.transfer = ("", 0, 0)
    yield "starting", screen
    for name, plan, offline in (("review", review_fixture(media=True, reformat=True), False),
                                ("resume", review_fixture(), True), ("blocked", None, False)):
        screen.plan, screen.offline = plan, offline
        screen.show("review")
        yield name, screen
    if display.width < 1000:
        screen.plan, screen.offline = review_fixture(media=True, reformat=True), False
        screen.show("confirm")
        yield "confirm", screen
    screen.executor.shutdown()


def views(screen):
    """Draw the page at each place it can be scrolled to, so every card is seen in full."""
    screen.scroll = 0
    screen.draw()
    items = list(screen.items)
    if not items:
        positions = [0, screen.scroll_max] if screen.scroll_max else [0]
        for position in positions:
            screen.scroll = position
            screen.display.written.clear()
            screen.draw()
            yield None
        return
    limit = screen.scroll_max
    for left, width in items:
        screen.scroll = max(0, min(left + width // 2 - screen.display.width // 2, limit))
        screen.display.written.clear()
        screen.draw()
        yield left - screen.scroll, width


@unittest.skipUnless(toolchain(), "Needs a C compiler with libdrm and FreeType headers")
class ScreenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.build = Path(cls.temporary.name)
        compile_screen(cls.build / "screen_test.so", ROOT / "recovery/screen_test.c")
        copy_art(cls.build)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def display(self, panel, flipped=False):
        display = MemoryDisplay(self.build, panel, flipped)
        self.addCleanup(display.close)
        return display

    def screen(self, display, name):
        screen = next(page for label, page in screens(display) if label == name)
        self.addCleanup(screen.executor.shutdown)
        screen.draw()
        return screen

    def swipe(self, screen, points):
        for point in (*points, None):
            screen.touch(*(screen.display.finger(*point) if point else screen.display.finger()))
            screen.draw()

    def tap(self, screen, box):
        self.swipe(screen, [((box[0] + box[2]) // 2, (box[1] + box[3]) // 2)])

    def test_drawing_and_touch_share_the_mounted_orientation(self):
        for flipped in (False, True):
            with self.subTest(flipped=flipped):
                display = self.display((240, 536), flipped)
                self.assertEqual((display.width, display.height), (536, 240))
                for color in (0xABCDEF, 0x123456):  # Both buffers of the page flip.
                    display.rect(10, 20, 1, 1, color)
                    display.present()
                    self.assertEqual(self.panel_pixel(display, flipped), color)
                self.assertEqual(display.finger(10, 20), (1, 10, 20))
                self.assertEqual(display.finger(500, 200), (2, 500, 200))
                self.assertEqual(display.finger(), (3, 500, 200))

    def panel_pixel(self, display, flipped):
        return display.lib.gc_test_panel(*((20, 525) if flipped else (219, 10)))

    def test_orientation_follows_the_board_identifier(self):
        display = self.display((240, 536))
        with tempfile.TemporaryDirectory() as work:
            for content, expected in (("1\n", 1), ("0\n", 0), ("2\n", 0), ("board", -1)):
                source = Path(work, "som_id")
                source.write_text(content)
                self.assertEqual(display.lib.gc_test_orientation(bytes(source)), expected, content)
            self.assertEqual(display.lib.gc_test_orientation(bytes(Path(work, "absent"))), 0)

    def test_every_page_fits_both_screen_sizes(self):
        for model, panel in PANELS.items():
            display = self.display(panel)
            for name, screen in screens(display):
                for item in views(screen):
                    with self.subTest(model=model, page=name, item=item):
                        self.assertTrue(display.written or name == "confirm")
                        # Only a network's own name may be cut short.
                        shortened = [text for *_, text in display.written if text.endswith("...")
                                     and text != "enter password..."
                                     and text[:-3].split('"')[-1].split(": ")[-1] not in LONG_NAME.decode()]
                        self.assertEqual(shortened, [])
                        for left, top, size, weight, text in display.written:
                            right = left + display.measure(size, weight, text)
                            if item and item[0] <= left < item[0] + item[1]:
                                self.assertLessEqual(right, item[0] + item[1], f"{text} runs past its card")
                            elif not item:
                                self.assertTrue(0 <= left and right <= display.width, text)
                            self.assertTrue(0 <= top and top + size <= display.height + size // 8, text)
                        boxes = [box for box, _ in screen.buttons] + ([screen.track] if screen.track else [])
                        for index, (left, top, right, bottom) in enumerate(boxes):
                            self.assertTrue(0 <= left < right <= display.width and 0 <= top < bottom <= display.height)
                            for other in boxes[index + 1:]:
                                self.assertTrue(right <= other[0] or other[2] <= left or bottom <= other[1]
                                                or other[3] <= top, f"Overlapping controls on {name}")

    def test_the_erase_scope_is_never_shortened(self):
        for model, panel in PANELS.items():
            for media, reformat in ((False, False), (False, True), (True, False), (True, True)):
                display = self.display(panel)
                for name, screen in screens(display):
                    if name not in ("review", "blocked"):
                        continue
                    with self.subTest(model=model, page=name, media=media, reformat=reformat):
                        if screen.plan is not None:
                            screen.plan = review_fixture(media, reformat)
                        words = []
                        for item in views(screen):
                            texts = [entry[-1] for entry in display.written]
                            words += texts
                            self.assertEqual([text for text in texts if text.endswith("...")
                                              and not LONG_NAME.decode().startswith(text[:-3].split(": ")[-1])], [])
                        page = " ".join(words)
                        if name == "blocked":
                            self.assertIn("writing userdata", page)
                            continue
                        for promise in ("recordings", "SSH", "saved", "An unusually"):
                            self.assertIn(promise, page)
                        if media:
                            self.assertIn("recording drive", " ".join(page.split()))
                        if reformat:
                            self.assertIn("eformat", page)

    def slide_page(self, display):
        screen = self.screen(display, "review" if display.width > 1000 else "confirm")
        screen.install = Mock()
        left, top, right, bottom = screen.track
        middle = (top + bottom) // 2
        ends = (left + screen.handle // 2, middle), (right - screen.handle // 2, middle)
        start, end = ends if screen.slider.direction > 0 else ends[::-1]
        beyond = end[0] + screen.slider.direction * screen.handle // 3, middle
        return screen, [start, ((start[0] + end[0]) // 2, middle), end, beyond]

    def test_github_recovery_controls_and_consent(self):
        for model, panel in PANELS.items():
            with self.subTest(model=model):
                backend = PreviewBackend(pace=0)
                screen = PreviewScreen(self.display(panel), backend, 300)
                self.addCleanup(screen.executor.shutdown)
                screen.joined(None)
                screen.draw()
                self.assertIsNone(screen.option_items()[3][2])
                screen.option_items()[1][2]()
                screen.draw()
                screen.option_items()[2][2]()

                def enter(value):
                    screen.password = value
                    screen.draw()
                    self.assertTrue(screen.password_ready)
                    screen.connect()
                    screen.draw()

                enter("example")
                enter("topic/new")
                self.assertEqual(screen.options.repo, "example/openpilot")
                screen.option_items()[2][2]()
                screen.option_items()[3][2]()
                screen.option_items()[4][2]()
                enter("someone")
                screen.option_items()[5][2]()
                enter("Demo")
                enter("secret-key")
                self.assertNotIn(screen.options.psk, repr(screen.options))
                screen.option_items()[7][2]()
                screen.task.result(timeout=5)
                screen.poll_job()
                screen.draw()
                self.assertEqual(screen.stage, "summary")
                self.assertNotIn("secret-key", str(screen.summary()))
                self.assertNotIn(screen.options.psk, str(screen.summary()))
                if model == "comma four":
                    screen.scroll = screen.scroll_max
                    screen.draw()
                    screen.buttons[-1][1]()
                    screen.draw()
                    self.assertEqual(screen.stage, "confirm")
                elif not screen.track:
                    screen.buttons[-1][1]()
                    screen.draw()
                left, top, right, bottom = screen.track
                middle = (top + bottom) // 2
                ends = [(left + screen.handle // 2, middle), ((left + right) // 2, middle),
                        (right - screen.handle // 2, middle)]
                self.swipe(screen, ends[::screen.slider.direction])
                screen.task.result(timeout=5)
                screen.poll_job()
                screen.draw()
                self.assertEqual(screen.stage, "reboot")
                screen.edit_options()
                screen.option_items()[2][2]()
                self.assertFalse(screen.options.psk or screen.options.ssh or screen.options.install)

    def test_one_swipe_direction_confirms_the_install(self):
        for model, panel in PANELS.items():
            for flipped in (False, True):
                with self.subTest(model=model, flipped=flipped):
                    screen, across = self.slide_page(self.display(panel, flipped))
                    # openpilot's comma four sliders run right to left; comma 3 and 3X run left to right.
                    self.assertEqual(across[-1][0] > across[0][0], model == "comma 3X")
                    self.swipe(screen, across[::-1])
                    self.swipe(screen, across[:2])
                    self.swipe(screen, [across[0], (across[0][0], screen.display.height - 1)])
                    self.swipe(screen, [across[0], across[-1]][:1])
                    screen.install.assert_not_called()
                    self.swipe(screen, across)
                    screen.install.assert_called_once_with()

    def test_a_finished_job_cancels_the_touch_in_progress(self):
        screen, across = self.slide_page(self.display(PANELS["comma 3X"]))
        screen.touch(*screen.display.finger(*across[0]))
        screen.show("review")
        screen.draw()
        for point in across[1:]:
            screen.touch(*screen.display.finger(*point))
        screen.touch(*screen.display.finger())
        screen.install.assert_not_called()

    def test_comma_four_pages_scroll_and_swipe_back(self):
        screen = self.screen(self.display(PANELS["comma four"]), "networks")
        screen.choose = Mock()
        self.assertEqual(len(screen.buttons), 4)
        self.assertEqual(screen.view.card_stops(), [0, 536])
        self.swipe(screen, [(500, 120), (250, 120)])
        self.assertGreater(screen.scroll, 0)
        screen.choose.assert_not_called()
        screen.show("channel")
        screen.channel = Mock()
        screen.draw()
        self.assertEqual(screen.scroll_max, 0)
        self.assertEqual(len(screen.buttons), 2)
        for (box, _), channel in zip(screen.buttons, ("stable", "testing")):
            self.tap(screen, box)
            screen.channel.assert_called_once_with(channel)
            screen.channel.reset_mock()
        screen.show("review")
        screen.plan, screen.offline = review_fixture(), False
        screen.draw()
        self.swipe(screen, [(270, 40), (272, 90), (274, 200)])
        self.assertEqual(screen.stage, "channel")

    def test_four_review_swipes_move_one_page_even_with_batched_input(self):
        screen = self.screen(self.display(PANELS["comma four"]), "review")
        stops = screen.view.card_stops()
        self.assertEqual(stops, [0, 536, 1072, 1608])
        self.assertEqual(stops[-1], screen.scroll_max)
        screen.clock = iter(i * 0.00001 for i in range(10000)).__next__

        def swipe(points, expected):
            self.swipe(screen, [(x, 120) for x in points])
            for _ in range(30):
                screen.tick(0.02)
            self.assertEqual(screen.scroll, expected)
            self.assertIsNone(screen.snap_target)
            self.assertEqual(screen.stage, "review")
            screen.draw()

        swipe([300, 270], 0)
        for stop in stops[1:]:
            swipe([530, 460, 210, 2], stop)
        swipe([500, 50], stops[-1])
        for stop in reversed(stops[:-1]):
            swipe([30, 140], stop)
        swipe([25, 520], 0)

    def type_on(self, screen, text):
        """Find each character's key by its drawn position and tap it."""
        if screen.display.width < 1000:
            keys = {key: (round(x), round(y)) for key, x, y in screen.view.keys()}
        else:
            keys, draw_key = {}, screen.view.key

            def spy(key, x, y, width, height):
                keys[key] = round(x + width / 2), round(y + height / 2)
                draw_key(key, x, y, width, height)

            screen.view.key = spy
            screen.draw()
        for character in text:
            self.swipe(screen, [keys[character]])

    def test_typing_a_password_by_touch(self):
        for model, panel in PANELS.items():
            with self.subTest(model=model):
                screen = self.screen(self.display(panel), "password-lower")
                screen.keys, screen.password = "lower", ""
                screen.connect = Mock()
                screen.draw()
                self.type_on(screen, "hunter")
                self.assertEqual(screen.password, "hunter")

    def test_four_saved_network_and_review_controls(self):
        screen = self.screen(self.display(PANELS["comma four"]), "networks")
        network = Network(b"Test Wi-Fi", "Saved", -45)
        screen.networks = [network]
        screen.choose = Mock()
        screen.draw()
        self.assertEqual(len(screen.buttons), 2)
        self.tap(screen, screen.buttons[0][0])
        screen.choose.assert_called_once_with(network)
        screen.show("review")
        screen.plan = review_fixture()
        screen.install = Mock()
        screen.draw()
        screen.scroll = screen.scroll_max
        screen.draw()
        self.assertEqual(len(screen.buttons), 2)
        self.tap(screen, screen.buttons[-1][0])
        self.assertEqual(screen.stage, "confirm")
        self.assertEqual(screen.track, (8, 131, 528, 232))
        self.swipe(screen, [(440, 60), (210, 60), (20, 60)])
        screen.install.assert_not_called()

    def test_four_password_arrow_accepts_tap_or_right_swipe_only_when_ready(self):
        screen = self.screen(self.display(PANELS["comma four"]), "password-lower")
        screen.connect = Mock()
        arrow = (48, 32)
        swipe = [arrow, (120, 36), (285, 41)]
        screen.password = "1234567"
        screen.draw()
        self.swipe(screen, swipe)
        self.swipe(screen, [arrow])
        screen.connect.assert_not_called()
        screen.password += "8"
        screen.draw()
        self.swipe(screen, [(250, 35), (380, 35)])
        self.swipe(screen, [arrow, (150, 35), (260, 125)])
        screen.connect.assert_not_called()
        for points in ([arrow], [arrow, (70, 34)], swipe):
            self.swipe(screen, points)
            screen.connect.assert_called_once_with()
            screen.connect.reset_mock()
        self.swipe(screen, [arrow, (50, 165)])
        screen.connect.assert_not_called()
        self.assertEqual(screen.stage, "networks")

    def test_guided_modes_from_boot_menu(self):
        for model, panel in PANELS.items():
            for index, mode in enumerate(("repair", "full", "reset", "advanced")):
                with self.subTest(model=model, mode=mode):
                    backend = PreviewBackend(pace=0)
                    backend.saved_install = lambda: None
                    backend.start = Mock()
                    backend.install_options = Mock(return_value="reboot")
                    screen = Screen(self.display(panel), backend, "requested")
                    self.addCleanup(screen.executor.shutdown)

                    def finish():
                        screen.task.result(timeout=5)
                        screen.poll_job()
                        screen.draw()

                    screen.begin()
                    finish()
                    self.assertEqual(screen.stage, "home")
                    backend.start.assert_not_called()
                    self.tap(screen, screen.buttons[index][0])
                    self.assertEqual(screen.mode, mode)
                    finish()
                    if mode == "reset":
                        backend.start.assert_not_called()
                        self.assertTrue(screen.direct_plan.options.factory_reset)
                        self.assertFalse(screen.direct_plan.options.flash)
                    else:
                        backend.start.assert_called_once_with()
                        self.assertEqual(screen.stage, "networks")
                        screen.choose(screen.networks[2])
                        finish()
                        if mode == "advanced":
                            self.assertEqual(screen.stage, "options")
                            continue
                        self.assertEqual(screen.stage, "source")
                        self.tap(screen, screen.buttons[1][0])
                        if mode == "full":
                            self.assertEqual(screen.stage, "options")
                            self.tap(screen, screen.buttons[3][0])
                        finish()
                        options = screen.direct_plan.options
                        self.assertEqual(options.branch, "testing")
                        self.assertTrue(options.flash)
                        self.assertEqual(options.install, mode == "full")
                        self.assertEqual(options.erase, mode == "full")
                    self.assertEqual(screen.stage, "summary")
                    backend.install_options.assert_not_called()
                    screen.back_to_choices()
                    self.assertIsNone(screen.direct_plan)
                    screen.home()
                    screen.draw()
                    self.assertFalse(screen.options.erase)
                    backend.install_options.assert_not_called()

    def test_the_preview_walks_from_wifi_to_reboot_and_leaves_when_idle(self):
        for model, panel in PANELS.items():
            with self.subTest(model=model):
                now = [0.0]
                screen = PreviewScreen(self.display(panel), PreviewBackend(pace=0), 300, clock=lambda: now[0])
                self.addCleanup(screen.executor.shutdown)

                def finish():
                    screen.task.result(timeout=10)
                    screen.poll_job()
                    screen.draw()

                screen.begin()
                self.assertEqual(screen.stage, "home")
                screen.start_mode("signed")
                finish()
                self.assertEqual(screen.stage, "networks")
                screen.choose(screen.networks[2])
                finish()
                self.assertEqual(screen.stage, "channel")
                screen.channel("stable")
                finish()
                self.assertEqual(screen.stage, "review")
                screen.install()
                finish()
                self.assertEqual(screen.stage, "reboot")
                now[0] = 301.0
                screen.tick(0.01)
                self.assertFalse(screen.running)


    def test_a_failed_resume_offers_retry_and_giving_up_while_userdata_is_untouched(self):
        for name, panel in PANELS.items():
            for untouched in (True, False):
                with self.subTest(panel=name, untouched=untouched):
                    job = Mock()
                    job.install.side_effect = ValueError("Inactive slot changed")
                    job.can_abort.return_value = untouched
                    screen = Screen(self.display(panel), job, "resume", clock=lambda: 0.0)
                    self.addCleanup(screen.executor.shutdown)
                    for attempt in (1, 2):
                        screen.begin() if attempt == 1 else screen.view.error_retry()[1]()
                        screen.task.exception(timeout=5)
                        with patch("traceback.print_exc"):
                            screen.poll_job()
                        self.assertEqual((screen.stage, screen.detail), ("error", "Inactive slot changed"))
                        self.assertEqual(job.install.call_count, attempt)
                    screen.draw()
                    screen.scroll = screen.scroll_max
                    screen.draw()
                    self.assertEqual(screen.cancel_install in [action for _, action in screen.buttons], untouched)
                    if untouched:
                        screen.cancel_install()
                        screen.task.result(timeout=5)
                        job.abort.assert_called_once_with()


class KeyboardTests(unittest.TestCase):
    def test_every_password_character_can_be_typed(self):
        printable = set(string.printable) - set("\t\n\r\x0b\x0c")
        controls = {"shift", "backspace", "space", "123", "#+=", "abc", "enter"}
        reachable = {key for layout in big.KEY_LAYOUTS.values() for row in layout for key in row if key not in controls}
        self.assertEqual(printable - reachable - {" "}, set())
        reachable = {key for layout in mici.KEY_LAYOUTS.values() for row in layout for key in row if len(key) == 1}
        self.assertEqual(printable - reachable, set())


class AssetTests(unittest.TestCase):
    def test_png_filters_decode_to_the_same_pixels(self):
        rows = [bytes((10 * row + column) % 256 for column in range(16)) for row in range(5)]

        def encode(row, previous, kind):
            out = bytearray([kind])
            for index, value in enumerate(row):
                left, up = row[index - 4] if index >= 4 else 0, previous[index]
                corner = previous[index - 4] if index >= 4 else 0
                paeth = min((left, up, corner), key=lambda item: abs(left + up - corner - item))
                out.append((value - (0, left, up, (left + up) // 2, paeth)[kind]) % 256)
            return bytes(out)

        def chunk(kind, body):
            return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

        data = b"".join(encode(row, rows[index - 1] if index else bytes(16), index) for index, row in enumerate(rows))
        png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 5, 8, 6, 0, 0, 0))
               + chunk(b"IDAT", zlib.compress(data)) + chunk(b"IEND", b""))
        width, height, pixels = art.decode_png(png)
        self.assertEqual((width, height), (4, 5))
        expected = b"".join(bytes((row[i + 2], row[i + 1], row[i], row[i + 3])) for row in rows for i in range(0, 16, 4))
        self.assertEqual(pixels, expected)

    def test_every_image_the_views_name_is_packed(self):
        names = {path.stem for path in (ROOT / "art").glob("*.png")}
        source = (ROOT / "recovery/big.py").read_text() + (ROOT / "recovery/mici.py").read_text()
        for color in ("violet", "cyan"):
            for size in ("256x216", "254x102", "516x100"):
                self.assertIn(f"umbra-{color}-{size}", names)
        for name in ("keyboard", "key_backspace", "big_shift_fill", "big_arrow"):
            self.assertIn(name, names)
            self.assertIn(name.removesuffix("_disabled"), source)
        with tempfile.TemporaryDirectory() as work:
            art.pack(ROOT / "art", Path(work))
            for name in names:
                width, height, pixels = art.load(Path(work, f"{name}.gci"))
                self.assertEqual(len(pixels), width * height * 4)

    def test_touchscreen_is_found_by_name_then_by_multitouch(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)

            def device(name, label, capabilities):
                path = root / name / "device/capabilities"
                path.mkdir(parents=True)
                (path.parent / "name").write_text(label + "\n")
                (path / "abs").write_text(capabilities + "\n")

            self.assertIsNone(find_touchscreen(root))
            device("event0", "gpio-keys", "0")
            device("event1", "other panel", "260800000000003")
            self.assertEqual(find_touchscreen(root), "event1")
            device("event2", "fts_ts", "260800000000003")
            self.assertEqual(find_touchscreen(root), "event2")


if __name__ == "__main__":
    unittest.main()
