"""OpenShift release payload mirror preflight.

This module inspects manifests only.  It never pulls image layers and uses only
read-only cluster commands.
"""

import argparse
from collections import Counter
import json
import os
import re
import subprocess  # skopeo execution only; oc uses ocrun
import sys
import tempfile

from . import yamlmini
from .checker import Result, check_images, _failure_type
from .mirrors import (Rule, load_rules, matching_rule, merge_rules, render_strict_registries_conf,
                      resolve, rules_to_idms_yaml, split_pullspec)
from .ocrun import read_mirror_resources, run as run_oc
from .report import exit_code as image_exit_code, result_dict


DEFAULT_TIMEOUT = 120


def parser():
    result = argparse.ArgumentParser(
        description="Verify an OpenShift target release and payload in strict mirrors")
    result.add_argument("--to-image", required=True, metavar="REF")
    result.add_argument("--to-version", metavar="VER")
    result.add_argument("--idms", action="append", default=[], metavar="FILE",
                        help="IDMS, ITMS, or ICSP file (repeatable)")
    result.add_argument("--from-cluster", action="store_true",
                        help="read mirror rules and status from the current cluster")
    result.add_argument("--authfile", metavar="FILE")
    result.add_argument("--check-blobs", action="store_true",
                        help="HEAD-check config and layer blobs without downloading them")
    result.add_argument("--ca-file", metavar="FILE",
                        help="additional CA bundle for blob checks")
    result.add_argument("--arch", default="amd64")
    result.add_argument("--insecure-host", action="append", default=[], metavar="HOST")
    result.add_argument("--workers", type=int, default=8, metavar="N")
    result.add_argument("--json", metavar="OUT")
    result.add_argument("--signatures-dir", metavar="DIR")
    result.add_argument("--release-info-json", metavar="FILE")
    result.add_argument("--oc", default="oc", metavar="PATH")
    result.add_argument("--skopeo", default="skopeo", metavar="PATH")
    result.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                        help=argparse.SUPPRESS)
    return result


def _run(command, timeout):
    try:
        completed = subprocess.run(command, check=False, text=True,  # skopeo
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,  # skopeo
                                   timeout=timeout)
    except subprocess.TimeoutExpired as exc:  # skopeo
        raise RuntimeError(f"command timed out after {timeout}s: {command[0]}") from exc
    except OSError as exc:
        raise RuntimeError(f"cannot run {command[0]}: {exc}") from exc
    if completed.returncode:
        detail = " ".join((completed.stderr or completed.stdout).strip().split())
        raise RuntimeError(f"{command[0]} exited {completed.returncode}: {detail}")
    return completed.stdout


def _oc_json(oc, arguments, timeout):
    output = run_oc(oc, arguments, timeout).stdout
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{oc} returned invalid JSON: {exc}") from exc


def _write_text(path, text):
    with open(path, "w", encoding="utf-8") as stream:
        stream.write(text)


def _load_cluster_rules(args, tempdir):
    value, warnings, readable = read_mirror_resources(args.oc, args.timeout)
    # Printed once here (stderr); the report keeps them only in its JSON "warnings" list.
    for warning in warnings:
        print("warning: " + warning, file=sys.stderr)
    if not readable and not args.idms:
        raise RuntimeError("cannot read mirror rules from the cluster (forbidden); pass the "
            "IDMS/ITMS files with --idms, or grant get/list on imagedigestmirrorsets, "
            "imagetagmirrorsets (config.openshift.io) and imagecontentsourcepolicies "
            "(operator.openshift.io)")
    path = os.path.join(tempdir, "cluster-mirror-rules.json")
    _write_text(path, json.dumps(value))
    return load_rules([path]), warnings


