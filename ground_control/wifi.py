"""Export one active NetworkManager profile for a clean install."""

import configparser
import io
import os
import stat
import subprocess
from pathlib import Path
from uuid import UUID

from .release import atomic_file, require

PROFILE_DIR = Path("/data/etc/NetworkManager/system-connections")
MAX_KEYFILE = 65536


def nmcli(*args):
    return subprocess.check_output(
        ["/usr/bin/nmcli", *args], text=True, timeout=10, stderr=subprocess.DEVNULL,
    ).splitlines()


def active_profile():
    connections = nmcli("-t", "-e", "no", "-f", "UUID,TYPE,DEVICE", "connection", "show", "--active")
    candidates = [line.split(":")[0] for line in connections if line.endswith(":802-11-wireless:wlan0")]
    require(len(candidates) == 1, "Connect wlan0 to one Wi-Fi network")
    identity = str(UUID(candidates[0]))
    directory = PROFILE_DIR.resolve(strict=True)
    require(directory == PROFILE_DIR, "Unexpected NetworkManager profile directory")
    rows = nmcli("-t", "-e", "no", "-f", "UUID,FILENAME", "connection", "show")
    filenames = [Path(line.partition(":")[2]) for line in rows if line.startswith(identity + ":")]
    require(len(filenames) == 1 and filenames[0].parent in (directory, Path("/etc/NetworkManager/system-connections")),
            "The active Wi-Fi profile is not stored in userdata")
    filename = directory / filenames[0].name
    with os.fdopen(os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        status = os.fstat(source.fileno())
        require(stat.S_ISREG(status.st_mode) and status.st_uid == 0 and status.st_mode & 0o077 == 0,
                "Wi-Fi profile permissions are unsafe")
        keyfile = source.read(MAX_KEYFILE + 1)
    return sanitize(keyfile, identity)


def sanitize(keyfile, identity):
    """Keep an infrastructure Wi-Fi profile with DHCP and built-in credentials."""
    require(0 < len(keyfile) <= MAX_KEYFILE, "Active Wi-Fi profile is invalid")
    source = configparser.ConfigParser(interpolation=None)
    try:
        source.read_string(keyfile.decode("utf-8"))
    except (ValueError, configparser.Error):
        raise ValueError("Active Wi-Fi profile is invalid") from None
    require(not source.defaults() and set(source) <= {
        "DEFAULT", "connection", "wifi", "wifi-security", "ipv4", "ipv6", "proxy",
    } and source.has_section("connection") and source.has_section("wifi"), "Unsupported Wi-Fi profile")
    require(source["connection"].get("uuid") == identity
            and source["connection"].get("type") in ("wifi", "802-11-wireless"), "Active profile changed")
    wifi = source["wifi"]
    require(wifi.get("mode", "infrastructure") == "infrastructure" and bool(wifi.get("ssid")),
            "Unsupported Wi-Fi network mode")
    for family in ("ipv4", "ipv6"):
        method = source.get(family, "method", fallback="auto")
        require(method == "auto", "Wi-Fi retention requires automatic IP configuration")
    require(source.get("proxy", "method", fallback="none") == "none"
            and not source.get("proxy", "pac-url", fallback=""), "Wi-Fi retention requires a direct connection")

    result = configparser.ConfigParser(interpolation=None)
    result["connection"] = {
        "id": source["connection"].get("id", "Ground Control Wi-Fi"), "uuid": identity,
        "type": "wifi", "autoconnect": "true",
    }
    result["wifi"] = {name: wifi[name] for name in ("ssid", "hidden", "bssid") if name in wifi}
    result["wifi"]["mode"] = "infrastructure"

    if source.has_section("wifi-security"):
        security = source["wifi-security"]
        require(security.get("key-mgmt") == "wpa-psk" and security.get("psk-flags", "0") == "0"
                and bool(security.get("psk")), "Wi-Fi retention requires a saved WPA2 Personal key")
        result["wifi-security"] = {name: security[name] for name in ("key-mgmt", "psk", "pmf", "proto", "pairwise", "group")
                                   if name in security}
    result["ipv4"] = {"method": "auto"}
    result["ipv6"] = {"method": "auto"}

    with io.StringIO() as output:
        result.write(output, space_around_delimiters=False)
        return output.getvalue().encode("utf-8")


def restore(destination, keyfile):
    require(destination.parent.resolve(strict=True) == PROFILE_DIR, "Unexpected Wi-Fi restore directory")
    atomic_file(destination, lambda target: target.write(keyfile))
