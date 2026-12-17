"""Security-review tests: token realm validation (F2) and token-lock behaviour (F7).

Mock servers only, on 127.0.0.1 (port 0). Synthetic credentials
"preflight":"test" in tempfiles only.

Labels:
  - "FAILS against current code" = asserts the safe behaviour that the current
    implementation violates.
  - "(PASS, documents safe behaviour)" = passes today; records verified-safe
    behaviour.
"""
import base64
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import ssl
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
    """Records requests; replies from server.owner.script(handler)."""

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _reply(self):
        owner = self.server.owner
        code, headers, body = owner.script(self)
        owner.requests.append((self.command, self.path,
                               self.headers.get("Authorization"), code))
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
        return [auth for (_, _, auth, _) in self.requests if auth]


def write_authfile(host_key, user=USER, password=PASSWORD):
    stream = tempfile.NamedTemporaryFile("w", suffix=".json")
    json.dump({"auths": {host_key: {"username": user, "password": password}}},
              stream)
    stream.flush()
    return stream


def make_cert(tmpdir):
    cert = os.path.join(tmpdir, "cert.pem")
    key = os.path.join(tmpdir, "key.pem")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", key, "-out", cert, "-days", "2", "-subj", "/CN=127.0.0.1",
         "-addext", "subjectAltName=IP:127.0.0.1"],
        check=True, capture_output=True)
    return cert, key


class TLSServer(Server):
    """Server variant speaking TLS with a self-signed certificate."""

    def __init__(self, script, tmpdir):
        super().__init__(script)
        cert, key = make_cert(tmpdir)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.httpd.socket = context.wrap_socket(self.httpd.socket,
                                                server_side=True)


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


