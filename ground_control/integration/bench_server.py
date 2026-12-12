"""Serve only the exported Ground Control tree inside the bench container."""

import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from shutil import copyfileobj

root = Path("/site")
assets = {"/" + str(path.relative_to(root)): path for path in (root / "ground-control").rglob("*")
          if path.is_file() and not path.is_symlink() and path.resolve() == path}


class BenchHandler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.serve(False)

    def do_GET(self):
        self.serve(True)

    def serve(self, body):
        path = assets.get(self.path)
        if path is None:
            self.send_error(404)
            return
        with path.open("rb") as stream:
            self.send_response(200)
            self.send_header("Content-Length", str(path.stat().st_size))
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if body:
                copyfileobj(stream, self.wfile, 1024 * 1024)


class Server(ThreadingHTTPServer):
    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(30)
        return context.wrap_socket(connection, server_side=True, do_handshake_on_connect=False), address


context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.minimum_version = ssl.TLSVersion.TLSv1_2
context.load_cert_chain("/cert.pem", "/tls.key")
Server(("", 8443), BenchHandler).serve_forever()
