"""The touchscreen flow for Wi-Fi, release selection and installation.

The layouts live in big.py (comma 3 and 3X) and mici.py (comma four), which follow openpilot's two UIs.
"""

import math
import signal
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from ground_control.recovery.big import BigView
from ground_control.recovery.cancel import Cancellation, InstallCancelled
from ground_control.recovery.mici import MiciView

BIG_WIDTH = 1000
MAX_PASSWORD = 64
HOLD_DELAY, HOLD_REPEAT = 0.5, 0.06
FRICTION = 0.3  # seconds for scroll momentum to fall by e


def clamp(value, low, high):
    return max(low, min(value, high))


class Slide:
    """Consent by dragging a knob the length of its track, left to right or right to left."""

    def __init__(self, direction=1):
        self.direction = direction
        self.start = None
        self.offset = 0

    def cancel(self):
        self.start = None
        self.offset = 0

    def update(self, event, x, y, track, handle=None):
        left, top, right, bottom = track
        handle = bottom - top if handle is None else handle
        travel = right - left - handle
        if event == 1:
            knob = left if self.direction > 0 else right - handle
            self.start = x if knob <= x < knob + handle and top <= y < bottom else None
            self.offset = 0
        elif event in (2, 3) and self.start is not None:
            margin = (bottom - top) // 2
            if not top - margin <= y < bottom + margin:
                self.cancel()
                return False
            offset = clamp((x - self.start) * self.direction, 0, travel)
            if event == 2:
                self.offset = offset
                return False
            # A release far from the last move is a touch glitch, not a slide.
            confirmed = travel > 0 and offset >= travel * 0.85 and self.offset >= travel * 0.7
            self.cancel()
            return confirmed
        return False


