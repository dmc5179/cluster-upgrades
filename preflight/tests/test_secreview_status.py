"""Security-review tests: blob-existence status classification (F3 and friends).

Mock servers only, on 127.0.0.1 (port 0). No credentials needed except where
noted (synthetic "preflight":"test" only).

Labels:
  - "FAILS against current code" = asserts the safe behaviour that the current
    implementation violates.
  - "(PASS, documents safe behaviour)" = passes today; records verified-safe
    behaviour. F3's 3xx rule is a documented design decision, so its test is
    labelled as recording the accepted risk.
"""
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from preflight.registry_http import RegistryClient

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


class EnvGuard:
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


class StatusTests(EnvGuard, unittest.TestCase):
    def test_3xx_is_present_accepted_risk(self):
        """A 3xx is present; login redirects can mask absence (accepted risk)."""
        for code in (301, 302, 307):
            def script(handler, code=code):
                return code, {"Location": "/login"}, b""

            server = Server(script)
            self.addCleanup(server.stop)
            client = RegistryClient(insecure_hosts=[server.host], timeout=5)
            result = client.check_blob(server.host, "org/app", "sha256:abc")
            self.assertEqual(result.status, "present")

    def test_500_is_error_not_present(self):
        # (PASS, documents safe behaviour): server errors are "error".
        server = Server(lambda h: (500, {}, b"oops"))
        self.addCleanup(server.stop)
        client = RegistryClient(insecure_hosts=[server.host], timeout=5)
        result = client.check_blob(server.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error, "registry request HTTP 500")

    def test_404_is_missing(self):
        # (PASS, documents safe behaviour): 404 is the only "missing".
        server = Server(lambda h: (404, {}, b""))
        self.addCleanup(server.stop)
        client = RegistryClient(insecure_hosts=[server.host], timeout=5)
        result = client.check_blob(server.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "missing")

    def test_401_bearer_challenge_loop_never_becomes_present(self):
        # (PASS, documents safe behaviour): an endless 401 loop with an
        # anonymous token endpoint ends in "error", never "present".
        def script(handler):
            if handler.command == "GET" and handler.path.startswith("/token"):
                body = json.dumps({"token": "never-accepted"}).encode()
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
        # Exactly one token fetch: no refresh loop.
        gets = [path for (method, path, _) in server.requests
                if method == "GET" and path.startswith("/token")]
        self.assertEqual(len(gets), 1)

    def test_401_basic_challenge_without_authfile_is_error(self):
        # (PASS, documents safe behaviour): Basic challenge with no authfile
        # configured is an error, not "present".
        server = Server(lambda h: (401, {"WWW-Authenticate":
                                         'Basic realm="x"'}, b""))
        self.addCleanup(server.stop)
        client = RegistryClient(insecure_hosts=[server.host], timeout=5)
        result = client.check_blob(server.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error, "registry requires Basic credentials")

    def test_malformed_token_responses_are_rejected(self):
        # (PASS, documents safe behaviour): empty, non-JSON, empty-token and
        # wrong-type token responses all yield "error", never "present".
        bodies = [b"", b"<html>login page</html>", b'{"token": ""}',
                  b'{"token": 42}', b'{"access_token": null}', b"[1, 2]"]

        for body in bodies:
            def script(handler, body=body):
                if handler.command == "GET" and \
                        handler.path.startswith("/token"):
                    return 200, {"Content-Type": "application/json"}, body
                return 401, {"WWW-Authenticate":
                             'Bearer realm="http://%s/token",service="test"'
                             % handler.headers.get("Host", "")}, b""

            server = Server(script)
            self.addCleanup(server.stop)
            client = RegistryClient(insecure_hosts=[server.host], timeout=5)
            result = client.check_blob(server.host, "org/app", "sha256:abc")
            self.assertEqual(
                result.status, "error",
                "malformed token response %r was accepted" % body[:30])

    def test_bearer_challenge_without_realm_is_error(self):
        # (PASS, documents safe behaviour): a Bearer challenge with no
        # parameters cannot cause any further request.
        server = Server(lambda h: (401, {"WWW-Authenticate": "Bearer"}, b""))
        self.addCleanup(server.stop)
        client = RegistryClient(insecure_hosts=[server.host], timeout=5)
        result = client.check_blob(server.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error, "Bearer challenge has no realm")
        # Only the initial HEAD reached the server.
        self.assertEqual(len(server.requests), 1)

    def test_3xx_on_token_request_is_not_followed(self):
        # (PASS, documents safe behaviour): a redirecting token endpoint is an
        # error; the client never follows it to another host/path.
        def script(handler):
            if handler.command == "GET" and handler.path.startswith("/token"):
                return 302, {"Location": "http://other-host/steal"}, b""
            return 401, {"WWW-Authenticate":
                         'Bearer realm="http://%s/token",service="test"'
                         % handler.headers.get("Host", "")}, b""

        server = Server(script)
        self.addCleanup(server.stop)
        client = RegistryClient(insecure_hosts=[server.host], timeout=5)
        result = client.check_blob(server.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error, "token request HTTP 302")
        # No request went to the redirect target path.
        self.assertFalse(any(path.startswith("/steal")
                             for (_, path, _) in server.requests))


if __name__ == "__main__":
    unittest.main()
