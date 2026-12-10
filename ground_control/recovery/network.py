"""Connect to Wi-Fi from the recovery ramdisk."""

import hashlib
import ipaddress
import os
import re
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from ground_control.release import atomic_file, require

INTERFACE = "wlan0"
RUNTIME = Path("/run/ground-control")
CONTROL = RUNTIME / "wpa"
WPA_SUPPLICANT = Path("/usr/sbin/wpa_supplicant")
BUSYBOX = Path("/bin/busybox")
DHCP_SCRIPT = Path("/recovery/dhcp")
DNS = Path("/etc/resolv.conf")


@dataclass(frozen=True)
class Network:
    ssid: bytes
    security: str
    signal: int

    @property
    def name(self):
        return "".join(char if char.isprintable() else "\ufffd" for char in self.ssid.decode("utf-8", "replace"))


def unescape_ssid(value):
    escapes = {ord("n"): b"\n", ord("r"): b"\r", ord("t"): b"\t", ord("e"): b"\x1b",
               ord('"'): b'"', ord("\\"): b"\\"}

    def decode(match):
        value = match[1]
        return bytes.fromhex(value[1:].decode("ascii")) if value.startswith(b"x") else escapes[value[0]]

    return re.sub(rb'\\(x[0-9a-fA-F]{2}|[nrte"\\])', decode, value)


def parse_scan(data):
    networks = {}
    for line in data.split(b"\n")[1:]:
        fields = line.split(b"\t", 4)
        if len(fields) != 5 or not fields[2].lstrip(b"-").isdigit():
            continue
        ssid = unescape_ssid(fields[4])
        if not 1 <= len(ssid) <= 32:
            continue
        flags = fields[3]
        if b"[ESS]" not in flags or b"[P2P]" in flags:
            continue
        if b"WPA2-PSK" in flags or b"RSN-PSK" in flags:
            security = "WPA2 Personal"
        elif any(unsupported in flags for unsupported in (b"WPA", b"RSN", b"SAE", b"OWE", b"WEP")):
            continue
        else:
            security = "Open"
        network = Network(ssid, security, int(fields[2]))
        key = (ssid, security)
        if key not in networks or networks[key].signal < network.signal:
            networks[key] = network
    return sorted(networks.values(), key=lambda entry: (-entry.signal, entry.ssid, entry.security))


def psk_for(ssid, passphrase):
    require(1 <= len(ssid) <= 32, "Invalid network name")
    require(passphrase.isascii() and passphrase.isprintable(), "Enter an ASCII WPA2 password")
    if re.fullmatch(r"[0-9a-fA-F]{64}", passphrase):
        return passphrase.lower()
    require(8 <= len(passphrase) <= 63, "WPA2 passwords must be 8 to 63 characters")
    return hashlib.pbkdf2_hmac("sha1", passphrase.encode("ascii"), ssid, 4096, 32).hex()


