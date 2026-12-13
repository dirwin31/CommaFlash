import tempfile
import unittest

from pathlib import Path
from unittest.mock import patch

from . import wifi
from .testing import file_owner
from .wifi import sanitize

UUID = "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"
PROFILE = f"""[connection]
id=Private Wi-Fi
uuid={UUID}
type=wifi
permissions=user:comma:;

[wifi]
ssid=Private Wi-Fi
hidden=true
mode=infrastructure
seen-bssids=11:22:33:44:55:66;

[wifi-security]
key-mgmt=wpa-psk
psk=private-secret

[ipv4]
method=auto
dns=192.0.2.1;
"""


class WiFiTests(unittest.TestCase):
    def test_export_retains_only_active_network_settings(self):
        result = sanitize(PROFILE.encode(), UUID).decode()
        self.assertIn("psk=private-secret", result)
        self.assertIn("hidden=true", result)
        self.assertNotIn("seen-bssids", result)
        self.assertNotIn("permissions", result)
        self.assertNotIn("dns=", result)

    def test_active_profile_accepts_runtime_and_persistent_keyfiles(self):
        result = sanitize(PROFILE.encode(), UUID)
        for directory, expected_directory in (
            (wifi.RUNTIME_PROFILE_DIR, wifi.RUNTIME_PROFILE_DIR),
            (wifi.PROFILE_DIR, wifi.PROFILE_DIR),
            (wifi.SYSTEM_PROFILE_DIR, wifi.PROFILE_DIR),
        ):
            with self.subTest(directory=directory):
                rows = [[f"{UUID}:802-11-wireless:wlan0"], [f"{UUID}:{directory}/profile.nmconnection"]]
                with patch.object(wifi, "nmcli", side_effect=rows), patch.object(
                    wifi, "read_keyfile", return_value=PROFILE.encode(),
                ) as read_keyfile:
                    self.assertEqual(wifi.active_profile(), result)
                read_keyfile.assert_called_once_with(expected_directory / "profile.nmconnection")

    def test_active_profile_rejects_keyfiles_outside_known_directories(self):
        filename = Path("/tmp/example/private-network.nmconnection")
        rows = [[f"{UUID}:802-11-wireless:wlan0"], [f"{UUID}:{filename}"]]
        with patch.object(wifi, "nmcli", side_effect=rows), patch.object(wifi, "read_keyfile") as read_keyfile:
            with self.assertRaisesRegex(ValueError, "^Unsupported NetworkManager profile directory$"):
                wifi.active_profile()
        read_keyfile.assert_not_called()

    def test_export_preserves_ipv6_modes_without_static_configuration(self):
        for method in ("auto", "ignore", "disabled"):
            with self.subTest(method=method):
                profile = PROFILE + f"\n[ipv6]\nmethod={method}\n"
                self.assertIn(f"[ipv6]\nmethod={method}\n", sanitize(profile.encode(), UUID).decode())
        for profile in (PROFILE.replace("method=auto", "method=manual"), PROFILE + "\n[ipv6]\nmethod=manual\n"):
            with self.assertRaisesRegex(ValueError, "automatic IPv4"):
                sanitize(profile.encode(), UUID)

    def test_missing_credentials_fail_before_erase(self):
        with self.assertRaisesRegex(ValueError, "saved WPA2"):
            sanitize(PROFILE.replace("psk=private-secret", "psk-flags=1").encode(), UUID)

    def test_keyfile_rejects_untrusted_owner_or_permissive_mode(self):
        with tempfile.TemporaryDirectory() as work:
            profile = Path(work).resolve() / "profile.nmconnection"
            profile.write_bytes(PROFILE.encode())
            for uid, mode in ((1001, 0o600), (0, 0o644)):
                with self.subTest(uid=uid, mode=mode), file_owner(wifi, uid):
                    profile.chmod(mode)
                    with self.assertRaisesRegex(ValueError, "permissions are unsafe"):
                        wifi.read_keyfile(profile)

    def test_retained_network_is_found_after_netplan_renames_its_keyfile(self):
        expected = sanitize(PROFILE.encode(), UUID)
        with tempfile.TemporaryDirectory() as work, file_owner(wifi):
            root = Path(work).resolve()
            saved, runtime = root / "saved", root / "run"
            saved.mkdir()
            runtime.mkdir()
            installed = saved / "ground-control.nmconnection"
            with self.assertRaisesRegex(ValueError, "Could not read"):
                wifi.verify_retained(installed, expected, (saved, runtime))
            renamed = runtime / "netplan-NM.nmconnection"
            renamed.write_bytes(expected.replace(b"\nid=Private Wi-Fi\n", b"\nid=netplan-NM\n"))
            renamed.chmod(0o600)
            unrelated = saved / "unsafe.nmconnection"
            unrelated.write_bytes(b"ignored")
            unrelated.chmod(0o644)
            wifi.verify_retained(installed, expected, (saved, runtime))
            renamed.write_bytes(expected.replace(b"private-secret", b"another-secret"))
            with self.assertRaisesRegex(ValueError, "Could not read"):
                wifi.verify_retained(installed, expected, (saved, runtime))

    def test_rewritten_network_name_preserves_exact_ssid_and_credentials(self):
        cases = (
            (b"Private Wi-Fi", b"Private Wi-Fi"),
            (b"65;66;", rb"65\\;66\\;"),
            (b" Wi-Fi ", rb"\sWi-Fi "),
            (b"Wi-Fi\xff", b"87;105;45;70;105;255;"),
        )
        for ssid, networkmanager_value in cases:
            with self.subTest(ssid=ssid):
                numeric = b";".join(str(byte).encode() for byte in ssid) + b";"
                original = PROFILE.encode().replace(b"ssid=Private Wi-Fi", b"ssid=" + numeric)
                rewritten = original.replace(b"ssid=" + numeric, b"ssid=" + networkmanager_value)
                with tempfile.TemporaryDirectory() as directory, file_owner(wifi):
                    installed = Path(directory).resolve() / "profile.nmconnection"
                    installed.write_bytes(rewritten)
                    installed.chmod(0o600)
                    wifi.verify_retained(installed, original, ())
                    installed.write_bytes(rewritten.replace(b"psk=private-secret", b"psk=private-secret "))
                    with self.assertRaisesRegex(ValueError, "Retained Wi-Fi profile changed"):
                        wifi.verify_retained(installed, original, ())

    def test_trailing_space_changes_the_network_name(self):
        original = PROFILE.encode()
        with tempfile.TemporaryDirectory() as directory, file_owner(wifi):
            installed = Path(directory).resolve() / "profile.nmconnection"
            installed.write_bytes(original.replace(b"ssid=Private Wi-Fi\n", b"ssid=Private Wi-Fi \n"))
            installed.chmod(0o600)
            with self.assertRaisesRegex(ValueError, "Retained Wi-Fi profile changed"):
                wifi.verify_retained(installed, original, ())

    def test_parse_errors_keep_profile_contents_private(self):
        with self.assertRaisesRegex(ValueError, "^Active Wi-Fi profile is invalid$"):
            sanitize(b"credential-without-section", UUID)