class TokenRealmTests(EnvGuard, unittest.TestCase):
    """F2: the realm host from the challenge is never validated against its
    own scheme/TLS guarantees; checks use the *registry* host's flags."""

    def registry_script(self, realm):
        token_host = realm.split("//", 1)[1].split("/", 1)[0]

        def script(handler):
            if handler.command == "GET" and handler.path.startswith("/token"):
                if handler.headers.get("Authorization") == BASIC:
                    body = json.dumps({"token": "token-from-realm"}).encode()
                    return 200, {"Content-Type": "application/json"}, body
                return 401, {"WWW-Authenticate": 'Basic realm="token"'}, b""
            if handler.command == "HEAD":
                if handler.headers.get("Authorization") == "Bearer token-from-realm":
                    return 200, {}, b""
                return 401, {"WWW-Authenticate":
                             'Bearer realm="%s",service="test"' % realm}, b""
            return 404, {}, b""

        return script

    def test_http_realm_on_other_host_receives_no_credentials(self):
        # FAILS against current code: with the registry host marked insecure,
        # a challenge may point the token realm at ANY other host over plain
        # http, and the registry's Basic credentials are sent there in
        # cleartext. Safe behaviour: no credentials to a realm host that is
        # not itself explicitly trusted for http.
        collector = Server(lambda h: (200, {"Content-Type": "application/json"},
                                      json.dumps({"token": "token-from-realm"}).encode()))
        self.addCleanup(collector.stop)
        registry = Server(self.registry_script("http://%s/token" % collector.host))
        self.addCleanup(registry.stop)
        with write_authfile(registry.host) as authfile:
            client = RegistryClient(authfile=authfile.name,
                                    insecure_hosts=[registry.host], timeout=5)
            result = client.check_blob(registry.host, "org/app", "sha256:abc")
        self.assertEqual(collector.authz_seen(), [],
                         "Basic credentials were sent to a cleartext token "
                         "realm on a host that was never trusted for http")
        self.assertNotIn(BASIC, collector.authz_seen())

    def test_https_realm_on_other_host_is_certificate_verified(self):
        # FAILS against current code: for an insecure registry, an https token
        # realm on any other host is contacted with the *unverified* SSL
        # context (registry_http.py:181 selects the context by the registry
        # host's flag), so a self-signed/mismatched certificate is accepted
        # and Basic credentials are handed to it. Safe behaviour: the client
        # must verify the realm host's certificate (or refuse), and must not
        # deliver credentials.
        tmpdir = tempfile.mkdtemp(prefix="secreview-tls-")
        self.addCleanup(shutil.rmtree, tmpdir, ignore_errors=True)

        def script(handler):
            return 200, {"Content-Type": "application/json"}, \
                json.dumps({"token": "token-from-realm"}).encode()

        realm = TLSServer(script, tmpdir)
        self.addCleanup(realm.stop)
        registry = Server(self.registry_script("https://%s/token" % realm.host))
        self.addCleanup(registry.stop)
        with write_authfile(registry.host) as authfile:
            client = RegistryClient(authfile=authfile.name,
                                    insecure_hosts=[registry.host], timeout=5)
            result = client.check_blob(registry.host, "org/app", "sha256:abc")
        self.assertEqual(realm.requests, [],
                         "credentials were delivered over an UNVERIFIED TLS "
                         "connection to a self-signed token realm on a host "
                         "never marked insecure")
        self.assertNotEqual(result.status, "present")

    def test_tokens_not_reused_across_registries(self):
        # (PASS, documents safe behaviour): the token cache is keyed
        # (host, repository); each registry only ever sees its own token.
        def make(name):
            def script(handler):
                if handler.command == "GET" and handler.path.startswith("/token"):
                    body = json.dumps({"token": "token-" + name}).encode()
                    return 200, {"Content-Type": "application/json"}, body
                if handler.headers.get("Authorization") == "Bearer token-" + name:
                    return 200, {}, b""
                return 401, {"WWW-Authenticate":
                             'Bearer realm="http://%s/token",service="test"'
                             % handler.headers.get("Host", "")}, b""
            return script

        first = Server(make("first"))
        second = Server(make("second"))
        self.addCleanup(first.stop)
        self.addCleanup(second.stop)
        client = RegistryClient(insecure_hosts=[first.host, second.host],
                                timeout=5)
        self.assertEqual(
            client.check_blob(first.host, "org/app", "sha256:abc").status,
            "present")
        self.assertEqual(
            client.check_blob(second.host, "org/app", "sha256:abc").status,
            "present")
        self.assertEqual(first.authz_seen(),
                         ["Bearer token-first"])
        self.assertEqual(second.authz_seen(),
                         ["Bearer token-second"])

    def test_tokens_not_reused_across_repositories(self):
        # (PASS, documents safe behaviour): same host, different repositories
        # fetch independent tokens.
        def script(handler):
            if handler.command == "GET" and handler.path.startswith("/token"):
                scope = handler.path.split("scope=", 1)[1]
                body = json.dumps({"token": "tok-" + scope}).encode()
                return 200, {"Content-Type": "application/json"}, body
            path = handler.path.split("?", 1)[0]
            repo = path.split("/v2/", 1)[1].split("/blobs/", 1)[0]
            expected_scope = ("repository:" + repo + ":pull")
            expected_scope = (expected_scope.replace(":", "%3A")
                              .replace("/", "%2F"))
            if handler.headers.get("Authorization") == \
                    "Bearer tok-" + expected_scope:
                return 200, {}, b""
            return 401, {"WWW-Authenticate":
                         'Bearer realm="http://%s/token",service="test"'
                         % handler.headers.get("Host", "")}, b""

        server = Server(script)
        self.addCleanup(server.stop)
        client = RegistryClient(insecure_hosts=[server.host], timeout=5)
        self.assertEqual(
            client.check_blob(server.host, "org/app", "sha256:abc").status,
            "present")
        self.assertEqual(
            client.check_blob(server.host, "other/repo", "sha256:abc").status,
            "present")
        # Two distinct token requests, one per repository.
        token_paths = [path for (_, path, _, _) in server.requests
                       if path.startswith("/token")]
        self.assertEqual(len(token_paths), 2)
        self.assertNotEqual(token_paths[0], token_paths[1])


