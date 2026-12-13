"""Walk the real screens on a device with made-up data. Nothing here can change the device.

The preview is built without the modules that download, write partitions or touch userdata.
"""

import argparse
import importlib.resources
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from ground_control.recovery.assets import extract
from ground_control.recovery.display import Display, leave_background_group
from ground_control.recovery.network import Network
from ground_control.recovery.ui import Screen

MODEL_FILE = Path("/sys/firmware/devicetree/base/model")
NETWORKS = (
    (b"Preview Home", "WPA2 Personal", -42), (b"Preview Phone Hotspot", "WPA2 Personal", -58),
    (b"Preview Cafe", "Open", -66), (b"Preview network with a rather long name", "WPA2 Personal", -71),
    (b"Preview Garage", "WPA2 Personal", -82),
)
BLOCKED = "Stop what is still writing userdata: updated (2301)"


def device_model(path=MODEL_FILE):
    try:
        return path.read_text().rstrip("\0\n")
    except OSError:
        return "comma mici"


class PreviewBackend:
    def __init__(self, blocked=False, pace=1.0):
        self.blocked = blocked
        self.pace = pace
        self.done = lambda: None
        self.wifi = SimpleNamespace(scan=self.scan, stop=lambda: None)

    def start(self):
        pass

    def scan(self):
        time.sleep(self.pace)
        return [Network(*entry) for entry in NETWORKS]

    def connect(self, network, password):
        time.sleep(self.pace)

    def review_options(self, options):
        options.validate()
        if self.blocked:
            raise ValueError(BLOCKED)
        source = SimpleNamespace(repo=options.repo, revision="0123456789abcdef" if options.flash or options.install else "",
                                 version="20.8.3 (preview)", keys=("demo",) if options.ssh else ())
        return SimpleNamespace(options=options, source=source, model=device_model(), target="b", media=False)

    def install_options(self, plan, progress, cancellation):
        for item in (["software"] if plan.options.install else []) + (["AGNOS"] if plan.options.flash else []):
            cancellation.check()
            progress("Preview download " + item)
            time.sleep(self.pace)
        cancellation.commit()
        progress("Preview " + ("erase" if plan.options.erase else "flash"))
        time.sleep(self.pace)
        return "reboot"

    def select(self, channel):
        time.sleep(self.pace)
        release = SimpleNamespace(channel=channel, model=device_model(), agnos_version="20.8.3 (preview)",
                                  revision="0123456789abcdef0123456789abcdef01234567")
        if self.blocked:
            return release, None, BLOCKED
        return release, SimpleNamespace(original="a", target="b", reformat=False, media=False), ""

    def install(self, plan, progress, cancellation):
        for name in ("checkout", "system"):
            for step in range(21):
                cancellation.check()
                progress(f"Downloading {name}", step, 20)
                time.sleep(self.pace * 0.12)
        cancellation.commit()
        for step in range(21):
            progress("Writing system", step, 20)
            time.sleep(self.pace * 0.08)
        return "reboot"

    def reboot(self):
        self.done()  # The preview only ever returns to StarPilot.


class PreviewScreen(Screen):
    """Leave on its own if nobody touches it, so StarPilot comes back."""

    def __init__(self, display, backend, idle, clock=time.monotonic):
        super().__init__(display, backend, "preview", clock)
        self.idle, self.touched = idle, clock()
        backend.done = self.stop

    def touch(self, event, x, y):
        self.touched = self.clock()
        super().touch(event, x, y)

    def tick(self, elapsed):
        super().tick(elapsed)
        if self.task is None and self.clock() - self.touched > self.idle:
            self.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blocked", action="store_true", help="show the page for a device that cannot install yet")
    parser.add_argument("--idle", type=int, default=300, help="seconds without a touch before leaving")
    arguments = parser.parse_args()
    leave_background_group()
    with tempfile.TemporaryDirectory(prefix="ground-control-preview-") as directory:
        assets = Path(directory)
        extract(importlib.resources.files("ground_control") / "assets", assets)
        display = Display(assets, use_agnos_display=True)
        print(f"Ground Control preview on {device_model()}, {display.width}x{display.height}", flush=True)
        PreviewScreen(display, PreviewBackend(arguments.blocked), arguments.idle).run()


if __name__ == "__main__":
    main()
