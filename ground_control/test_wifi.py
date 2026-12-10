import unittest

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

    def test_missing_credentials_fail_before_erase(self):
        with self.assertRaisesRegex(ValueError, "saved WPA2"):
            sanitize(PROFILE.replace("psk=private-secret", "psk-flags=1").encode(), UUID)

    def test_parse_errors_keep_profile_contents_private(self):
        with self.assertRaisesRegex(ValueError, "^Active Wi-Fi profile is invalid$"):
            sanitize(b"credential-without-section", UUID)
