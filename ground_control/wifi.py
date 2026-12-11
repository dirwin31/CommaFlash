"""Export one active NetworkManager profile for a clean install."""

import configparser
import io
import os
import stat
import subprocess
from pathlib import Path
from uuid import UUID

from .release import require

PROFILE_SUBDIR = Path("etc/NetworkManager/system-connections")
PROFILE_DIR = Path("/data") / PROFILE_SUBDIR
SYSTEM_PROFILE_DIR = Path("/") / PROFILE_SUBDIR
RUNTIME_PROFILE_DIR = Path("/run/NetworkManager/system-connections")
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
    rows = nmcli("-t", "-e", "no", "-f", "UUID,FILENAME", "connection", "show")
    filenames = [Path(line.partition(":")[2]) for line in rows if line.startswith(identity + ":")]
    require(len(filenames) == 1, "The active Wi-Fi profile has no unique keyfile")
    filename = filenames[0]
    if filename.parent == SYSTEM_PROFILE_DIR:
        filename = PROFILE_DIR / filename.name
    require(filename.parent in (PROFILE_DIR, RUNTIME_PROFILE_DIR), "Unsupported NetworkManager profile directory")
    return sanitize(read_keyfile(filename), identity)


def read_keyfile(filename):
    """Read only a bounded, root-owned keyfile from a canonical directory."""
    try:
        require(filename.parent.resolve(strict=True) == filename.parent, "Unexpected NetworkManager profile directory")
        with os.fdopen(os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
            status = os.fstat(source.fileno())
            require(stat.S_ISREG(status.st_mode) and status.st_uid == 0 and status.st_mode & 0o077 == 0,
                    "Wi-Fi profile permissions are unsafe")
            keyfile = source.read(MAX_KEYFILE + 1)
    except OSError:
        raise ValueError("Could not read the Wi-Fi profile") from None
    require(0 < len(keyfile) <= MAX_KEYFILE, "Wi-Fi profile has an invalid size")
    return keyfile


def credentials(keyfile):
    """What identifies a saved network and lets the device join it."""
    config = configparser.ConfigParser(interpolation=None)
    try:
        config.read_string(keyfile.decode("utf-8"))
        return (config["connection"]["uuid"], config["wifi"]["ssid"],
                config.get("wifi-security", "key-mgmt", fallback=""), config.get("wifi-security", "psk", fallback=""))
    except (ValueError, KeyError, configparser.Error):
        return None


def verify_retained(installed, expected, directories):
    """Require NetworkManager to still have the staged network. AGNOS may have moved the keyfile into netplan."""
    wanted = credentials(expected)
    if os.path.lexists(installed):
        found = read_keyfile(installed)
        require(found == expected or wanted is not None and credentials(found) == wanted,
                "Retained Wi-Fi profile changed before trial confirmation")
        return
    for directory in directories:
        for filename in sorted(directory.glob("*.nmconnection")):
            try:
                found = credentials(read_keyfile(filename))
            except ValueError:
                continue
            if wanted is not None and found == wanted:
                return
    raise ValueError("Could not read the Wi-Fi profile")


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
    ipv4_method = source.get("ipv4", "method", fallback="auto")
    ipv6_method = source.get("ipv6", "method", fallback="auto")
    require(ipv4_method == "auto" and ipv6_method in ("auto", "ignore", "disabled"),
            "Wi-Fi retention requires automatic IPv4 and no manual IPv6 configuration")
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
    result["ipv6"] = {"method": ipv6_method}

    with io.StringIO() as output:
        result.write(output, space_around_delimiters=False)
        return output.getvalue().encode("utf-8")
