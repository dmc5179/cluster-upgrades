"""Security-review tests: credential leakage paths (proxy interception, error strings).

SECURITY REVIEW HARNESS RULES (applies to every test_secreview_*.py file):
- Only in-process mock servers bound to 127.0.0.1 with port 0 are used.
- Only synthetic credentials, user "preflight" / password "test", written to
  tempfile authfiles (never any real authfile).
- No network access beyond 127.0.0.1.

Labels used below:
  - "FAILS against current code" = asserts the safe behaviour, which the
    current implementation violates (finding demo).
  - "(PASS, documents safe behaviour)" = passes today and records verified-safe
    behaviour.
"""
import base64
import json
import os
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


class RecordingHandler(BaseHTTPRequestHandler):
    """Records (method, path, Authorization) and answers per `owner.script`."""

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
        self.httpd = QuietServer(("127.0.0.1", 0), RecordingHandler)
        self.httpd.owner = self
        self.host = "127.0.0.1:%d" % self.httpd.server_port
        self.thread = threading.Thread(target=self.httpd.serve_forever)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()

    def authz_seen(self):
        return [auth for (_, _, auth) in self.requests if auth]


def write_authfile(host_key):
    stream = tempfile.NamedTemporaryFile("w", suffix=".json")
    json.dump({"auths": {host_key: {"username": USER, "password": PASSWORD}}},
              stream)
    stream.flush()
    return stream


class ProxyInterceptionTests(unittest.TestCase):
    """F1: ProxyHandler() with no arguments honours environment proxies, so
    credential-bearing requests can be delivered to an attacker-controlled
    proxy host."""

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

    def test_http_proxy_sees_registry_basic_credentials_accepted_behavior(self):
        """HTTP proxies see plain-HTTP credentials (documents accepted behaviour)."""
        def script(handler):
            if handler.command == "HEAD":
                if handler.headers.get("Authorization") == BASIC:
                    return 200, {}, b""
                return 401, {"WWW-Authenticate": 'Basic realm="x"'}, b""
            return 404, {}, b""

        server = Server(script)
        self.addCleanup(server.stop)
        os.environ["http_proxy"] = "http://" + server.host
        with write_authfile(server.host) as authfile:
            client = RegistryClient(authfile=authfile.name,
                                    insecure_hosts=[server.host], timeout=5)
            result = client.check_blob(server.host, "org/app", "sha256:abc")
        # Sanity: with http_proxy set the request is delivered to the proxy
        # mock (absolute-URI request line).
        self.assertTrue(server.requests, "proxy mock saw no request at all")
        self.assertIn(BASIC, server.authz_seen())

    def test_http_proxy_sees_token_basic_credentials_accepted_behavior(self):
        """HTTP proxies see token Basic auth (documents accepted behaviour)."""
        def script(handler):
            if handler.command == "GET" and handler.path.startswith("/token"):
                if handler.headers.get("Authorization") == BASIC:
                    body = json.dumps({"token": "attacker-issued"}).encode()
                    return 200, {"Content-Type": "application/json"}, body
                return 401, {"WWW-Authenticate": 'Basic realm="token"'}, b""
            if handler.command == "HEAD":
                if handler.headers.get("Authorization") == "Bearer attacker-issued":
                    return 200, {}, b""
                return 401, {"WWW-Authenticate":
                             'Bearer realm="http://%s/token",service="test"'
                             % handler.headers.get("Host", "")}, b""
            return 404, {}, b""

        server = Server(script)
        self.addCleanup(server.stop)
        os.environ["http_proxy"] = "http://" + server.host
        with write_authfile(server.host) as authfile:
            client = RegistryClient(authfile=authfile.name,
                                    insecure_hosts=[server.host], timeout=5)
            client.check_blob(server.host, "org/app", "sha256:abc")
        self.assertTrue(server.requests, "proxy mock saw no request at all")
        basic_to_proxy = [auth for auth in server.authz_seen()
                          if auth and auth.startswith("Basic ")]
        self.assertIn(BASIC, basic_to_proxy)

    def test_https_proxy_tunnel_sees_no_credentials_accepted_behavior(self):
        """HTTPS proxies see only CONNECT (documents accepted behaviour)."""
        connects = []

        class ConnectHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def do_CONNECT(self):
                connects.append((self.path,
                                 self.headers.get("Authorization")))
                self.send_response(502)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_HEAD = do_GET = do_CONNECT

        httpd = QuietServer(("127.0.0.1", 0), ConnectHandler)
        thread = threading.Thread(target=httpd.serve_forever)
        thread.start()
        # addCleanup runs LIFO: shutdown must be registered last so it runs
        # before join.
        self.addCleanup(thread.join)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        proxy_host = "127.0.0.1:%d" % httpd.server_port
        os.environ["https_proxy"] = "http://" + proxy_host
        client = RegistryClient(timeout=5)
        result = client.check_blob("127.0.0.1:1", "org/app", "sha256:abc")
        self.assertEqual(result.status, "error")
        self.assertTrue(connects, "proxy mock saw no CONNECT at all")
        for _, auth in connects:
            self.assertIsNone(auth)
            self.assertNotIn("Basic ", auth or "")