def _inspect_tag(tag_ref, rules, args):
    rule = matching_rule(tag_ref, rules)
    candidates = resolve(tag_ref, rules) if rule else [tag_ref]
    source_repo, _, _ = split_pullspec(tag_ref)
    last_error = None
    saw_missing = False
    for candidate in candidates:
        candidate_repo, _, _ = split_pullspec(candidate)
        if rule:
            remainder = source_repo[len(rule.source):]
            location = candidate_repo[:-len(remainder)] if remainder else candidate_repo
            prefix = rule.source
        else:
            prefix = source_repo
            location = candidate_repo
        insecure = location.split("/", 1)[0] in set(args.insecure_host)
        with tempfile.TemporaryDirectory(prefix="preflight-tag-") as tempdir:
            config_path = os.path.join(tempdir, "registries.conf")
            _write_text(config_path, render_strict_registries_conf(prefix, location, insecure))
            command = [args.skopeo, "--registries-conf", config_path, "inspect", "--no-tags",
                       "--format", "{{.Digest}}"]
            if args.authfile:
                command.extend(["--authfile", args.authfile])
            if insecure:
                command.append("--tls-verify=false")
            command.append("docker://" + tag_ref)
            try:
                digest = _run(command, args.timeout).strip()
            except RuntimeError as exc:
                last_error = str(exc)
                saw_missing = saw_missing or _failure_type(last_error) == "missing"
                continue
        if not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest):
            last_error = f"skopeo returned invalid digest {digest!r}"
            continue
        digest_repo = source_repo if rule else candidate_repo
        return digest_repo + "@" + digest.lower()
    kind = "not found" if saw_missing else "could not be inspected"
    raise RuntimeError(f"target tag {kind}: {last_error or 'no candidates'}")


def _target_digest_ref(image, rules, args):
    repository, suffix, kind = split_pullspec(image)
    if kind == "tag":
        return _inspect_tag(image, rules, args)
    if not re.fullmatch(r"@sha256:[0-9a-fA-F]{64}", suffix):
        raise ValueError("target release digest must use sha256")
    return repository + suffix.lower()


def _release_info(args, rules, target_ref, tempdir):
    if args.release_info_json:
        with open(args.release_info_json, encoding="utf-8") as stream:
            return json.load(stream)
    idms_path = os.path.join(tempdir, "preflight-generated-idms.yaml")
    _write_text(idms_path, rules_to_idms_yaml(rules))
    command = [args.oc, "adm", "release", "info", f"--idms-file={idms_path}",
               "--pullspecs", "-o", "json", target_ref]
    if args.authfile:
        command.extend(["-a", args.authfile])
    candidate_hosts = {ref.split("/", 1)[0] for ref in resolve(target_ref, rules)}
    if candidate_hosts & set(args.insecure_host):
        command.append("--insecure=true")
    output = run_oc(command[0], command[1:], args.timeout).stdout
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"oc release info returned invalid JSON: {exc}") from exc


def _release_fields(value):
    try:
        version = value["metadata"]["version"]
        tags = value["references"]["spec"]["tags"]
        images = [tag["from"]["name"] for tag in tags]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"release info is missing {exc}") from exc
    if not isinstance(version, str) or not all(isinstance(item, str) for item in images):
        raise ValueError("release info has invalid version or image references")
    return version, images


def _signature_in_documents(documents, digest):
    expected = re.compile(r"^sha256-" + re.escape(digest.split(":", 1)[1]) + r"-[0-9]+$")
    for document in documents:
        resources = document.get("items", []) if isinstance(document, dict) \
            and document.get("kind") == "List" else [document]
        for resource in resources:
            binary = resource.get("binaryData", {}) if isinstance(resource, dict) else {}
            if isinstance(binary, dict) and any(expected.match(key) for key in binary):
                return True
    return False


def _signature_from_dir(path, digest):
    documents = []
    for root, _, files in os.walk(path):
        for name in files:
            if not name.lower().endswith((".yaml", ".yml", ".json")):
                continue
            file_path = os.path.join(root, name)
            try:
                documents.extend(yamlmini.load(file_path))
            except (OSError, ValueError):
                continue
    return _signature_in_documents(documents, digest)


def _cluster_signature(args, digest):
    value = _oc_json(args.oc, ["get", "configmap", "-n", "openshift-config-managed",
        "-l", "release.openshift.io/verification-signatures", "-o", "json"], args.timeout)
    return _signature_in_documents([value], digest)


def _cluster_info(args):
    value = _oc_json(args.oc, ["get", "clusterversion", "version", "-o", "json"],
                     args.timeout)
    status = value.get("status", {})
    completed = next((item.get("version") for item in status.get("history", [])
                      if item.get("state") == "Completed"), None)
    desired = status.get("desired", {}).get("version")
    conditions = {}
    for name in ("Upgradeable", "Failing", "Progressing"):
        condition = next((item for item in status.get("conditions", [])
                          if item.get("type") == name), None)
        if condition is None and name == "Upgradeable":
            # The CVO only sets Upgradeable when something blocks upgrades; absence means none.
            conditions[name] = {"status": "True",
                                "message": "no Upgradeable condition (nothing blocking upgrades)"}
            continue
        condition = condition or {}
        lines = (condition.get("message") or "").splitlines()
        conditions[name] = {"status": condition.get("status", "Unknown"),
                            "message": lines[0] if lines else ""}
    return {"current_version": completed or desired, "desired_version": desired,
            "conditions": conditions,
            "warning": "cluster is progressing" if conditions["Progressing"]["status"] == "True" else None}


