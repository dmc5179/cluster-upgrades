"""Parse and resolve OpenShift image mirror rules."""

from dataclasses import dataclass
import re
from typing import Iterable, List, Optional, Sequence, Tuple
import json

from . import yamlmini


@dataclass(frozen=True)
class Rule:
    source: str
    mirrors: Tuple[str, ...]
    applies_to: str
    mirror_source_policy: str = "AllowContactingSource"

    def __init__(self, source: str, mirrors: Iterable[str], applies_to: str,
                 mirror_source_policy: str = "AllowContactingSource"):
        if applies_to not in ("digest", "tag"):
            raise ValueError("applies_to must be 'digest' or 'tag'")
        object.__setattr__(self, "source", source.rstrip("/"))
        object.__setattr__(self, "mirrors", tuple(m.rstrip("/") for m in mirrors))
        object.__setattr__(self, "applies_to", applies_to)
        object.__setattr__(self, "mirror_source_policy", mirror_source_policy)


def load_rules(paths: Iterable[str]) -> List[Rule]:
    rules: List[Rule] = []
    for path in paths:
        for document in yamlmini.load(path):
            for resource in _resources(document, path):
                rules.extend(_rules_from_resource(resource, path))
    return rules


def merge_rules(*rule_sets: Sequence[Rule]) -> List[Rule]:
    """Merge same-source rules in input order, preserving unique mirror order."""
    merged = []
    positions = {}
    for rules in rule_sets:
        for rule in rules:
            key = (rule.source, rule.applies_to)
            if key not in positions:
                positions[key] = len(merged)
                merged.append(rule)
                continue
            index = positions[key]
            current = merged[index]
            mirrors = current.mirrors + tuple(
                mirror for mirror in rule.mirrors if mirror not in current.mirrors)
            merged[index] = Rule(current.source, mirrors, current.applies_to,
                                 current.mirror_source_policy)
    return merged


def _resources(document, path):
    if not isinstance(document, dict):
        raise ValueError(f"{path}: manifest document must be a mapping")
    if document.get("kind") == "List":
        items = document.get("items", [])
        if not isinstance(items, list):
            raise ValueError(f"{path}: List.items must be a sequence")
        return items
    return [document]


def _rules_from_resource(resource, path):
    if not isinstance(resource, dict):
        raise ValueError(f"{path}: resource must be a mapping")
    kind = resource.get("kind")
    spec = resource.get("spec", {})
    if not isinstance(spec, dict):
        raise ValueError(f"{path}: {kind}.spec must be a mapping")
    if kind == "ImageDigestMirrorSet":
        return _parse_entries(spec.get("imageDigestMirrors", []), "digest", path)
    if kind == "ImageTagMirrorSet":
        return _parse_entries(spec.get("imageTagMirrors", []), "tag", path)
    if kind == "ImageContentSourcePolicy":
        return _parse_entries(spec.get("repositoryDigestMirrors", []), "digest", path)
    return []


def _parse_entries(entries, applies_to, path):
    if not isinstance(entries, list):
        raise ValueError(f"{path}: mirror entries must be a sequence")
    parsed = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("source"), str):
            raise ValueError(f"{path}: mirror entry requires a string source")
        mirrors = entry.get("mirrors", [])
        if not isinstance(mirrors, list) or not all(isinstance(x, str) for x in mirrors):
            raise ValueError(f"{path}: mirrors must be a sequence of strings")
        policy = entry.get("mirrorSourcePolicy", "AllowContactingSource")
        parsed.append(Rule(entry["source"], mirrors, applies_to, policy))
    return parsed


def split_pullspec(pullspec: str) -> Tuple[str, str, str]:
    """Return repository, reference suffix, and reference type."""
    if "@" in pullspec:
        repository, digest = pullspec.rsplit("@", 1)
        if not repository or not re.fullmatch(
                r"[A-Za-z][A-Za-z0-9_+.-]*:[A-Fa-f0-9]+", digest):
            raise ValueError(f"invalid digest pullspec: {pullspec}")
        return repository.rstrip("/"), "@" + digest, "digest"
    slash = pullspec.rfind("/")
    colon = pullspec.rfind(":")
    if colon > slash:
        repository, tag = pullspec[:colon], pullspec[colon + 1 :]
        if not repository or not tag:
            raise ValueError(f"invalid tagged pullspec: {pullspec}")
        return repository.rstrip("/"), ":" + tag, "tag"
    raise ValueError(f"pullspec must contain a digest or tag: {pullspec}")


def matching_rule(pullspec: str, rules: Sequence[Rule]) -> Optional[Rule]:
    repository, _, applies_to = split_pullspec(pullspec)
    matches = [rule for rule in rules
               if rule.applies_to == applies_to
               and (repository == rule.source or repository.startswith(rule.source + "/"))]
    return max(matches, key=lambda rule: len(rule.source), default=None)


def resolve(pullspec: str, rules: Sequence[Rule]) -> List[str]:
    """Resolve a pullspec using longest, path-component-boundary prefix match."""
    repository, suffix, _ = split_pullspec(pullspec)
    rule = matching_rule(pullspec, rules)
    if rule is None:
        return []
    remainder = repository[len(rule.source):]
    return [mirror + remainder + suffix for mirror in rule.mirrors]


def _toml_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_strict_registries_conf(source_prefix: str, mirror_location: str,
                                  insecure: bool = False) -> str:
    """Render one no-fallback TOML v2 registry remap."""
    lines = ["[[registry]]", f"prefix = {_toml_string(source_prefix)}",
             f"location = {_toml_string(mirror_location)}"]
    if insecure:
        lines.append("insecure = true")
    return "\n".join(lines) + "\n"


def render_node_style_registries_conf(rules: Sequence[Rule]) -> str:
    """Render source-plus-mirrors config for reference/export, not checking."""
    groups = []
    for rule in rules:
        lines = ["[[registry]]", f"prefix = {_toml_string(rule.source)}",
                 f"location = {_toml_string(rule.source)}"]
        if rule.applies_to == "digest":
            lines.append("mirror-by-digest-only = true")
        if rule.mirror_source_policy == "NeverContactSource":
            lines.append("blocked = true")
        for mirror in rule.mirrors:
            lines.extend(["[[registry.mirror]]", f"location = {_toml_string(mirror)}"])
            if rule.applies_to == "tag":
                lines.append('pull-from-mirror = "tag-only"')
        groups.append("\n".join(lines))
    return "\n\n".join(groups) + ("\n" if groups else "")


def rules_to_idms_yaml(rules: Sequence[Rule]) -> str:
    """Render digest rules as one IDMS document accepted by oc release info."""
    digest_rules = [rule for rule in rules if rule.applies_to == "digest"]
    lines = ["apiVersion: config.openshift.io/v1", "kind: ImageDigestMirrorSet",
             "metadata:", "  name: preflight-generated", "spec:",
             "  imageDigestMirrors:"]
    for rule in digest_rules:
        lines.extend([f"    - source: {json.dumps(rule.source)}", "      mirrors:"])
        lines.extend(f"        - {json.dumps(mirror)}" for mirror in rule.mirrors)
        if rule.mirror_source_policy != "AllowContactingSource":
            lines.append(f"      mirrorSourcePolicy: {json.dumps(rule.mirror_source_policy)}")
    if not digest_rules:
        lines[-1] = "  imageDigestMirrors:"
        lines.append("    - source: preflight.invalid/empty")
        lines.append("      mirrors:")
        lines.append("        - preflight.invalid/empty")
    return "\n".join(lines) + "\n"