class Screen:
    def __init__(self, display, recovery, reason, clock=time.monotonic):
        self.display = display
        self.recovery = recovery
        self.reason = reason
        self.clock = clock
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.running = True
        self.networks = []
        self.network = None
        self.offline = False
        self.password = ""
        self.keys = "lower"
        self.caps_lock = False
        self.reveal = False
        self.candidate = None
        self.choice = "stable"
        self.task = None
        self.result = None
        self.retry = None
        self.error = ""
        self.detail = ""
        self.message = ""
        self.cancellation = None
        self.transfer = ("", 0, 0)
        self.installing = False
        self.drawn = 0.0
        self.view = (BigView if display.width >= BIG_WIDTH else MiciView)(self)
        self.slider = Slide(self.view.slide_direction)
        self.buttons, self.repeats, self.items = [], [], []
        self.track, self.handle = None, 0
        self.scroll_axis, self.scroll_max = "x", 0
        self.stage = None
        self.show("startup")

    # Flow

    def show(self, stage):
        """Change pages. A touch in progress never carries over to the new one."""
        if stage != self.stage:
            self.scroll = 0
        self.stage = stage
        self.press = self.point = self.gesture = self.candidate = None
        self.velocity = 0.0
        self.snap_target = None
        self.slider.cancel()
        self.buttons, self.repeats = [], []
        self.track = None
        self.dirty = True

    @property
    def can_exit(self):
        """Opened from a running AGNOS, where leaving returns to whatever started Ground Control."""
        return self.reason in ("agnos", "preview")

    @property
    def abort(self):
        """Give up on a resumed install, while that is still possible."""
        if self.reason == "resume" and self.recovery.can_abort():
            return self.recovery.abort
        return None

    def cancel_install(self):
        self.submit("Cancelling", self.abort, self.ready_to_reboot, "Could not cancel the installation.",
                    retry=self.begin)

    def submit(self, message, job, result, after_error, *, retry=None):
        self.transfer = ("", 0, 0)
        self.installing = False
        self.message = message
        self.result = result
        self.after_error = after_error
        self.retry = retry
        self.task = self.executor.submit(job)
        self.show("wait")

    def poll_job(self):
        if self.task is None or not self.task.done():
            return
        task, self.task = self.task, None
        self.cancellation = None
        self.error = self.detail = ""
        try:
            result = task.result()
        except InstallCancelled:
            self.show("review")
        except Exception as error:
            traceback.print_exc()
            self.error = self.after_error
            self.detail = " ".join(str(error).split())[:160]
            self.show("error")
        else:
            self.result(result)
        self.dirty = True

    def begin(self):
        self.offline = False
        if self.reason == "resume":
            self.offline, self.plan = True, None
            self.install()
        elif self.can_exit:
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

        if self.can_exit:
            self.submit("Checking Wi-Fi", start, self.show_networks,
                        "Connect to Wi-Fi first, then open Ground Control again.", retry=self.start_wifi)
        else:
            self.submit("Starting Wi-Fi", start, self.show_networks, "Wi-Fi could not start. Use USB recovery.")

    def scan(self):
        self.submit("Scanning for Wi-Fi", self.recovery.wifi.scan, self.show_networks,
                    "Wi-Fi scan failed. Try again.")

    def show_networks(self, networks):
        self.networks = networks
        self.show("networks")

    def choose(self, network):
        self.network = network
        self.password = ""
        self.keys, self.caps_lock, self.reveal = "lower", False, False
        if network.security in ("Open", "Saved"):
            self.connect()
        else:
            self.show("password")

    @property
    def password_ready(self):
        return len(self.password) >= 8

    def connect(self):
        network, password = self.network, self.password
        self.password = ""
        self.submit("Joining Wi-Fi", lambda: self.recovery.connect(network, password),
                    self.joined, "Could not join Wi-Fi. Check the password and try again.")

    def joined(self, _):
        self.show("channel")

    def channel(self, name):
        self.choice = name
        self.submit(f"Checking {name.title()}", lambda: self.recovery.select(name), self.review,
                    "Could not verify the release. Check Wi-Fi and try again.")

    def review(self, result):
        self.selected, self.plan, self.unavailable = result
        self.show("review")

    def report(self, message, done=0, total=0):
        self.transfer = (message, done, total)
        self.dirty = True

    def install(self):
        plan = self.plan
        cancellation = self.cancellation = Cancellation()
        if self.reason == "resume":
            cancellation.commit()  # It already started. The error page offers giving up instead.
        self.submit("Preparing installation", lambda: self.recovery.install(plan, self.report, cancellation),
                    self.ready_to_reboot, "Installation paused. Try again or use USB recovery.",
                    retry=self.begin if self.offline else None)
        self.installing = True

    def ready_to_reboot(self, _):
        self.show("reboot")

    def stop(self):
        self.running = False

    # Keyboard

    def type_key(self, value):
        if len(self.password) < MAX_PASSWORD:
            self.password += value
        if self.keys == "upper" and not self.caps_lock:
            self.keys = "lower"
        self.dirty = True

    def backspace(self):
        self.password = self.password[:-1]
        self.dirty = True

    def set_keys(self, layout):
        self.keys, self.caps_lock = layout, False
        self.dirty = True

    def shift(self):
        """Capitals for one letter, then caps lock, then lowercase again."""
        if self.keys == "lower":
            self.keys, self.caps_lock = "upper", False
        elif not self.caps_lock:
            self.caps_lock = True
        else:
            self.keys, self.caps_lock = "lower", False
        self.dirty = True

    def toggle_reveal(self):
        self.reveal = not self.reveal
        self.dirty = True

    # Touch

    def pressed(self, box):
        if self.press is None or self.gesture not in (None, "held"):
            return False
        left, top, right, bottom = box
        x, y = self.press
        return left <= x < right and top <= y < bottom

    def button_at(self, x, y):
        return next(((box, action) for box, action in self.buttons
                     if box[0] <= x < box[2] and box[1] <= y < box[3]), None)

    def touch(self, event, x, y):
        self.dirty = True
        if event == 1:
            self.press = self.point = (x, y)
            self.gesture, self.velocity = None, 0.0
            self.pressed_at = self.repeated_at = self.clock()
            self.snap_target = None
            self.scrolled_from = self.scroll
            self.samples = [(self.pressed_at, x, y)]
            if self.track:
                self.slider.update(1, x, y, self.track, self.handle)
                if self.slider.start is not None:
                    self.gesture = "slide"
            if self.gesture is None and self.view.key_event(1, x, y):
                self.gesture = "keys"
            return
        if self.press is None:
            return
        self.point = (x, y)
        if self.gesture == "slide":
            if self.track and self.slider.update(event, x, y, self.track, self.handle):
                self.install()
                return
        elif self.gesture == "keys":
            self.view.key_event(event, x, y)
        else:
            self.drag(event, x, y)
        if event == 3:
            self.press = self.point = self.gesture = None

    def drag(self, event, x, y):
        dx, dy = x - self.press[0], y - self.press[1]
        if self.gesture is None and max(abs(dx), abs(dy)) > self.view.slop:
            horizontal = abs(dx) >= abs(dy)
            if self.scroll_max > 0 and self.scroll_axis == ("x" if horizontal else "y"):
                self.gesture = "scroll"
            elif not horizontal and dy > 0 and self.view.back_action() is not None and self.view.can_swipe_back(self.press):
                self.gesture = "back"
            else:
                self.gesture = "drag"
        if self.gesture == "scroll":
            moved = dx if self.scroll_axis == "x" else dy
            if isinstance(self.view, MiciView):
                # Touch events can arrive in one poll. Their processing times
                # cannot tell us how fast the finger actually moved.
                stops = self.view.card_stops()
                current = min(range(len(stops)), key=lambda i: abs(stops[i] - self.scrolled_from))
                previous = stops[max(0, current - 1)]
                following = stops[min(len(stops) - 1, current + 1)]
                self.scroll = clamp(self.scrolled_from - dx, previous, following)
                if event == 3:
                    self.snap_target = following if dx <= -60 else previous if dx >= 60 else stops[current]
                return
            self.scroll = clamp(self.scrolled_from - moved, 0, self.scroll_max)
            self.samples = self.samples[-3:] + [(self.clock(), x, y)]
        if event != 3:
            return
        if self.gesture == "scroll":
            (start, from_x, from_y), (end, to_x, to_y) = self.samples[0], self.samples[-1]
            if end > start and self.clock() - end < 0.1:
                moved = to_x - from_x if self.scroll_axis == "x" else to_y - from_y
                self.velocity = -moved / (end - start)
        elif self.gesture == "back":
            action = self.view.back_action()
            if dy > self.view.back_distance and action:
                action()
        elif self.gesture == "drag" and self.stage == "password" and isinstance(self.view, MiciView):
            if self.view.password_swipe(x, y):
                self.connect()
        elif self.gesture is None:
            hit = self.button_at(*self.press)
            if hit and hit == self.button_at(x, y):
                hit[1]()

    def tick(self, elapsed):
        now = self.clock()
        if self.snap_target is not None:
            distance = self.snap_target - self.scroll
            if abs(distance) <= 1:
                self.scroll, self.snap_target = self.snap_target, None
            else:
                self.scroll += distance * (1 - math.exp(-elapsed / 0.055))
            self.dirty = True
        if self.velocity:
            self.scroll = clamp(self.scroll + self.velocity * elapsed, 0, self.scroll_max)
            self.velocity *= math.exp(-elapsed / FRICTION)
            if abs(self.velocity) < 20 or self.scroll in (0, self.scroll_max):
                self.velocity = 0.0
            self.dirty = True
        if self.press is not None and self.gesture in (None, "held") and now - self.pressed_at > HOLD_DELAY:
            hit = self.button_at(*self.press)
            if hit and hit[0] in self.repeats and now - self.repeated_at > HOLD_REPEAT:
                self.repeated_at, self.gesture = now, "held"
                hit[1]()

    # Drawing

    def draw(self):
        self.dirty = False
        self.drawn = self.clock()
        self.buttons, self.repeats, self.items = [], [], []
        self.track = None
        self.scroll_max = 0
        self.display.clip()
        self.display.rect(0, 0, self.display.width, self.display.height, 0x000000)
        self.view.draw()
        self.display.present()

    def run(self):
        self.begin()
        last = self.clock()
        try:
            while self.running:
                self.poll_job()
                while self.running:
                    event, x, y = self.display.poll()
                    if not event:
                        break
                    self.touch(event, x, y)
                    if self.dirty and event != 2:
                        self.draw()  # Later events must hit what is on screen now.
                now = self.clock()
                self.tick(now - last)
                last = now
                if self.running and (self.dirty or now - self.drawn > self.view.refresh):
                    self.draw()
                time.sleep(0.01)
        finally:
            self.executor.shutdown(wait=True)
            self.recovery.wifi.stop()
            self.display.close()


def hold():
    while True:
        signal.pause()
