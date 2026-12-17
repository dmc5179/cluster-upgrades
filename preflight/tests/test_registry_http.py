import base64
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from preflight.registry_http import RegistryClient, load_credentials, parse_challenge


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass


class RegistryHTTPTests(unittest.TestCase):
    def setUp(self):
        self.old_no_proxy = os.environ.get("NO_PROXY")
        os.environ["NO_PROXY"] = "127.0.0.1,localhost"
        self.mode = "redirect"
        self.redirect_hits = 0
        self.token_requests = 0
        self.token_authorizations = []
        self.revoke_token_a = False
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def send(self, code, headers=None, body=b""):
                self.send_response(code)
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def do_HEAD(self):
                if self.path == "/redirected":
                    owner.redirect_hits += 1
                    return self.send(200)
                if owner.mode == "redirect":
                    return self.send(307, {"Location": "/redirected"})
                if owner.mode == "missing":
                    return self.send(404)
                if owner.mode == "auth":
                    realm = "http://127.0.0.1:{}/token".format(self.server.server_port)
                    return self.send(401, {"WWW-Authenticate":
                        'Bearer realm="{}",service="test"'.format(realm)})
                if owner.mode in ("expiring", "reject_tokens", "credential_auth"):
                    authorization = self.headers.get("Authorization")
                    accepted = (owner.mode == "expiring" and
                                ((authorization == "Bearer token-a" and not owner.revoke_token_a) or
                                 authorization == "Bearer token-b"))
                    if accepted or (owner.mode == "credential_auth" and
                                    authorization == "Bearer secret-token"):
                        return self.send(200)
                    realm = "http://127.0.0.1:{}/token".format(self.server.server_port)
                    return self.send(401, {"WWW-Authenticate":
                        'Bearer realm="{}",service="test"'.format(realm)})
                return self.send(500)

            def do_GET(self):
                if self.path.startswith("/token"):
                    owner.token_requests += 1
                    owner.token_authorizations.append(self.headers.get("Authorization"))
                    if owner.mode == "expiring":
                        token = "token-a" if owner.token_requests == 1 else "token-b"
                        return self.send(200, body=json.dumps({"token": token}).encode())
                    return self.send(200, body=b'{"token":"secret-token"}')
                return self.send(404)

        self.server = QuietServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.host = "127.0.0.1:{}".format(self.server.server_port)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        if self.old_no_proxy is None:
            os.environ.pop("NO_PROXY", None)
        else:
            os.environ["NO_PROXY"] = self.old_no_proxy

    def client(self):
        return RegistryClient(insecure_hosts=[self.host], timeout=2)

    def authfile(self):
        stream = tempfile.NamedTemporaryFile("w")
        json.dump({"auths": {self.host: {"username": "user", "password": "pass"}}}, stream)
        stream.flush()
        return stream

    def test_bearer_challenge_parser_handles_quoted_commas(self):
        scheme, params = parse_challenge(
            'Bearer realm="http://example/token?a=1,2",service="one,two",scope="x"')
        self.assertEqual(scheme, "bearer")
        self.assertEqual(params["realm"], "http://example/token?a=1,2")
        self.assertEqual(params["service"], "one,two")

    def test_authfile_lookup_variants_and_fields(self):
        encoded = base64.b64encode(b"user:pass").decode()
        variants = [self.host, "https://" + self.host, "http://" + self.host]
        for key in variants:
            with self.subTest(key=key), tempfile.NamedTemporaryFile("w") as stream:
                json.dump({"auths": {key: {"auth": encoded}}}, stream)
                stream.flush()
                self.assertEqual(load_credentials(stream.name, self.host), ("user", "pass"))
        with tempfile.NamedTemporaryFile("w") as stream:
            json.dump({"auths": {"127.0.0.1": {"auth": encoded}}}, stream)
            stream.flush()
            self.assertIsNone(load_credentials(stream.name, self.host))
        with tempfile.NamedTemporaryFile("w") as stream:
            json.dump({"auths": {self.host: {"username": "u", "password": "p"}}}, stream)
            stream.flush()
            self.assertEqual(load_credentials(stream.name, self.host), ("u", "p"))

    def test_redirect_is_present_without_following(self):
        result = self.client().check_blob(self.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "present")
        self.assertEqual(self.redirect_hits, 0)

    def test_404_is_missing(self):
        self.mode = "missing"
        self.assertEqual(self.client().check_blob(
            self.host, "org/app", "sha256:abc").status, "missing")

    def test_401_after_token_is_error(self):
        self.mode = "auth"
        result = self.client().check_blob(self.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "error")
        self.assertIn("authentication failed", result.error)
        self.assertNotIn("secret-token", result.error)

    def test_expired_cached_token_is_refreshed_once(self):
        self.mode = "expiring"
        client = self.client()
        self.assertEqual(client.check_blob(
            self.host, "org/app", "sha256:abc").status, "present")
        self.assertEqual(self.token_requests, 1)

        self.revoke_token_a = True
        self.assertEqual(client.check_blob(
            self.host, "org/app", "sha256:abc").status, "present")
        self.assertEqual(self.token_requests, 2)

    def test_server_rejecting_tokens_does_not_retry_forever(self):
        self.mode = "reject_tokens"
        client = self.client()
        result = client.check_blob(self.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error, "registry authentication failed (HTTP 401/403)")
        first_request_count = self.token_requests
        self.assertLessEqual(first_request_count, 2)

        result = client.check_blob(self.host, "org/app", "sha256:abc")
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error, "registry authentication failed (HTTP 401/403)")
        self.assertLessEqual(self.token_requests - first_request_count, 2)

    def test_http_realm_without_insecure_host_refuses_credentials(self):
        self.mode = "credential_auth"
        with self.authfile() as authfile:
            client = RegistryClient(authfile=authfile.name, timeout=2)
            token, error = client._bearer_token(
                self.host, "org/app", {"realm": "http://{}/token".format(self.host)}, False)
        self.assertIsNone(token)
        self.assertEqual(error,
                         "refusing to send registry credentials to non-HTTPS token realm")
        self.assertEqual(self.token_authorizations, [])

    def test_http_realm_with_insecure_host_sends_credentials(self):
        self.mode = "credential_auth"
        with self.authfile() as authfile:
            client = RegistryClient(authfile=authfile.name,
                                    insecure_hosts=[self.host], timeout=2)
            result = client.check_blob(self.host, "org/app", "sha256:abc")
        expected = "Basic " + base64.b64encode(b"user:pass").decode("ascii")
        self.assertEqual(result.status, "present")
        self.assertEqual(self.token_authorizations, [expected])

    def test_unsupported_token_realm_scheme_is_error(self):
        client = self.client()
        token, error = client._bearer_token(
            self.host, "org/app", {"realm": "ftp://auth.example/token"}, True)
        self.assertIsNone(token)
        self.assertEqual(error, "unsupported Bearer token realm scheme")


if __name__ == "__main__":
    unittest.main()
