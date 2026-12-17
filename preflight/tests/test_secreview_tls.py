"""Security-review tests: TLS context selection and https->http downgrade (hunt item 5).

Mock servers only, on 127.0.0.1 (port 0). Certificates are generated locally
with openssl into a tempdir. Synthetic credentials "preflight":"test" only.

Labels:
  - "(PASS, documents safe behaviour)" = passes today; records verified-safe
    behaviour.
  - "(PASS, documents designed downgrade)" = records the intended insecure-host
    fallback for explicitly-listed hosts.
"""
import base64
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from preflight.registry_http import RegistryClient

USER = "preflight"
PASSWORD = "test"
BASIC = "Basic " + base64.b64encode(
    (USER + ":" + PASSWORD).encode()).decode()

PROXY_VARS = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
              "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy")


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class ScriptedHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _reply(self):
        owner = self.server.owner
        owner.requests.append((self.command, self.path,
                               self.headers.get("Authorization")))
        code, headers, body = owner.script(self)
        self.send_response(code)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    do_GET = do_HEAD = _reply


class Server:
    def __init__(self, script):
        self.requests = []
        self.script = script
        self.httpd = QuietServer(("127.0.0.1", 0), ScriptedHandler)
        self.httpd.owner = self
        self.host = "127.0.0.1:%d" % self.httpd.server_port
        self.thread = threading.Thread(target=self.httpd.serve_forever)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()

    def hits(self):
        return len(self.requests)


def make_cert(tmpdir):
    cert = os.path.join(tmpdir, "cert.pem")
    key = os.path.join(tmpdir, "key.pem")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", key, "-out", cert, "-days", "2", "-subj", "/CN=127.0.0.1",
         "-addext", "subjectAltName=IP:127.0.0.1"],
        check=True, capture_output=True)
    return cert, key


class EnvGuard(unittest.TestCase):
    def setUp(self):
        self.saved = {key: os.environ.get(key) for key in PROXY_VARS}
        for key in PROXY_VARS:
            os.environ.pop(key, None)

    def tearDown(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class TLSTests(EnvGuard):
    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.mkdtemp(prefix="secreview-tls-")
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        self.cert, self.key = make_cert(self.tmpdir)

    def tls_server(self):
        server = Server(lambda h: (200, {}, b""))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, self.key)
        server.httpd.socket = context.wrap_socket(server.httpd.socket,
                                                  server_side=True)
        return server

    def test_secure_host_with_untrusted_cert_never_falls_back_to_http(self):
        # (PASS, documents safe behaviour): a host NOT listed in
        # insecure_hosts is only ever tried over https; a certificate
        # verification failure yields "error" and no plain-HTTP fallback
        # attempt is made (here: against a companion http server the client
        # could not even know about, and in general no http scheme is tried).
        tls = self.tls_server()
        self.addCleanup(tls.stop)
        http_companion = Server(lambda h: (200, {}, b""))
        self.addCleanup(http_companion.stop)
        client = RegistryClient(insecure_hosts=[], timeout=5)
        result = client.check_blob(tls.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error, "registry TLS handshake failed")
        self.assertEqual(http_companion.hits(), 0)
        self.assertEqual(tls.hits(), 0)  # handshake failed before any request

    def test_secure_host_with_ca_file_verifies(self):
        # (PASS, documents safe behaviour): ca_file is honoured; a self-signed
        # registry presented via ca_file verifies and succeeds.
        tls = self.tls_server()
        self.addCleanup(tls.stop)
        client = RegistryClient(ca_file=self.cert, timeout=5)
        result = client.check_blob(tls.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "present")
        self.assertEqual(tls.hits(), 1)

    def test_secure_host_rejects_unverified_cert_even_with_other_ca_file(self):
        # (PASS, documents safe behaviour): a ca_file for a DIFFERENT CA does
        # not make an unrelated self-signed registry pass.
        other_dir = tempfile.mkdtemp(prefix="secreview-tls2-")
        self.addCleanup(shutil.rmtree, other_dir, ignore_errors=True)
        other_cert, _ = make_cert(other_dir)
        tls = self.tls_server()
        self.addCleanup(tls.stop)
        client = RegistryClient(ca_file=other_cert, timeout=5)
        result = client.check_blob(tls.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "error")

    def test_insecure_host_falls_back_from_broken_tls_to_http(self):
        # (PASS, documents designed downgrade): for a host explicitly listed
        # in insecure_hosts, a failed https handshake falls back to plain
        # http on the same host:port (registry_http.py:94-101). Here the
        # endpoint speaks plain http only, so the TLS ClientHello fails the
        # handshake and the http retry succeeds.
        plain = Server(lambda h: (200, {}, b""))
        self.addCleanup(plain.stop)
        client = RegistryClient(insecure_hosts=[plain.host], timeout=5)
        result = client.check_blob(plain.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "present")
        # The http retry (a real logged request) succeeded after the failed
        # TLS handshake (which never reaches the handler as a request).
        self.assertGreaterEqual(plain.hits(), 1)

    def test_insecure_host_downgrade_sends_credentials_over_http(self):
        # (PASS, documents designed downgrade, info-level risk): after the
        # downgrade, Basic credentials ARE sent over plain http — acceptable
        # only because the operator explicitly listed the host as insecure.
        def script(handler):
            if handler.headers.get("Authorization") == BASIC:
                return 200, {}, b""
            return 401, {"WWW-Authenticate": 'Basic realm="x"'}, b""

        plain = Server(script)
        self.addCleanup(plain.stop)
        with tempfile.NamedTemporaryFile("w", suffix=".json") as authfile:
            json.dump({"auths": {plain.host: {"username": USER,
                                              "password": PASSWORD}}},
                      authfile)
            authfile.flush()
            client = RegistryClient(authfile=authfile.name,
                                    insecure_hosts=[plain.host], timeout=5)
            result = client.check_blob(plain.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "present")
        self.assertIn(BASIC, [auth for (_, _, auth) in plain.requests])


if __name__ == "__main__":
    unittest.main()
