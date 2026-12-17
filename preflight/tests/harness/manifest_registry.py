#!/usr/bin/env python3
"""Minimal OCI distribution server for preflight negative tests.

Serves GET/HEAD /v2/ and /v2/<repo>/manifests/<tag-or-digest> from a directory:

    <root>/<repo path>/manifests/<ref>     (ref is a tag, or "sha256:<hex>")

Blob HEAD requests are answered from empty marker files at ``<repo>/blobs/<digest>``.

Usage: manifest_registry.py <root> [--port 5000]
"""

import argparse
import base64
import hashlib
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MANIFEST_RE = re.compile(r"^/v2/(?P<repo>.+)/manifests/(?P<ref>[^/]+)$")
BLOB_RE = re.compile(r"^/v2/(?P<repo>.+)/blobs/(?P<digest>[^/]+)$")
DEFAULT_TYPE = "application/vnd.docker.distribution.manifest.v2+json"
TOKEN = "preflight-test-token"
EXPECTED_BASIC = "Basic " + base64.b64encode(b"preflight:test").decode("ascii")


def make_handler(root, require_token=False):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            sys.stderr.write("registry: " + (fmt % args) + "\n")

        def _send(self, code, body=b"", ctype="application/json", extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Docker-Distribution-API-Version", "registry/2.0")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _error(self, code, err, message):
            body = json.dumps({"errors": [{"code": err, "message": message}]}).encode()
            self._send(code, body)

        def _challenge(self):
            realm = "http://127.0.0.1:{}/token".format(self.server.server_port)
            self._send(401, b"", extra={"WWW-Authenticate":
                       'Bearer realm="{}",service="test"'.format(realm)})

        def _token(self):
            if self.headers.get("Authorization") != EXPECTED_BASIC:
                return self._send(401, b"", extra={"WWW-Authenticate": 'Basic realm="test"'})
            return self._send(200, json.dumps({"token": TOKEN}).encode())

        def _handle(self):
            path = self.path.split("?", 1)[0]
            if path == "/token":
                return self._token()
            if path == "/healthz":
                return self._send(200, b"{}")
            if require_token and self.headers.get("Authorization") != "Bearer " + TOKEN:
                return self._challenge()
            if path in ("/v2/", "/v2"):
                return self._send(200, b"{}")
            match = MANIFEST_RE.match(path)
            blob = BLOB_RE.match(path)
            if blob:
                if self.command != "HEAD":
                    return self._error(405, "UNSUPPORTED", "blob GET is not supported")
                repo, digest = blob.group("repo"), blob.group("digest")
                if ".." in repo.split("/") or "/" in digest or digest.startswith("."):
                    return self._error(400, "NAME_INVALID", "bad name")
                marker = os.path.join(root, repo, "blobs", digest)
                if not os.path.isfile(marker):
                    return self._error(404, "BLOB_UNKNOWN", "blob unknown")
                return self._send(200, b"", ctype="application/octet-stream")
            if not match:
                return self._error(404, "NAME_UNKNOWN", "not served by test registry")
            repo, ref = match.group("repo"), match.group("ref")
            if ".." in repo.split("/") or "/" in ref or ref.startswith("."):
                return self._error(400, "NAME_INVALID", "bad name")
            file_path = os.path.join(root, repo, "manifests", ref)
            if not os.path.isfile(file_path):
                return self._error(404, "MANIFEST_UNKNOWN", "manifest unknown")
            with open(file_path, "rb") as stream:
                body = stream.read()
            try:
                ctype = json.loads(body).get("mediaType") or DEFAULT_TYPE
            except ValueError:
                ctype = DEFAULT_TYPE
            digest = "sha256:" + hashlib.sha256(body).hexdigest()
            return self._send(200, body, ctype, {"Docker-Content-Digest": digest})

        do_GET = _handle
        do_HEAD = _handle

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root")
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--require-token", action="store_true")
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port),
                                 make_handler(os.path.abspath(args.root), args.require_token))
    sys.stderr.write(f"registry: serving {args.root} on 127.0.0.1:{args.port}\n")
    server.serve_forever()


if __name__ == "__main__":
    main()