def _counts(results):
    counts = Counter(result.status for result in results)
    names = ["present", "missing"]
    if any(result.blobs_checked is not None or result.status == "blob-missing"
           for result in results):
        names.append("blob-missing")
    names.extend(("no-mirror-rule", "platform-missing", "error"))
    return {name: counts.get(name, 0) for name in names}


def _print_report(report):
    print(f"target version: {report['target_version']}")
    print(f"target digest: {report['target_digest']}")
    print(f"payload image count: {report['payload_image_count']}")
    print(" ".join(f"{key}={value}" for key, value in report["summary"].items()))
    for result in report["results"]:
        if result["status"] != "present":
            print(f"{result['status']} {result['image']}: {result.get('error') or ''}")
    print(f"signature {report['signature_status']}")
    cluster = report.get("cluster")
    if cluster:
        print(f"cluster current version: {cluster['current_version']}")
        print(f"cluster desired version: {cluster['desired_version']}")
        for name, condition in cluster["conditions"].items():
            detail = f" - {condition['message']}" if condition["message"] else ""
            print(f"{name}={condition['status']}{detail}")
        if cluster["warning"]:
            print("WARNING: " + cluster["warning"])


def _write_report(path, report):
    with open(path, "w", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, sort_keys=True)
        stream.write("\n")


def execute(args):
    if args.workers < 1 or args.timeout < 1:
        raise ValueError("--workers and --timeout must be positive")
    if not args.from_cluster and not args.idms:
        raise ValueError("one of --idms or --from-cluster is required")
    arch = "amd64" if args.arch == "x86_64" else args.arch
    with tempfile.TemporaryDirectory(prefix="ocp-preflight-") as tempdir:
        cluster_rules, warnings = _load_cluster_rules(args, tempdir) if args.from_cluster else ([], [])
        rules = merge_rules(cluster_rules, load_rules(args.idms))
        target_ref = _target_digest_ref(args.to_image, rules, args)
        target_repo, digest_suffix, _ = split_pullspec(target_ref)

        release_rules = rules
        if matching_rule(target_ref, rules) is None:
            release_rules = list(rules) + [Rule(target_repo, [target_repo], "digest")]
        release_results = check_images([target_ref], release_rules, authfile=args.authfile,
            arch=arch, workers=args.workers, insecure_hosts=args.insecure_host,
            timeout=args.timeout, skopeo=args.skopeo, check_blobs=args.check_blobs,
            ca_file=args.ca_file)

        info = _release_info(args, rules, target_ref, tempdir)
        version, payload_images = _release_fields(info)
        if args.to_version and args.to_version != version:
            raise ValueError(f"target version mismatch: expected {args.to_version}, release metadata says {version}")
        payload_results = check_images(payload_images, rules, authfile=args.authfile,
            arch=arch, workers=args.workers, insecure_hosts=args.insecure_host,
            timeout=args.timeout, skopeo=args.skopeo, check_blobs=args.check_blobs,
            ca_file=args.ca_file)
        results = release_results + payload_results

        digest = digest_suffix[1:]
        if args.signatures_dir:
            signature = "present" if _signature_from_dir(args.signatures_dir, digest) else "MISSING"
        elif args.from_cluster:
            signature = "present" if _cluster_signature(args, digest) else "MISSING"
        else:
            signature = "not checked"
        cluster = _cluster_info(args) if args.from_cluster else None
        report = {"target_version": version, "target_digest": digest,
                  "target_image": target_ref, "payload_image_count": len(payload_images),
                  "summary": _counts(results), "results": [result_dict(item) for item in results],
                  "signature_status": signature, "cluster": cluster, "warnings": warnings}
        _print_report(report)
        if args.json:
            _write_report(args.json, report)
        if signature == "MISSING":
            return 1
        return image_exit_code(results)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        return execute(args)
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
