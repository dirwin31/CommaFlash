"""Read-only comma four probe. The launcher supplies the pinned certificate and file hashes on stdin."""

import hashlib
import json
import os
import ssl
import subprocess
import sys
import urllib.request
from pathlib import Path


def require(condition, reason):
    if not condition:
        sys.exit(reason)


def delivery(base, pem, pins):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=pem)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))
    for name, expected in pins.items():
        url = base + "/" + name
        with opener.open(url, timeout=20) as response:
            data = response.read(16 * 1024 * 1024)
            require(response.url == url and hashlib.sha256(data).hexdigest() == expected, "Unexpected " + name)
        if name.endswith("/release.json"):
            yield json.loads(data)


def check(base, pem, pins):
    require(Path("/sys/firmware/devicetree/base/model").read_bytes().rstrip(b"\0\n") == b"comma mici", "Expected comma four")
    require(Path("/VERSION").read_text().strip() == "20.8.3", "Expected AGNOS 20.8.3")
    require(Path("/data/params/d/IsOffroad").read_bytes().strip() == b"1", "Device must be offroad")
    subprocess.run(["systemctl", "is-active", "--quiet", "comma.service"], check=True)
    units = subprocess.check_output(["systemctl", "list-jobs", "--no-legend"], text=True)
    require("comma.service" not in units, "Pending comma service transition")
    units = subprocess.check_output(["systemctl", "list-units", "--no-legend", "--no-pager",
                                     "ground-control-installer.service"], text=True)
    require(not units.strip(), "Installer already running or failed")
    require(Path("/cache").is_mount() and Path("/data").is_mount(), "Missing cache or userdata mount")
    for path in ("/data/.ground-control", "/cache/ground-control/pending"):
        require(not os.path.lexists(path), "Existing Ground Control state, inspect before proceeding: " + path)
    connections = subprocess.check_output(["nmcli", "-t", "-f", "TYPE,DEVICE", "connection", "show", "--active"], text=True)
    require("802-11-wireless:wlan0" in connections.splitlines(), "Connect wlan0 to Wi-Fi")
    stats = os.statvfs("/data")
    require(os.statvfs("/cache").f_bavail * os.statvfs("/cache").f_frsize >= 6 * 1024**2, "Low cache space")
    for release in delivery(base, pem, pins):
        images = release["images"]["main"].values()
        pack = release["checkout"]
        needed = sum(i["raw_size"] for i in images) + max(i["size"] for i in images)
        needed += 2 * pack["size"] + pack["expanded_size"] + pack["entries"] * 4096 + 128 * 1024**2
        require(stats.f_bavail * stats.f_frsize >= needed and stats.f_favail >= pack["entries"] + 128, "Low userdata space")
        print(release["channel"], release["revision"], "delivery verified, required staging bytes", needed)
