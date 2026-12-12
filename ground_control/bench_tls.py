"""Build a private HTTPS trust configuration for a bench installer and ramdisk."""

import ipaddress
import json
import ssl
import subprocess
from urllib.parse import urlsplit

from .release import require


def bundle_bench_tls(package, base, certificate):
    if certificate is None:
        return
    url = urlsplit(base)
    host = ipaddress.IPv4Address(url.hostname)
    require(url.scheme == "https" and host.is_private and not host.is_unspecified
            and url.port and url.path.rstrip("/") == "/ground-control" and not url.username,
            "Bench TLS requires a private HTTPS IPv4 address, port and /ground-control path")
    # Serialize only the leaf certificate, even if the input also contains a private key.
    pem = subprocess.check_output(["openssl", "x509", "-in", certificate, "-outform", "PEM"], text=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=pem)
    subprocess.run(["openssl", "verify", "-CAfile", certificate, "-purpose", "sslserver", "-verify_ip",
                    str(host), certificate], capture_output=True, check=True)
    (package / "bench-tls.json").write_text(json.dumps({"host": url.netloc, "certificate": pem}, sort_keys=True))
