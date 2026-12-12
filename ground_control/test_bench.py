"""Bench-specific trust and device readiness checks."""

import subprocess
import tempfile
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .bench_tls import bundle_bench_tls
from .integration import bench_preflight as probe
from .release import BenchHTTPS, release_opener


class BenchTests(unittest.TestCase):
    def test_private_leaf_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory)
            key, cert = package / "key", package / "cert"
            subprocess.run(["openssl", "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                            "-x509", "-nodes", "-subj", "/CN=bench", "-addext", "subjectAltName=IP:192.168.1.5",
                            "-keyout", key, "-out", cert], check=True, capture_output=True)
            with self.assertRaises(ValueError):
                bundle_bench_tls(package, "https://1.1.1.1:8443/ground-control", cert)
            with self.assertRaises(subprocess.CalledProcessError):
                bundle_bench_tls(package, "https://192.168.1.6:8443/ground-control", cert)
            bundle_bench_tls(package, "https://192.168.1.5:8443/ground-control", cert)
            with patch("importlib.resources.files", return_value=package):
                handler = next(h for h in release_opener().handlers if isinstance(h, BenchHTTPS))
            with patch.object(handler.bench, "https_open") as private, patch.object(urllib.request.HTTPSHandler, "https_open") as public:
                handler.https_open(urllib.request.Request("https://192.168.1.5:8443/ground-control"))
                private.assert_called_once()
                public.assert_not_called()
                handler.https_open(urllib.request.Request("https://192.168.1.5:9443/ground-control"))
                handler.https_open(urllib.request.Request("https://example.com/"))
                self.assertEqual(public.call_count, 2)
                private.assert_called_once()

    def test_preflight(self):
        release = dict(channel="stable", revision="test", checkout=dict(size=1, expanded_size=2, entries=3),
                       images={"main": {"boot": dict(raw_size=4, size=5)}})
        stats = SimpleNamespace(f_bavail=2**24, f_frsize=4096, f_favail=10000)
        with patch.object(probe, "Path") as path, patch.object(probe, "subprocess") as commands, \
                patch.object(probe.os.path, "lexists", return_value=False) as exists, \
                patch.object(probe.os, "statvfs", return_value=stats), patch.object(probe, "delivery", return_value=[release]):
            def run(offroad=b"1"):
                path.return_value.read_bytes.side_effect = [b"comma mici\0", offroad]
                path.return_value.read_text.return_value = "20.8.3\n"
                commands.check_output.side_effect = ["", "", "802-11-wireless:wlan0\n"]
                probe.check("", "", {})

            run()
            with self.assertRaisesRegex(SystemExit, "offroad"):
                run(b"0")
            exists.return_value = True
            with self.assertRaisesRegex(SystemExit, "Existing"):
                run()
            exists.return_value = False
            stats.f_favail = 10
            with self.assertRaisesRegex(SystemExit, "userdata"):
                run()
