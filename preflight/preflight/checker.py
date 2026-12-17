"""Concurrent, layer-free checking of images through strict mirror remaps."""

import concurrent.futures
import json
import os
import subprocess
import tempfile
import re
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Sequence, Tuple

from .mirrors import Rule, matching_rule, render_strict_registries_conf, resolve, split_pullspec
from .registry_http import BlobCheck, RegistryClient


@dataclass
class Result:
    image: str
    status: str
    mirror: Optional[str] = None
    error: Optional[str] = None
    blobs_checked: Optional[int] = None
    missing_blobs: List[str] = field(default_factory=list)


@dataclass
class _CheckedImage:
    result: Result
    host: Optional[str] = None
    repository: Optional[str] = None
    digests: Tuple[str, ...] = ()


def check_images(pullspecs: Iterable[str], rules: Sequence[Rule], authfile=None,
                 arch="amd64", os_="linux", workers=8, insecure_hosts=(),
                 timeout=60, skopeo="skopeo", check_blobs=False,
                 ca_file=None) -> List[Result]:
    """Check unique images concurrently, preserving first-seen input order."""
    images = list(dict.fromkeys(pullspecs))
    insecure = set(insecure_hosts)

    def check(image):
        return _check_one(image, rules, authfile, arch, os_, insecure, timeout, skopeo,
                          keep_manifest=check_blobs)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        checked = list(executor.map(check, images))
    if not check_blobs:
        return checked
    return _check_blobs(checked, authfile, insecure, ca_file, timeout, workers)


def _check_one(image, rules, authfile, arch, os_, insecure_hosts, timeout, skopeo,
               keep_manifest=False):
    try:
        rule = matching_rule(image, rules)
        candidates = resolve(image, rules)
    except ValueError as exc:
        return Result(image, "error", error=str(exc))
    if rule is None or not candidates:
        return Result(image, "no-mirror-rule", error="no applicable mirror rule")

    source_repo, _, _ = split_pullspec(image)
    remainder = source_repo[len(rule.source):]
    last_error = None
    saw_missing = False
    child_error = None
    platform_error = None
    for candidate in candidates:
        candidate_repo, _, _ = split_pullspec(candidate)
        mirror_location = candidate_repo[:-len(remainder)] if remainder else candidate_repo
        host = mirror_location.split("/", 1)[0]
        is_insecure = host in insecure_hosts
        config = render_strict_registries_conf(rule.source, mirror_location, is_insecure)
        with tempfile.TemporaryDirectory(prefix="preflight-") as tempdir:
            config_path = os.path.join(tempdir, "registries.conf")
            with open(config_path, "w", encoding="utf-8") as stream:
                stream.write(config)
            completed, error = _inspect(skopeo, config_path, image, authfile,
                                        is_insecure, timeout)
            if completed is None:
                last_error = error
                saw_missing = saw_missing or _failure_type(error) == "missing"
                continue
            try:
                manifest = json.loads(completed.stdout)
            except (json.JSONDecodeError, TypeError) as exc:
                last_error = f"skopeo returned invalid manifest JSON: {exc}"
                continue

            platform_manifest = manifest
            if _is_manifest_list(manifest):
                child = _platform_digest(manifest, arch, os_)
                if child is None:
                    platform_error = f"no {os_}/{arch} child manifest"
                    continue
                child_source = source_repo + "@" + child
                child_result, inspect_error = _inspect(
                    skopeo, config_path, child_source, authfile, is_insecure, timeout)
                if child_result is None:
                    child_error = f"child {child} missing: {inspect_error}"
                    last_error = child_error
                    saw_missing = saw_missing or _failure_type(inspect_error) == "missing"
                    continue
                if keep_manifest:
                    try:
                        platform_manifest = json.loads(child_result.stdout)
                    except (json.JSONDecodeError, TypeError) as exc:
                        last_error = f"skopeo returned invalid child manifest JSON: {exc}"
                        continue
            result = Result(image, "present", candidate)
            if not keep_manifest:
                return result
            repository = candidate_repo.split("/", 1)[1] if "/" in candidate_repo else ""
            return _CheckedImage(result, host, repository,
                                 tuple(_manifest_blob_digests(platform_manifest)))

    if platform_error and child_error is None:
        return Result(image, "platform-missing", error=platform_error)
    status = "missing" if saw_missing else "error"
    detail = last_error or child_error or platform_error or "image inspection failed"
    if child_error and child_error != detail:
        detail += f"; earlier {child_error}"
    return Result(image, status, error=detail)


