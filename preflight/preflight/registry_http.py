"""Small, credential-safe OCI registry HTTP client for blob existence checks.

Bearer credentials are sent to HTTPS token realms, or to HTTP token realms only
when the realm host is explicitly configured as insecure. Other token realm
schemes are rejected; the realm host may differ from the registry host.
"""

import base64
import http.client
import json
import re
import socket
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request


_DIGEST_RE = re.compile(r"^[a-z0-9]+(?:[.+_-][a-z0-9]+)*:[a-zA-Z0-9=_-]+$")
_REPOSITORY_COMPONENT_RE = re.compile(
    r"^[a-z0-9]+(?:(?:[._]|__|[-]*)[a-z0-9]+)*$")


class BlobCheck:
    """Result of one registry blob HEAD request."""

    def __init__(self, status, error=None):
        self.status = status
        self.error = error


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def parse_challenge(value):
    """Return an auth scheme and parameters, preserving commas in quotes."""
    scheme, separator, parameters = (value or "").partition(" ")
    if not separator:
        return scheme.lower(), {}
    try:
        parsed = urllib.request.parse_keqv_list(
            urllib.request.parse_http_list(parameters))
    except (TypeError, ValueError):
        return scheme.lower(), {}
    return scheme.lower(), {str(key).lower(): value for key, value in parsed.items()}


def load_credentials(path, host):
    """Load Basic credentials for host without including them in any error."""
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as stream:
            value = json.load(stream)
        auths = value.get("auths", {}) if isinstance(value, dict) else {}
        if not isinstance(auths, dict):
            auths = {}
    except (OSError, ValueError, AttributeError) as exc:
        raise ValueError("could not read registry authfile") from exc
    candidates = (host, "https://" + host, "http://" + host)
    entry = next((auths.get(key) for key in candidates if isinstance(auths.get(key), dict)), None)
    if entry is None:
        return None
    username = entry.get("username")
    password = entry.get("password")
    if isinstance(username, str) and isinstance(password, str):
        return username, password
    encoded = entry.get("auth")
    if not isinstance(encoded, str):
        return None
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
        username, password = decoded.split(":", 1)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("invalid registry authfile entry") from exc
    return username, password