class WiFi:
    def __init__(self):
        self.process = None
        self.dhcp = None

    def start(self):
        RUNTIME.mkdir(mode=0o700, exist_ok=True)
        CONTROL.mkdir(mode=0o700, exist_ok=True)
        self.process = subprocess.Popen(
            [WPA_SUPPLICANT, "-i", INTERFACE, "-D", "nl80211", "-C", CONTROL],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        expires = time.monotonic() + 15
        while time.monotonic() < expires:
            if self.process.poll() is not None:
                break
            if (CONTROL / INTERFACE).exists() and self.command("PING") == b"PONG":
                return
            time.sleep(0.1)
        self.stop()
        raise ValueError("Wi-Fi interface unavailable in recovery")

    @staticmethod
    def terminate(process):
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def stop(self):
        self.terminate(self.dhcp)
        self.terminate(self.process)
        self.dhcp = self.process = None

    def command(self, *args):
        with tempfile.TemporaryDirectory(prefix="wpa-client-", dir=RUNTIME) as directory:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
                channel.settimeout(3)
                channel.bind(str(Path(directory, "sock")))
                channel.connect(str(CONTROL / INTERFACE))
                channel.send(" ".join(args).encode("ascii"))
                data, _, flags, _ = channel.recvmsg(65536)
        require(not flags & socket.MSG_TRUNC, "Wi-Fi reply exceeded its size limit")
        return data.rstrip(b"\n")

    def scan(self):
        # Attach before requesting a scan so a fast reply cannot race the subscription.
        with tempfile.TemporaryDirectory(prefix="wpa-scan-", dir=RUNTIME) as directory:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as events:
                events.bind(str(Path(directory, "sock")))
                events.connect(str(CONTROL / INTERFACE))
                events.settimeout(3)
                events.send(b"ATTACH")
                require(events.recv(1024).strip() == b"OK", "Could not read Wi-Fi scan events")
                require(self.command("SCAN") in (b"OK", b"FAIL-BUSY"), "Could not start Wi-Fi scan")
                deadline = time.monotonic() + 15
                while deadline > time.monotonic():
                    events.settimeout(deadline - time.monotonic())
                    event = events.recv(4096)
                    if b"CTRL-EVENT-SCAN-RESULTS" in event:
                        return parse_scan(self.command("SCAN_RESULTS"))
                    require(b"CTRL-EVENT-SCAN-FAILED" not in event, "Wi-Fi scan failed")
        raise ValueError("Wi-Fi scan timed out")

    def connect(self, network, passphrase=""):
        require(network.security in ("Open", "WPA2 Personal") and 1 <= len(network.ssid) <= 32,
                "Wi-Fi network type is unavailable in recovery")
        secret = psk_for(network.ssid, passphrase) if network.security == "WPA2 Personal" else None
        self.terminate(self.dhcp)
        self.dhcp = None
        DNS.unlink(missing_ok=True)
        require(self.command("REMOVE_NETWORK", "all") == b"OK", "Could not clear Wi-Fi selection")
        identity = self.command("ADD_NETWORK")
        require(identity.isdigit(), "Could not create Wi-Fi profile")
        target = identity.decode("ascii")
        try:
            settings = {"ssid": network.ssid.hex(), "scan_ssid": "1", "key_mgmt": "WPA-PSK" if secret else "NONE"}
            if secret:
                settings.update(psk=secret, proto="RSN")
            for key, value in settings.items():
                require(self.command("SET_NETWORK", target, key, value) == b"OK", "Wi-Fi profile was rejected")
            require(self.command("SELECT_NETWORK", target) == b"OK", "Could not select Wi-Fi profile")

            expires = time.monotonic() + 30
            while time.monotonic() < expires:
                states = dict(line.split(b"=", 1) for line in self.command("STATUS").splitlines() if b"=" in line)
                if states.get(b"wpa_state") == b"COMPLETED" and states.get(b"id") == identity:
                    break
                time.sleep(0.5)
            else:
                raise ValueError("Could not join the Wi-Fi network")
            self.dhcp = subprocess.Popen(
                [BUSYBOX, "udhcpc", "-i", INTERFACE, "-s", DHCP_SCRIPT, "-n", "-f", "-t", "5"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline and self.dhcp.poll() is None:
                if DNS.is_file() and DNS.stat().st_size > 0:
                    return secret
                time.sleep(0.25)
            raise ValueError("Wi-Fi has no DHCP address")
        except (ValueError, OSError, subprocess.SubprocessError):
            self.terminate(self.dhcp)
            self.dhcp = None
            self.command("REMOVE_NETWORK", target)
            raise


def lease(event, environment):
    require(environment.get("interface") == INTERFACE, "Unexpected DHCP interface")
    def ip(*args):
        subprocess.run([BUSYBOX, "ip", *args], check=True, timeout=5)

    if event == "deconfig":
        DNS.unlink(missing_ok=True)
        ip("-4", "addr", "flush", "dev", INTERFACE)
        return
    require(event in ("bound", "renew"), "Unexpected DHCP event")
    address = ipaddress.IPv4Interface(environment["ip"] + "/" + environment["subnet"])
    routers = [str(ipaddress.IPv4Address(value)) for value in environment["router"].split()]
    resolvers = [str(ipaddress.IPv4Address(value)) for value in environment["dns"].split()[:3]]
    require(routers and resolvers, "DHCP did not provide routing and DNS")
    ip("-4", "addr", "replace", str(address), "dev", INTERFACE)
    ip("-4", "route", "replace", "default", "via", routers[0], "dev", INTERFACE)
    atomic_file(DNS, lambda target: target.write("".join(f"nameserver {value}\n" for value in resolvers).encode("ascii")))


if __name__ == "__main__":
    import sys
    lease(sys.argv[1], os.environ)