class ErrorStringLeakTests(unittest.TestCase):
    """(PASS, documents safe behaviour): BlobCheck.error never contains
    credentials, tokens, realm URLs, or authfile paths, across error paths."""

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

    def _assert_no_credentials(self, blobcheck):
        text = (blobcheck.error or "")
        self.assertNotIn(USER, text)
        self.assertNotIn(PASSWORD, text)
        self.assertNotIn(BASIC, text)
        self.assertNotIn("cHJlZmxpZ2h0", text)  # base64 of "preflight:test"
        self.assertNotIn("127.0.0.1", text)     # no realm/registry URLs either
        self.assertNotIn(".json", text)         # no authfile path

    def test_error_strings_never_contain_credentials(self):
        def always_401(handler):
            return 401, {"WWW-Authenticate": 'Basic realm="x"'}, b""

        server = Server(always_401)
        self.addCleanup(server.stop)
        with write_authfile(server.host) as authfile:
            client = RegistryClient(authfile=authfile.name,
                                    insecure_hosts=[server.host], timeout=5)
            # Basic challenge path (credentials exist and would be sent).
            self._assert_no_credentials(
                client.check_blob(server.host, "org/app", "sha256:abc"))
        # No authfile at all: "requires Basic credentials" error.
        client = RegistryClient(insecure_hosts=[server.host], timeout=5)
        self._assert_no_credentials(
            client.check_blob(server.host, "org/app", "sha256:abc"))
        # Unreachable host: network error string.
        dead = Server(always_401)
        dead_host = dead.host
        dead.stop()
        client = RegistryClient(insecure_hosts=[dead_host], timeout=5)
        self._assert_no_credentials(
            client.check_blob(dead_host, "org/app", "sha256:abc"))
        # Broken authfile: parse error string.
        stream = tempfile.NamedTemporaryFile("w", suffix=".json")
        stream.write("{not json")
        stream.flush()
        client = RegistryClient(authfile=stream.name,
                                insecure_hosts=[server.host], timeout=5)
        self._assert_no_credentials(
            client.check_blob(server.host, "org/app", "sha256:abc"))
        stream.close()

    def test_final_401_error_is_generic(self):
        # (PASS, documents safe behaviour): after a token is fetched and still
        # rejected, the error is the generic message (no token echo).
        def script(handler):
            if handler.command == "GET" and handler.path.startswith("/token"):
                body = json.dumps({"token": "secret-token-abc"}).encode()
                return 200, {"Content-Type": "application/json"}, body
            return 401, {"WWW-Authenticate":
                         'Bearer realm="http://%s/token",service="test"'
                         % handler.headers.get("Host", "")}, b""

        server = Server(script)
        self.addCleanup(server.stop)
        client = RegistryClient(insecure_hosts=[server.host], timeout=5)
        result = client.check_blob(server.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error,
                         "registry authentication failed (HTTP 401/403)")
        self.assertNotIn("secret-token-abc", result.error or "")


if __name__ == "__main__":
    unittest.main()
