"""Web flasher selections shared by both touchscreen layouts and the installer."""

import hashlib
import re
from dataclasses import dataclass, field


def account(value):
    return len(value) <= 39 and bool(re.fullmatch(r"[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*", value))


def valid_branch(value):
    return (len(value) <= 160 and bool(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./-]*", value))
            and ".." not in value and value != "HEAD"
            and all(p and not p.startswith(".") and not p.endswith((".", ".lock")) for p in value.split("/")))


def valid_field(name, value):
    if name in ("owner", "ssh"):
        return account(value)
    if name == "branch":
        return valid_branch(value)
    if name == "ssid":
        return 1 <= len(value.encode()) <= 32 and value.isprintable()
    return name == "key" and bool(re.fullmatch(r"[ -~]{8,63}|[0-9A-Fa-f]{64}", value))


def derive_key(ssid, password):
    if not valid_field("ssid", ssid) or not valid_field("key", password):
        raise ValueError("Invalid network settings")
    if len(password) == 64:
        return password.lower()
    return hashlib.pbkdf2_hmac("sha1", password.encode(), ssid.encode(), 4096, 32).hex()


@dataclass(frozen=True)
class Options:
    flash: bool = True
    erase: bool = False
    install: bool = False
    owner: str = ""
    branch: str = "stable"
    ssh: str = ""
    ssid: str = ""
    psk: str = field(default="", repr=False)
    factory_reset: bool = False

    @property
    def repo(self):
        return self.owner + "/openpilot" if self.owner else "StarPilotHQ/StarPilot"

    def validate(self):
        if self.factory_reset and self != Options(flash=False, erase=True, factory_reset=True):
            raise ValueError("Factory reset can only clear userdata")
        if not self.flash and not self.erase:
            raise ValueError("Select Flash AGNOS or Delete old data")
        if not self.erase and (self.install or self.ssh or self.ssid or self.psk):
            raise ValueError("Delete old data is required to install or save settings")
        if not (account(self.owner) and valid_branch(self.branch) if self.owner else self.branch in ("stable", "testing")):
            raise ValueError("Invalid GitHub source")
        if self.ssh and not account(self.ssh):
            raise ValueError("Invalid GitHub account")
        if (self.ssid or self.psk) and not (valid_field("ssid", self.ssid) and re.fullmatch("[0-9a-f]{64}", self.psk)):
            raise ValueError("Invalid saved Wi-Fi network")