def _manifest_blob_digests(manifest):
    """Return config and distributable layer digests in manifest order."""
    digests = []
    config = manifest.get("config", {}) if isinstance(manifest, dict) else {}
    if isinstance(config, dict) and isinstance(config.get("digest"), str):
        digests.append(config["digest"])
    for layer in manifest.get("layers", []) if isinstance(manifest, dict) else []:
        if not isinstance(layer, dict) or not isinstance(layer.get("digest"), str):
            continue
        media_type = str(layer.get("mediaType", "")).lower()
        if "foreign" in media_type or "nondistributable" in media_type or "urls" in layer:
            continue
        digests.append(layer["digest"])
    return list(dict.fromkeys(digests))


def _check_blobs(checked, authfile, insecure_hosts, ca_file, timeout, workers):
    """Deduplicate blob HEADs globally, then project their results onto images."""
    details = [item for item in checked if isinstance(item, _CheckedImage)]
    keys = list(dict.fromkeys(
        (item.host, item.repository, digest)
        for item in details for digest in item.digests))
    client = RegistryClient(authfile=authfile, insecure_hosts=insecure_hosts,
                            ca_file=ca_file, timeout=timeout)

    def check(key):
        try:
            return client.check_blob(*key)
        except Exception:
            return BlobCheck("error", "unexpected registry blob check failure")

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        outcomes = dict(zip(keys, executor.map(check, keys)))

    results = []
    for item in checked:
        if not isinstance(item, _CheckedImage):
            item.blobs_checked = 0
            results.append(item)
            continue
        result = item.result
        result.blobs_checked = len(item.digests)
        missing = []
        errors = []
        for digest in item.digests:
            outcome = outcomes[(item.host, item.repository, digest)]
            if outcome.status == "missing":
                missing.append(digest)
            elif outcome.status == "error":
                errors.append((digest, outcome.error))
        result.missing_blobs = missing
        if missing:
            result.status = "blob-missing"
            result.error = "missing blob {} ({} missing)".format(missing[0], len(missing))
        elif errors:
            result.status = "error"
            result.error = "blob {}: {}".format(errors[0][0], errors[0][1])
        results.append(result)
    return results


def _failure_type(message):
    """Classify only definite registry absence responses as missing."""
    text = (message or "").lower()
    missing_patterns = (r"manifest unknown", r"name unknown", r"not found", r"\b404\b")
    return "missing" if any(re.search(pattern, text) for pattern in missing_patterns) else "error"


def _inspect(skopeo, config_path, pullspec, authfile, insecure, timeout):
    executable = [skopeo] if isinstance(skopeo, str) else list(skopeo)
    command = executable + ["--registries-conf", config_path, "inspect", "--no-tags", "--raw"]
    if authfile:
        command.extend(["--authfile", authfile])
    if insecure:
        command.append("--tls-verify=false")
    command.append("docker://" + pullspec)
    try:
        completed = subprocess.run(command, check=False, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"skopeo timed out after {timeout}s"
    except OSError as exc:
        return None, _one_line(str(exc))
    if completed.returncode:
        return None, _one_line(completed.stderr or completed.stdout or
                               f"skopeo exited {completed.returncode}")
    return completed, None


def _one_line(message):
    return " ".join(message.strip().split())


def _is_manifest_list(manifest):
    media_type = manifest.get("mediaType", "") if isinstance(manifest, dict) else ""
    return media_type in (
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.index.v1+json",
    ) or (isinstance(manifest, dict) and isinstance(manifest.get("manifests"), list))


def _platform_digest(manifest, arch, os_):
    for child in manifest.get("manifests", []):
        platform = child.get("platform", {})
        if platform.get("architecture") == arch and platform.get("os") == os_:
            return child.get("digest")
    return None