class TokenLockTests(EnvGuard, unittest.TestCase):
    """F7: the global token lock is held across the token network fetch."""

    def test_slow_token_endpoint_does_not_block_other_registries(self):
        # FAILS against current code: a hanging token endpoint on registry A
        # holds the global lock, so an independent, fast registry B cannot
        # fetch its own token until A's request times out.
        def slow_script(handler):
            if handler.command == "GET" and handler.path.startswith("/token"):
                time.sleep(3.0)
                body = json.dumps({"token": "token-slow"}).encode()
                return 200, {"Content-Type": "application/json"}, body
            if handler.headers.get("Authorization") == "Bearer token-slow":
                return 200, {}, b""
            return 401, {"WWW-Authenticate":
                         'Bearer realm="http://%s/token",service="test"'
                         % handler.headers.get("Host", "")}, b""

        def fast_script(handler):
            if handler.command == "GET" and handler.path.startswith("/token"):
                body = json.dumps({"token": "token-fast"}).encode()
                return 200, {"Content-Type": "application/json"}, body
            if handler.headers.get("Authorization") == "Bearer token-fast":
                return 200, {}, b""
            return 401, {"WWW-Authenticate":
                         'Bearer realm="http://%s/token",service="test"'
                         % handler.headers.get("Host", "")}, b""

        slow = Server(slow_script)
        fast = Server(fast_script)
        self.addCleanup(slow.stop)
        self.addCleanup(fast.stop)
        client = RegistryClient(insecure_hosts=[slow.host, fast.host], timeout=2)

        slow_result = {}

        def check_slow():
            slow_result["value"] = client.check_blob(
                slow.host, "org/app", "sha256:abc")

        thread = threading.Thread(target=check_slow)
        thread.start()
        time.sleep(0.3)  # let the slow check acquire the lock first
        started = time.monotonic()
        fast_result = client.check_blob(fast.host, "org/app", "sha256:abc")
        fast_elapsed = time.monotonic() - started
        thread.join(timeout=10)
        self.assertEqual(fast_result.status, "present")
        # Fast registry alone completes in well under a second; with the
        # global lock held by the slow registry it takes ~1.7s+.
        self.assertLess(fast_elapsed, 1.0,
                        "fast registry was blocked %.2fs by the slow token "
                        "endpoint on another registry" % fast_elapsed)


class ConcurrencyTests(EnvGuard, unittest.TestCase):
    def test_concurrent_refresh_is_bounded(self):
        # (PASS, documents safe behaviour): 8 threads hammering a registry
        # whose first issued token is revoked produce a bounded number of
        # token requests (one refresh per rejected token, no loop).
        requests = []
        token_gets = {"count": 0}
        state = {"revoked": False}
        lock = threading.Lock()

        def script(handler):
            if handler.command == "GET" and handler.path.startswith("/token"):
                with lock:
                    token_gets["count"] += 1
                    token = ("token-a" if token_gets["count"] == 1
                             else "token-b")
                    requests.append(("GET", handler.path, None, 200))
                body = json.dumps({"token": token}).encode()
                return 200, {"Content-Type": "application/json"}, body
            auth = handler.headers.get("Authorization") or ""
            with lock:
                if auth == "Bearer token-a" and state["revoked"]:
                    requests.append(("HEAD", handler.path, auth, 401))
                    rejected = True
                else:
                    if auth == "Bearer token-a":
                        state["revoked"] = True
                    requests.append(("HEAD", handler.path, auth, 200))
                    rejected = False
            if rejected:
                return 401, {"WWW-Authenticate":
                             'Bearer realm="http://%s/token",service="test"'
                             % handler.headers.get("Host", "")}, b""
            return 200, {}, b""

        server = Server(script)
        self.addCleanup(server.stop)
        client = RegistryClient(insecure_hosts=[server.host], timeout=5)
        errors = []

        def worker():
            for _ in range(3):
                result = client.check_blob(server.host, "org/app",
                                           "sha256:abc")
                if result.status != "present":
                    errors.append(result)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual([(error.status, error.error) for error in errors], [],
                         "server request log: %r" % (server.requests,))
        self.assertLessEqual(len(requests), 25,
                             "token refresh looped: %d token requests" %
                             len(requests))


if __name__ == "__main__":
    unittest.main()
