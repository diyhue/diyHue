"""HTTPS API: a client that stalls in the TLS handshake must not block the port.

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_https_handshake
"""
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

from flask import Flask  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402
from functions.tls import httpsContext  # noqa: E402


@unittest.skipUnless(shutil.which("openssl"), "needs the openssl binary")
class HttpsHandshakeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        key, crt, cert = (str(Path(cls.tmp.name) / name) for name in ("private.key", "public.crt", "cert.pem"))
        subprocess.run(["openssl", "req", "-new", "-x509", "-nodes", "-days", "2", "-subj", "/CN=diyhue-test",
                        "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-keyout", key, "-out", crt],
                       check=True, capture_output=True)
        Path(cert).write_text(Path(key).read_text() + Path(crt).read_text())
        cls.cert = cert

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        app = Flask(__name__)
        app.add_url_rule("/ping", view_func=lambda: "pong")
        # threaded like app.run(), which HueEmulator3 uses
        self.server = make_server("127.0.0.1", 0, app, threaded=True, ssl_context=httpsContext(self.cert))
        self.port = self.server.server_port
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)

    def get(self):
        client = ssl.create_default_context()
        client.check_hostname = False
        client.verify_mode = ssl.CERT_NONE
        with urllib.request.urlopen("https://127.0.0.1:%d/ping" % self.port, context=client, timeout=5) as response:
            return response.read()

    def test_request_is_served(self):
        self.assertEqual(self.get(), b"pong")

    def test_stalled_handshake_does_not_block_other_clients(self):
        # connects and never sends a ClientHello
        stalled = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(stalled.close)
        self.assertEqual(self.get(), b"pong")
        self.assertEqual(self.get(), b"pong")


if __name__ == "__main__":
    unittest.main()
