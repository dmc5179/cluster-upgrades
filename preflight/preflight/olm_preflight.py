"""CLI for classic OLM operator-upgrade image preflight."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import sys
import tempfile

from .checker import check_images
from .mirrors import Rule, load_rules, matching_rule, merge_rules, split_pullspec
from .olm_catalog import extract_package, load_fbc, parse_catalog
from .olm_graph import Path as GraphPath, PathError, between, resolve_path, upgrades_from
from .olm_images import collect_images
from .olm_semver import Version, matches
from .ocrun import read_mirror_resources, run as run_oc
from .report import exit_code, summary


TIMEOUT = 120


def parser():
    result = argparse.ArgumentParser(description="Preflight images for a classic OLM upgrade")
    result.add_argument("--catalog-image", metavar="REF")
    result.add_argument("--catalog-file", metavar="PATH")
    result.add_argument("--package")
    result.add_argument("--channel")
    start = result.add_mutually_exclusive_group()
    start.add_argument("--from-version")
    start.add_argument("--from-csv")
    target = result.add_mutually_exclusive_group()
    target.add_argument("--to-version")
    target.add_argument("--to-csv")
    result.add_argument("--all-between", action="store_true")
    result.add_argument("--ignore-installplan", action="store_true",
                        help="ignore a pending manual InstallPlan when selecting the image path")
    result.add_argument("--idms", action="append", default=[], metavar="FILE")
    result.add_argument("--authfile")
    result.add_argument("--check-blobs", action="store_true",
                        help="HEAD-check config and layer blobs without downloading them")
    result.add_argument("--ca-file", metavar="FILE",
                        help="additional CA bundle for blob checks")
    result.add_argument("--arch", default="amd64")
    result.add_argument("--insecure-host", action="append", default=[], metavar="HOST")
    result.add_argument("--workers", type=int, default=8)
    result.add_argument("--json", metavar="OUT")
    result.add_argument("--no-check", action="store_true")
    result.add_argument("--dependency-version", action="append", default=[], metavar="PKG=VERSION")
    result.add_argument("--check-dependency-upgrades", action="store_true")
    result.add_argument("--from-cluster", action="store_true")
    result.add_argument("--all-subscriptions", action="store_true",
                        help="survey every Subscription using batched cluster reads")
    result.add_argument("--catalog-dir", metavar="DIR",
                        help="pre-extracted catalog root containing PACKAGE/ subdirectories")
    result.add_argument("--subscription")
    result.add_argument("--namespace")
    result.add_argument("--oc", default="oc")
    result.add_argument("--opm", default="opm")
    result.add_argument("--skopeo", default="skopeo")
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        return _main(args)
    except (ValueError, RuntimeError, PathError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _main(args):
    cluster = None
    temporary_rule_file = None
    if args.arch == "x86_64":
        args.arch = "amd64"
    if args.all_subscriptions:
        if not args.from_cluster:
            raise ValueError("--all-subscriptions requires --from-cluster")
        return _survey(args)
    if args.from_cluster:
        if not args.subscription or not args.namespace:
            raise ValueError("--from-cluster requires --subscription and --namespace")
        cluster = _cluster_inputs(args.oc, args.subscription, args.namespace, args.idms)
        args.package = args.package or cluster["package"]
        args.channel = args.channel or cluster["channel"]
        args.catalog_image = args.catalog_image or cluster["catalog_image"]
        if not args.from_version and not args.from_csv:
            args.from_csv = cluster["installed_csv"]
        temporary_rule_file = _write_cluster_rules(cluster["mirror_resources"])
        args.idms.insert(0, temporary_rule_file)
    if not args.package:
        raise ValueError("--package is required (or use --from-cluster)")
    if not (args.catalog_file or args.catalog_image):
        raise ValueError("one of --catalog-file or --catalog-image is required")
    if not (args.from_version or args.from_csv):
        raise ValueError("one of --from-version or --from-csv is required")

    try:
        if args.catalog_file:
            objects = load_fbc(args.catalog_file, opm=args.opm)
        else:
            with tempfile.TemporaryDirectory(prefix="olm-catalog-") as workdir:
                objects = extract_package(args.catalog_image, args.package, workdir,
                                          authfile=args.authfile, idms_file=args.idms,
                                          arch=args.arch,
                                          insecure=_image_host(args.catalog_image) in args.insecure_host,
                                          oc=args.oc, opm=args.opm)
        catalog = parse_catalog(objects)
        package = catalog.packages.get(args.package)
        if not package:
            raise ValueError(f"package not found in catalog: {args.package}")
        channel_name = args.channel or package.default_channel
        channel = catalog.channels.get((args.package, channel_name))
        if not channel:
            raise ValueError(f"channel not found for {args.package}: {channel_name}")
        start = args.from_csv or args.from_version
        target = args.to_csv or args.to_version
        resolver = between if args.all_between else resolve_path
        catalog_resolved = resolver(channel, catalog.bundles, start, target)
        comparison, comparison_reason, resolved, path_reason = _select_cluster_path(
            channel, catalog.bundles, start, cluster, catalog_resolved, target,
            resolver, args.ignore_installplan)
        images = collect_images(resolved.bundles, args.catalog_image)
        installed = _dependency_versions(args.dependency_version)
        if cluster:
            installed.update(cluster["dependency_versions"])
        dependencies = _dependency_status(images.required_packages, installed)

        if args.check_dependency_upgrades:
            _add_dependency_upgrades(args, catalog, objects, dependencies, images)

        rules = merge_rules(load_rules(args.idms)) if args.idms else []
        # A CatalogSource may already name its mirror. An identity strict remap checks that exact
        # registry without adding source fallback; source refs with ITMS retain their matching rule.
        if args.catalog_image and matching_rule(args.catalog_image, rules) is None:
            repository, _, reference_type = split_pullspec(args.catalog_image)
            rules.append(Rule(repository, [repository], reference_type))
        results = [] if args.no_check else check_images(
            images.images, rules, authfile=args.authfile, arch=args.arch,
            workers=args.workers, insecure_hosts=args.insecure_host, timeout=TIMEOUT,
            skopeo=args.skopeo, check_blobs=args.check_blobs, ca_file=args.ca_file)
        payload = _payload(args, channel_name, start, target, resolved, images,
                           dependencies, results, cluster, comparison,
                           comparison_reason, path_reason)
        _print(payload)
        if args.json:
            with open(args.json, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, indent=2, sort_keys=True)
                stream.write("\n")
        return 0 if args.no_check else exit_code(results)
    finally:
        if temporary_rule_file:
            os.unlink(temporary_rule_file)


def _dependency_versions(values):
    result = {}
    for value in values:
        if "=" not in value:
            raise ValueError(f"dependency version must be PKG=VERSION: {value}")
        package, version = value.split("=", 1)
        result[package] = version
    return result


def _dependency_status(requirements, installed):
    statuses = []
    for requirement in requirements:
        version = installed.get(requirement["package"])
        state = "unknown" if version is None else (
            "satisfied" if matches(version, requirement["range"]) else "unsatisfied")
        statuses.append({**requirement, "installed_version": version, "status": state})
    return statuses


def _add_dependency_upgrades(args, catalog, objects, dependencies, images):
    for dependency in dependencies:
        if dependency["status"] != "unsatisfied":
            continue
        name = dependency["package"]
        if name not in catalog.packages and args.catalog_image:
            with tempfile.TemporaryDirectory(prefix="olm-dependency-") as workdir:
                extra = extract_package(args.catalog_image, name, workdir, args.authfile,
                                        args.idms, args.arch,
                                        _image_host(args.catalog_image) in args.insecure_host,
                                        args.oc, args.opm)
            objects.extend(extra)
            catalog = parse_catalog(objects)
        package = catalog.packages.get(name)
        if not package:
            dependency["upgrade"] = "package not found in catalog"
            continue
        channel = catalog.channels.get((name, package.default_channel))
        if not channel:
            dependency["upgrade"] = "default channel not found"
            continue
        path = resolve_path(channel, catalog.bundles, dependency["installed_version"])
        additions = collect_images(path.bundles)
        for image in additions.images:
            if image not in images.hops_by_image:
                images.images.append(image)
                images.hops_by_image[image] = []
            images.hops_by_image[image].extend(
                hop for hop in additions.hops_by_image[image]
                if hop not in images.hops_by_image[image])
        dependency["upgrade"] = [bundle.name for bundle in path.bundles]


def _run_oc(oc, arguments):
    return json.loads(run_oc(oc, arguments, TIMEOUT).stdout)


def _pending_target(pending, installed, bundles):
    """Return the newest non-installed CSV named by a pending InstallPlan."""
    candidates = [name for name in pending if name != installed]
    return _newest_csv(candidates, bundles)


def _legal_upgrade(channel, bundles, installed, candidate):
    entries = {entry.name: entry for entry in channel.entries}
    old = entries.get(installed)
    new = entries.get(candidate)
    return bool(old and new and upgrades_from(new, old, bundles))


def _select_cluster_path(channel, bundles, installed, cluster, catalog_path,
                         requested_target, resolver, ignore_installplan):
    """Classify cluster state and put a legal pending manual plan first."""
    if not cluster:
        return None, None, catalog_path, "catalog-resolved path"
    catalog_hops = [bundle.name for bundle in catalog_path.bundles]
    catalog_next = catalog_hops[0] if catalog_hops else None
    pending = cluster.get("pending_installplan", [])
    pending_target = _pending_target(pending, installed, bundles)
    current = cluster.get("current_csv")
    comparison = "UNKNOWN"
    reason = "no comparable Subscription state"

    if pending_target:
        legal = _legal_upgrade(channel, bundles, installed, pending_target)
        if pending_target == catalog_next:
            comparison, reason = "MATCH", "pending InstallPlan matches catalog next hop"
        elif legal:
            comparison = "STALE-INSTALLPLAN"
            reason = (f"pending InstallPlan targets {pending_target}; catalog now offers newer "
                      f"{catalog_next}; approving the InstallPlan installs {pending_target}")
        else:
            comparison = "MISMATCH"
            reason = f"pending InstallPlan target {pending_target} is not a legal upgrade in the channel"

        if legal and not ignore_installplan:
            continuation = resolver(channel, bundles, pending_target, requested_target)
            warnings = list(dict.fromkeys(catalog_path.warnings + continuation.warnings))
            chosen = GraphPath([bundles[pending_target]] + continuation.bundles,
                               continuation.head, warnings)
            return comparison, reason, chosen, (
                f"pending manual InstallPlan target {pending_target} first, then catalog-resolved path")
        if ignore_installplan:
            return comparison, reason, catalog_path, "catalog-resolved path (--ignore-installplan)"
        return comparison, reason, catalog_path, "catalog-resolved path; pending target is not legal"

    if current and current != installed:
        legal = _legal_upgrade(channel, bundles, installed, current)
        if current == catalog_next:
            comparison, reason = "MATCH", "Subscription currentCSV matches catalog next hop"
        elif legal:
            comparison = "STALE-CURRENTCSV"
            reason = (f"Subscription currentCSV is {current}; catalog now offers newer "
                      f"{catalog_next}; OLM is already targeting {current}")
        else:
            comparison, reason = ("MISMATCH",
                f"Subscription currentCSV {current} is not a legal upgrade in the channel")
    elif not catalog_hops:
        comparison, reason = "MATCH", "up-to-date"
    else:
        comparison = "MISMATCH"
        reason = "Subscription appears up-to-date but catalog predicts a path"
    return comparison, reason, catalog_path, "catalog-resolved path"


def _survey(args):
    """Survey all classic OLM Subscriptions using one batch read per resource."""
    scope = ["-n", args.namespace] if args.namespace else ["-A"]
    subscriptions = _run_oc(args.oc, ["get", "subscriptions.operators.coreos.com"]
                            + scope + ["-o", "json"])
    sources = _run_oc(args.oc, ["get", "catalogsources", "-A", "-o", "json"])
    plans = _run_oc(args.oc, ["get", "installplans", "-A", "-o", "json"])
    csvs = _run_oc(args.oc, ["get", "csv", "-A", "-o", "json"])
    source_by_key = {_object_key(item): item for item in sources.get("items", [])}
    plan_by_key = {_object_key(item): item for item in plans.get("items", [])}
    # Keep the batch read visible in the report even though graph prediction uses catalog data.
    csv_count = len(csvs.get("items", []))

    cluster_rules = []
    cluster_resources = None
    mirror_warnings = []
    if not args.no_check:
        cluster_resources, mirror_warnings, readable = read_mirror_resources(args.oc, TIMEOUT)
        for warning in mirror_warnings:
            print("warning: " + warning, file=sys.stderr)
        if not readable and not args.idms:
            raise RuntimeError("cannot read mirror rules from the cluster (forbidden); pass the "
                "IDMS/ITMS files with --idms, or grant get/list on imagedigestmirrorsets, "
                "imagetagmirrorsets (config.openshift.io) and imagecontentsourcepolicies "
                "(operator.openshift.io)")
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json") as stream:
            json.dump(cluster_resources, stream)
            stream.flush()
            cluster_rules = load_rules([stream.name])
    rules = merge_rules(cluster_rules, load_rules(args.idms))

    rows = []
    image_error = image_gap = False
    cache = {}
    with tempfile.TemporaryDirectory(prefix="olm-survey-") as workdir:
        catalog_idms = list(args.idms)
        if cluster_resources is not None:
            cluster_path = os.path.join(workdir, "cluster-mirror-rules.json")
            with open(cluster_path, "w", encoding="utf-8") as stream:
                json.dump(cluster_resources, stream)
            catalog_idms.insert(0, cluster_path)
        for subscription in subscriptions.get("items", []):
            row, results = _survey_subscription(args, subscription, source_by_key,
                                                plan_by_key, rules, cache, workdir,
                                                catalog_idms)
            rows.append(row)
            image_error = image_error or any(item.status == "error" for item in results)
            image_gap = image_gap or any(item.status in
                ("missing", "blob-missing", "no-mirror-rule", "platform-missing")
                for item in results)

    counts = Counter(row["comparison"] for row in rows)
    report = {"mode": "all-subscriptions", "subscriptions": rows,
              "summary": {name: counts.get(name, 0) for name in
                          ("MATCH", "STALE-INSTALLPLAN", "STALE-CURRENTCSV",
                           "MISMATCH", "UNKNOWN")},
              "subscription_count": len(rows), "csv_count": csv_count,
              "warnings": mirror_warnings}
    _print_survey(report)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2, sort_keys=True)
            stream.write("\n")
    if image_error:
        return 2
    if image_gap or counts["MISMATCH"]:
        return 1
    return 0


def _survey_subscription(args, subscription, source_by_key, plan_by_key, rules,
                         cache, workdir, catalog_idms):
    metadata = subscription.get("metadata", {})
    spec, status = subscription.get("spec", {}), subscription.get("status", {})
    namespace, name = metadata.get("namespace"), metadata.get("name")
    package_name, channel_name = spec.get("name"), spec.get("channel")
    installed = status.get("installedCSV")
    current = status.get("currentCSV")
    source_namespace = spec.get("sourceNamespace", "openshift-marketplace")
    source = source_by_key.get((source_namespace, spec.get("source")))
    catalog_image = source.get("spec", {}).get("image") if source else None
    pending = []
    reference = status.get("installPlanRef") or {}
    plan = plan_by_key.get((namespace, reference.get("name")))
    if plan and plan.get("spec", {}).get("approved") is False:
        pending = list(plan.get("spec", {}).get("clusterServiceVersionNames", []))
    row = {"namespace": namespace, "subscription": name, "package": package_name,
           "channel": channel_name, "source": spec.get("source"),
           "source_namespace": source_namespace, "catalog_image": catalog_image,
           "installedCSV": installed, "currentCSV": current,
           "pending_installplan_csvs": pending, "predicted_next_hop": None,
           "predicted_path": [], "channel_head": None, "comparison": "UNKNOWN",
           "reason": None, "images": [], "image_summary": {}}
    if not installed:
        row["reason"] = "installedCSV missing"
        return row, []
    if not catalog_image:
        row["reason"] = "referenced CatalogSource missing or has no image"
        return row, []
    try:
        objects = _survey_catalog(args, catalog_image, package_name, cache, workdir,
                                  catalog_idms)
        catalog = parse_catalog(objects)
        package = catalog.packages.get(package_name)
        if not package:
            row["reason"] = "package not in catalog"
            return row, []
        selected_channel = channel_name or package.default_channel
        channel = catalog.channels.get((package_name, selected_channel))
        if not channel:
            row["reason"] = f"channel not in catalog: {selected_channel}"
            return row, []
        predicted = resolve_path(channel, catalog.bundles, installed)
    except (OSError, ValueError, RuntimeError, PathError, json.JSONDecodeError) as exc:
        row["reason"] = f"catalog/path prediction failed: {exc}"
        return row, []

    catalog_path_names = [bundle.name for bundle in predicted.bundles]
    row.update({"channel": selected_channel, "channel_head": predicted.head.name,
                "predicted_path": catalog_path_names,
                "predicted_next_hop": catalog_path_names[0] if catalog_path_names else None})
    cluster = {"installed_csv": installed, "current_csv": current,
               "pending_installplan": pending}
    comparison, reason, check_path, path_reason = _select_cluster_path(
        channel, catalog.bundles, installed, cluster, predicted, None,
        resolve_path, args.ignore_installplan)
    row.update({"comparison": comparison, "reason": reason,
                "check_path": [bundle.name for bundle in check_path.bundles],
                "path_reason": path_reason})
    target_csv = _pending_target(pending, installed, catalog.bundles)
    if target_csv:
        row["expected_next_hop"] = target_csv
    elif current and current != installed:
        row["expected_next_hop"] = current

    results = []
    if not args.no_check:
        images = collect_images(check_path.bundles, catalog_image)
        check_rules = list(rules)
        if matching_rule(catalog_image, check_rules) is None:
            repository, _, reference_type = split_pullspec(catalog_image)
            check_rules.append(Rule(repository, [repository], reference_type))
        results = check_images(images.images, check_rules, authfile=args.authfile,
            arch=args.arch, workers=args.workers, insecure_hosts=args.insecure_host,
            timeout=TIMEOUT, skopeo=args.skopeo, check_blobs=args.check_blobs,
            ca_file=args.ca_file)
        row["images"] = [{"image": item.image, "status": item.status,
                          "mirror": item.mirror, "error": item.error} for item in results]
        row["image_summary"] = summary(results)
    return row, results


def _survey_catalog(args, catalog_image, package, cache, workdir, catalog_idms):
    key = (catalog_image, package)
    if key in cache:
        cached = cache[key]
        if isinstance(cached, Exception):
            raise RuntimeError(f"cached catalog extraction failure: {cached}") from cached
        return cached
    try:
        if args.catalog_dir:
            objects = load_fbc(Path(args.catalog_dir) / package, opm=args.opm)
        else:
            package_workdir = tempfile.mkdtemp(prefix="package-", dir=workdir)
            objects = extract_package(catalog_image, package, package_workdir,
                authfile=args.authfile, idms_file=catalog_idms, arch=args.arch,
                insecure=_image_host(catalog_image) in args.insecure_host,
                oc=args.oc, opm=args.opm)
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        cache[key] = exc
        raise
    cache[key] = objects
    return objects


def _object_key(item):
    metadata = item.get("metadata", {})
    return metadata.get("namespace"), metadata.get("name")


def _newest_csv(names, bundles):
    if not names:
        return None
    known = [name for name in names if name in bundles]
    if known:
        return max(known, key=lambda name: Version.parse(bundles[name].version))
    return names[-1]


def _print_survey(report):
    for row in report["subscriptions"]:
        identity = f"{row['namespace']}/{row['subscription']}"
        path = " -> ".join(row["predicted_path"]) or "<empty>"
        print(f"{row['comparison']} {identity}: {row['reason']}")
        print(f"  installed={row['installedCSV']} current={row['currentCSV']} next={row['predicted_next_hop']}")
        print(f"  path: {path}")
        if "path_reason" in row:
            print(f"  check path ({row['path_reason']}): " +
                  (" -> ".join(row["check_path"]) or "<empty>"))
    for warning in report["warnings"]:
        print(f"warning: {warning}")
    print(" ".join(f"{key}={value}" for key, value in report["summary"].items()))


def _cluster_inputs(oc, subscription, namespace, idms_files):
    sub = _run_oc(oc, ["get", "subscription.operators.coreos.com", subscription,
                       "-n", namespace, "-o", "json"])
    spec, status = sub.get("spec", {}), sub.get("status", {})
    source = _run_oc(oc, ["get", "catalogsource", spec["source"], "-n",
                          spec.get("sourceNamespace", "openshift-marketplace"), "-o", "json"])
    mirrors, warnings, readable = read_mirror_resources(oc, TIMEOUT)
    for warning in warnings:
        print("warning: " + warning, file=sys.stderr)
    if not readable and not idms_files:
        raise RuntimeError("cannot read mirror rules from the cluster (forbidden); pass the "
            "IDMS/ITMS files with --idms, or grant get/list on imagedigestmirrorsets, "
            "imagetagmirrorsets (config.openshift.io) and imagecontentsourcepolicies "
            "(operator.openshift.io)")
    csvs = _run_oc(oc, ["get", "csv", "-n", namespace, "-o", "json"])
    versions = _csv_versions(csvs, namespace)
    pending = []
    reference = status.get("installPlanRef")
    if reference and reference.get("name"):
        plan = _run_oc(oc, ["get", "installplan", reference["name"], "-n", namespace,
                            "-o", "json"])
        if plan.get("spec", {}).get("approved") is False:
            pending = plan.get("spec", {}).get("clusterServiceVersionNames", [])
    return {"package": spec.get("name"), "channel": spec.get("channel"),
            "installed_csv": status.get("installedCSV") or status.get("currentCSV"),
            "current_csv": status.get("currentCSV"), "catalog_image": source["spec"]["image"],
            "mirror_resources": mirrors, "dependency_versions": versions,
            "pending_installplan": pending, "warnings": warnings}


def _csv_versions(csvs, namespace):
    versions = {}
    for csv in csvs.get("items", []):
        name = csv.get("metadata", {}).get("name", "")
        labels = csv.get("metadata", {}).get("labels", {})
        version = csv.get("spec", {}).get("version")
        for label in labels:
            prefix = "operators.coreos.com/"
            if label.startswith(prefix) and label.endswith("." + namespace):
                versions[label[len(prefix):-(len(namespace) + 1)]] = version
        if version and ".v" in name:
            versions.setdefault(name.split(".v", 1)[0], version)
    return versions


def _write_cluster_rules(resources):
    stream = tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False)
    with stream:
        json.dump(resources, stream)
    return stream.name


def _payload(args, channel, start, target, resolved, images, dependencies, results, cluster,
             comparison, comparison_reason, path_reason):
    by_image = {result.image: result for result in results}
    image_rows = []
    for image in images.images:
        result = by_image.get(image)
        row = {"image": image, "hops": images.hops_by_image[image],
               "status": result.status if result else "not-checked",
               "mirror": result.mirror if result else None,
               "error": result.error if result else None}
        if result and (result.blobs_checked is not None or result.missing_blobs):
            row["blobs_checked"] = result.blobs_checked
            row["missing_blobs"] = result.missing_blobs
        image_rows.append(row)
    return {"package": args.package, "channel": channel, "from": start,
            "to": target or resolved.head.version,
            "mode": "all-between" if args.all_between else "olm-path",
            "head": resolved.head.name, "hops": [bundle.name for bundle in resolved.bundles],
            "warnings": resolved.warnings + (cluster["warnings"] if cluster else []),
            "dependencies": dependencies,
            "required_gvks": images.required_gvks, "image_count": len(images.images),
            "images": image_rows, "summary": summary(results) if results else {},
            "pending_installplan": cluster["pending_installplan"] if cluster else [],
            "comparison": comparison, "comparison_reason": comparison_reason,
            "path_reason": path_reason}


def _print(payload):
    print(f"package: {payload['package']}")
    print(f"channel: {payload['channel']}")
    print(f"from: {payload['from']}")
    print(f"to: {payload['to']}")
    print(f"mode: {payload['mode']}")
    print(f"path reason: {payload['path_reason']}")
    if payload["comparison"]:
        print(f"{payload['comparison']}: {payload['comparison_reason']}")
    print("hops:")
    for hop in payload["hops"]:
        print(f"  - {hop}")
    for warning in payload["warnings"]:
        print(f"warning: {warning}")
    print("dependencies:")
    for item in payload["dependencies"]:
        installed = item["installed_version"] or "unknown"
        print(f"  - {item['package']} {item['range']}: {item['status']} (installed {installed})")
    if payload["pending_installplan"]:
        print("pending InstallPlan (next hop): " + ", ".join(payload["pending_installplan"]))
    print(f"images: {payload['image_count']}")
    missing = [item for item in payload["images"] if item["status"] not in ("present", "not-checked")]
    if missing:
        print("non-present images by hop:")
        groups = {}
        for item in missing:
            for hop in item["hops"]:
                groups.setdefault(hop, []).append(item)
        for hop, items in groups.items():
            print(f"  {hop}:")
            for item in items:
                print(f"    {item['status']} {item['image']}: {item['error'] or ''}".rstrip())
    if payload["summary"]:
        print(" ".join(f"{key}={value}" for key, value in payload["summary"].items()))


def _image_host(image):
    return image.split("/", 1)[0]


if __name__ == "__main__":
    raise SystemExit(main())
