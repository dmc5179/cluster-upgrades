"""Security-review tests: URL/path/authfile/challenge parsing edge cases (F4-F10).

Mock servers only, on 127.0.0.1 (port 0). Synthetic credentials
"preflight":"test" in tempfiles only.

Labels:
  - "FAILS against current code" = asserts the safe behaviour that the current
    implementation violates.
  - "(PASS, documents safe behaviour)" = passes today; records verified-safe
    behaviour (or by-design behaviour recorded as info-level risk).
"""
import base64
import json
import os
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from preflight.registry_http import RegistryClient, load_credentials, parse_challenge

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


def write_authfile(entries):
    stream = tempfile.NamedTemporaryFile("w", suffix=".json")
    json.dump({"auths": entries}, stream)
    stream.flush()
    return stream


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


class ParsingTests(EnvGuard, unittest.TestCase):
    def blob_script(self):
        def script(handler):
            return 404, {}, b""
        return script

    def test_blob_url_path_traversal_is_neutralized(self):
        # FAILS against current code: "." segments survive quoting in both the
        # repository and the digest, so a mirror rule or a hostile manifest
        # can move the Authorization-bearing request out of the intended
        # /v2/<repo>/blobs/ namespace.
        server = Server(self.blob_script())
        self.addCleanup(server.stop)
        client = RegistryClient(insecure_hosts=[server.host], timeout=5)
        client.check_blob(server.host, "org/../../admin", "sha256:abc")
        client.check_blob(server.host, "org/app", "../etc/passwd")
        paths = [path for (_, path, _) in server.requests]
        for path in paths:
            self.assertNotIn(
                "..", path,
                "raw '..' reached the wire in blob path %r" % path)

    def test_malformed_realm_url_returns_error_not_crash(self):
        # FAILS against current code: a challenge realm containing a control
        # character makes http.client raise http.client.InvalidURL (an
        # HTTPException, not an OSError), which escapes _request/check_blob
        # and crashes the whole checker run; the exception message embeds the
        # attacker-controlled URL.
        def script(handler):
            realm = "http://%s/to\x7fken" % handler.headers.get("Host", "")
            return 401, {"WWW-Authenticate":
                         'Bearer realm="%s",service="test"' % realm}, b""

        server = Server(script)
        self.addCleanup(server.stop)
        client = RegistryClient(insecure_hosts=[server.host], timeout=5)
        try:
            result = client.check_blob(server.host, "org/app", "sha256:abc")
        except Exception as exc:  # noqa: BLE001 - the finding is the raise
            self.fail("malformed realm crashed check_blob: %r" % (exc,))
        self.assertEqual(result.status, "error")

    def test_token_with_control_characters_returns_error_not_crash(self):
        # FAILS against current code: a token containing CRLF is accepted from
        # the token endpoint and then rejected by http.client.putheader with
        # ValueError('Invalid header value ...'), which escapes check_blob and
        # crashes the run; the traceback contains the injected header value.
        def script(handler):
            if handler.command == "GET" and handler.path.startswith("/token"):
                body = json.dumps({"token": "t\r\nEvil: 1"}).encode()
                return 200, {"Content-Type": "application/json"}, body
            return 401, {"WWW-Authenticate":
                         'Bearer realm="http://%s/token",service="test"'
                         % handler.headers.get("Host", "")}, b""

        server = Server(script)
        self.addCleanup(server.stop)
        client = RegistryClient(insecure_hosts=[server.host], timeout=5)
        try:
            result = client.check_blob(server.host, "org/app", "sha256:abc")
        except Exception as exc:  # noqa: BLE001 - the finding is the raise
            self.fail("control-character token crashed check_blob: %r" % (exc,))
        self.assertEqual(result.status, "error")

    def test_bare_host_does_not_fallback_across_ports(self):
        """Credentials match the exact host:port (documents accepted behaviour)."""
        def script(handler):
            if handler.headers.get("Authorization") == BASIC:
                return 200, {}, b""
            return 401, {"WWW-Authenticate": 'Basic realm="x"'}, b""

        server = Server(script)
        self.addCleanup(server.stop)
        with write_authfile({"127.0.0.1": {"username": USER,
                                           "password": PASSWORD}}) as authfile:
            client = RegistryClient(authfile=authfile.name,
                                    insecure_hosts=[server.host], timeout=5)
            result = client.check_blob(server.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "error")
        self.assertNotIn(BASIC, [auth for (_, _, auth) in server.requests])

    def test_authfile_http_prefix_entry_is_matched(self):
        # FAILS against current code (low, availability): podman/docker can
        # store authfile entries keyed "http://host:port" for insecure
        # registries; those credentials are silently never found.
        def script(handler):
            if handler.headers.get("Authorization") == BASIC:
                return 200, {}, b""
            return 401, {"WWW-Authenticate": 'Basic realm="x"'}, b""

        server = Server(script)
        self.addCleanup(server.stop)
        with write_authfile({"http://" + server.host:
                             {"username": USER, "password": PASSWORD}}) as authfile:
            client = RegistryClient(authfile=authfile.name,
                                    insecure_hosts=[server.host], timeout=5)
            result = client.check_blob(server.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "present")
        self.assertIn(BASIC, [auth for (_, _, auth) in server.requests])

    def test_multiple_challenges_first_scheme_wins(self):
        # (PASS, documents behaviour, info F10): a multi-challenge header is
        # reduced to the first scheme; leftover parameters are kept as junk
        # keys. No cross-host credential exposure results (Basic goes to the
        # registry host itself).
        scheme, params = parse_challenge(
            'Basic realm="x", Bearer realm="http://other/token",service="s"')
        self.assertEqual(scheme, "basic")
        self.assertEqual(params.get("realm"), "x")

    def test_scope_query_injection_repository_is_rejected(self):
        """Repository characters outside the OCI grammar are rejected locally."""
        def script(handler):
            if handler.path.startswith("/token"):
                return 200, {"Content-Type": "application/json"}, \
                    json.dumps({"token": "t"}).encode()
            auth = handler.headers.get("Authorization")
            if auth == "Bearer t":
                return 200, {}, b""
            return 401, {"WWW-Authenticate":
                         'Bearer realm="http://%s/token",service="test"'
                         % handler.headers.get("Host", "")}, b""

        server = Server(script)
        self.addCleanup(server.stop)
        client = RegistryClient(insecure_hosts=[server.host], timeout=5)
        result = client.check_blob(server.host, "x&x=1", "sha256:abc")
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error, "invalid repository or digest")
        token_paths = [path for (_, path, _) in server.requests
                       if path.startswith("/token")]
        self.assertEqual(token_paths, [])

    def test_special_characters_in_digest_are_escaped(self):
        """Digest characters outside the OCI grammar are rejected locally."""
        server = Server(self.blob_script())
        self.addCleanup(server.stop)
        client = RegistryClient(insecure_hosts=[server.host], timeout=5)
        result = client.check_blob(server.host, "org/app", "sha256:abc def")
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error, "invalid repository or digest")
        self.assertEqual(server.requests, [])

    def test_authfile_malformed_entries_are_rejected_safely(self):
        # (PASS, documents safe behaviour): non-dict entries, bad base64 and
        # colon-less auth values produce clean errors with no content leaked.
        bad_entries = [
            {"127.0.0.1": "not-a-dict"},
            {None: {"username": USER, "password": PASSWORD}},
        ]
        for entries in bad_entries:
            with write_authfile(entries) as authfile:
                self.assertIsNone(
                    load_credentials(authfile.name, "127.0.0.1:1234"))
        with write_authfile({"127.0.0.1:1234": {"auth": "!!not-base64!!"}}) as af:
            with self.assertRaises(ValueError):
                load_credentials(af.name, "127.0.0.1:1234")
        encoded = base64.b64encode(b"no-colon-here").decode()
        with write_authfile({"127.0.0.1:1234": {"auth": encoded}}) as af:
            with self.assertRaises(ValueError):
                load_credentials(af.name, "127.0.0.1:1234")


if __name__ == "__main__":
    unittest.main()