class RegistryClient:
    """Check OCI blobs with HEAD, Bearer/Basic auth, and no redirects."""

    def __init__(self, authfile=None, insecure_hosts=(), ca_file=None, timeout=60):
        self.authfile = authfile
        self.insecure_hosts = set(insecure_hosts)
        self.timeout = timeout
        self._tokens = {}
        self._token_lock = threading.Lock()
        self._token_key_locks = {}
        self._secure_context = ssl.create_default_context()
        if ca_file:
            self._secure_context.load_verify_locations(cafile=ca_file)
        self._insecure_context = ssl._create_unverified_context()

    def check_blob(self, host, repository, digest):
        components = repository.split("/")
        if (not _DIGEST_RE.fullmatch(digest)
                or any(not _REPOSITORY_COMPONENT_RE.fullmatch(component)
                       for component in components)):
            return BlobCheck("error", "invalid repository or digest")
        path = "/v2/{}/blobs/{}".format(
            urllib.parse.quote(repository, safe="/"), urllib.parse.quote(digest, safe=":"))
        insecure = host in self.insecure_hosts
        schemes = ("https", "http") if insecure else ("https",)
        for index, scheme in enumerate(schemes):
            url = "{}://{}{}".format(scheme, host, path)
            result, tls_failed = self._authenticated_head(url, host, repository, insecure)
            if tls_failed and index + 1 < len(schemes):
                continue
            return result
        return BlobCheck("error", "TLS handshake failed")

    def _authenticated_head(self, url, host, repository, insecure):
        token_key = (host, repository)
        with self._token_lock:
            token = self._tokens.get(token_key)
        sent_token = token
        headers = {"Authorization": "Bearer " + token} if token else {}
        response, tls_failed = self._request(url, "HEAD", headers, insecure)
        if tls_failed or response.status != "auth":
            return response, tls_failed

        scheme, params = parse_challenge(response.challenge)
        if scheme == "bearer":
            with self._token_key_lock(token_key):
                with self._token_lock:
                    if (sent_token is not None
                            and self._tokens.get(token_key) == sent_token):
                        del self._tokens[token_key]
                    token = self._tokens.get(token_key)
                if token is None:
                    token, error = self._bearer_token(host, repository, params, insecure)
                    if error:
                        return BlobCheck("error", error), False
                    with self._token_lock:
                        self._tokens[token_key] = token
            response, tls_failed = self._request(
                url, "HEAD", {"Authorization": "Bearer " + token}, insecure)
        elif scheme == "basic":
            try:
                credentials = load_credentials(self.authfile, host)
            except ValueError as exc:
                return BlobCheck("error", str(exc)), False
            if credentials is None:
                return BlobCheck("error", "registry requires Basic credentials"), False
            response, tls_failed = self._request(
                url, "HEAD", {"Authorization": self._basic_header(credentials)}, insecure)
        else:
            return BlobCheck("error", "unsupported registry authentication challenge"), False
        if response.status == "auth":
            return BlobCheck("error", "registry authentication failed (HTTP 401/403)"), False
        return response, tls_failed

    def _token_key_lock(self, token_key):
        """Return a stable per-registry/repository lock without network I/O."""
        with self._token_lock:
            return self._token_key_locks.setdefault(token_key, threading.Lock())

    def _bearer_token(self, host, repository, params, insecure):
        realm = params.get("realm")
        if not realm:
            return None, "Bearer challenge has no realm"
        try:
            parsed = urllib.parse.urlsplit(realm)
            realm_host = parsed.netloc
        except ValueError:
            return None, "registry request rejected: invalid URL or header"
        if parsed.scheme not in ("http", "https"):
            return None, "unsupported Bearer token realm scheme"
        if parsed.scheme == "http" and realm_host not in self.insecure_hosts:
            return None, "refusing to send registry credentials to non-HTTPS token realm"
        query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if params.get("service"):
            query.append(("service", params["service"]))
        query.append(("scope", "repository:{}:pull".format(repository)))
        url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path,
                                     urllib.parse.urlencode(query), parsed.fragment))
        headers = {}
        try:
            credentials = load_credentials(self.authfile, host)
        except ValueError as exc:
            return None, str(exc)
        if credentials is not None:
            headers["Authorization"] = self._basic_header(credentials)
        response, _ = self._request(
            url, "GET", headers, realm_host in self.insecure_hosts,
            token_request=True)
        if response.status != "response":
            return None, response.error or "token request failed"
        try:
            value = json.loads(response.body.decode("utf-8"))
            token = value.get("token") or value.get("access_token")
        except (ValueError, UnicodeError, AttributeError):
            token = None
        if not isinstance(token, str) or not token:
            return None, "token service returned no token"
        if any(ord(character) < 0x21 or ord(character) > 0x7e
               for character in token):
            return None, "token service returned an invalid token"
        return token, None

    @staticmethod
    def _basic_header(credentials):
        raw = (credentials[0] + ":" + credentials[1]).encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")

    def _request(self, url, method, headers, insecure, token_request=False):
        try:
            context = self._insecure_context if insecure else self._secure_context
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler(),
                urllib.request.HTTPSHandler(context=context), _NoRedirect())
            request = urllib.request.Request(url, method=method, headers=headers)
            with opener.open(request, timeout=self.timeout) as response:
                body = response.read() if token_request else b""
                if token_request:
                    return _Response("response", body=body), False
                return BlobCheck("present"), False
        except urllib.error.HTTPError as exc:
            try:
                if not token_request and 300 <= exc.code < 400:
                    return BlobCheck("present"), False
                if not token_request and exc.code == 404:
                    return BlobCheck("missing"), False
                if exc.code in (401, 403):
                    challenge = exc.headers.get("WWW-Authenticate", "") if exc.headers else ""
                    return _Response("auth", challenge=challenge), False
                prefix = "token request " if token_request else "registry request "
                return BlobCheck("error", "{}HTTP {}".format(prefix, exc.code)), False
            finally:
                exc.close()
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            tls_failed = _is_tls_error(exc)
            return BlobCheck("error", _network_error(exc)), tls_failed
        except (http.client.HTTPException, ValueError):
            return BlobCheck(
                "error", "registry request rejected: invalid URL or header"), False
        except Exception:
            return BlobCheck("error", "registry request failed"), False


class _Response:
    def __init__(self, status, body=b"", challenge="", error=None):
        self.status = status
        self.body = body
        self.challenge = challenge
        self.error = error


def _is_tls_error(exc):
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return isinstance(reason, ssl.SSLError)


def _network_error(exc):
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return "registry request timed out"
    if isinstance(reason, ssl.SSLError):
        return "registry TLS handshake failed"
    if isinstance(reason, socket.gaierror):
        return "registry DNS lookup failed"
    if isinstance(reason, (ConnectionError, OSError)):
        return "registry connection failed"
    return "registry network request failed"
