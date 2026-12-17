"""Load file-based catalogs and expose the OLM graph records they contain."""

from dataclasses import dataclass, field
import json
from pathlib import Path
import subprocess  # opm execution only; oc uses ocrun
import sys

from .mirrors import load_rules, matching_rule, resolve
from .ocrun import run as run_oc


DEFAULT_TIMEOUT = 120


@dataclass(frozen=True)
class Package:
    name: str
    default_channel: str = None


@dataclass(frozen=True)
class Entry:
    name: str
    replaces: str = None
    skips: tuple = ()
    skip_range: str = None


@dataclass(frozen=True)
class Channel:
    name: str
    entries: tuple
    package: str = None


@dataclass(frozen=True)
class Bundle:
    name: str
    package: str
    version: str
    image: str
    related_images: tuple = ()
    required_packages: tuple = ()
    required_gvks: tuple = ()


@dataclass
class Catalog:
    packages: dict = field(default_factory=dict)
    channels: dict = field(default_factory=dict)
    bundles: dict = field(default_factory=dict)


def _decode_json_stream(text, source):
    decoder = json.JSONDecoder()
    offset, objects = 0, []
    while True:
        while offset < len(text) and text[offset].isspace():
            offset += 1
        if offset == len(text):
            return objects
        try:
            value, offset = decoder.raw_decode(text, offset)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{source}: invalid catalog JSON: {exc}") from exc
        objects.extend(value if isinstance(value, list) else [value])


def load_fbc(path_or_dir, opm="opm", timeout=DEFAULT_TIMEOUT):
    path = Path(path_or_dir)
    if not path.exists():
        raise ValueError(f"catalog path does not exist: {path}")
    files = list(path.rglob("*")) if path.is_dir() else [path]
    yaml_present = any(item.is_file() and item.suffix.lower() in (".yaml", ".yml")
                       for item in files)
    if yaml_present:
        render_path = str(path if path.is_dir() else path.parent)
        completed = _run([opm, "render", render_path, "-o", "json"], timeout)
        return _decode_json_stream(completed.stdout, render_path)
    json_files = sorted(item for item in files if item.is_file() and item.suffix.lower() == ".json")
    if not json_files:
        raise ValueError(f"no JSON or YAML FBC files found in {path}")
    objects = []
    for item in json_files:
        objects.extend(_decode_json_stream(item.read_text(encoding="utf-8"), str(item)))
    return objects


def _run(command, timeout):
    try:
        completed = subprocess.run(command, check=False, text=True, stdout=subprocess.PIPE,  # opm
                                   stderr=subprocess.PIPE, timeout=timeout)  # opm
    except subprocess.TimeoutExpired as exc:  # opm
        raise RuntimeError(f"command timed out after {timeout}s: {command[0]}") from exc
    except OSError as exc:
        raise RuntimeError(f"cannot run {command[0]}: {exc}") from exc
    if completed.returncode:
        detail = " ".join((completed.stderr or completed.stdout).strip().split())
        raise RuntimeError(f"{command[0]} exited {completed.returncode}: {detail}")
    return completed


def extract_package(catalog_image, package, workdir, authfile=None, idms_file=None,
                    arch="amd64", insecure=False, oc="oc", opm="opm",
                    timeout=DEFAULT_TIMEOUT):
    """Extract one package's declarative config, avoiding a full catalog pull."""
    pullable = catalog_image
    if idms_file:
        paths = [idms_file] if isinstance(idms_file, str) else list(idms_file)
        rules = load_rules(paths)
        rule = matching_rule(catalog_image, rules)
        if rule and rule.applies_to == "tag":
            candidates = resolve(catalog_image, rules)
            if candidates:
                pullable = candidates[0]
    destination = Path(workdir) / package
    destination.mkdir(parents=True, exist_ok=True)
    command = ([oc, "image", "extract", pullable,
                "--path", f"/configs/{package}/:{destination}/", "--confirm",
                f"--filter-by-os=linux/{_normalize_arch(arch)}"])
    if authfile:
        command.extend(["-a", authfile])
    if idms_file:
        paths = [idms_file] if isinstance(idms_file, str) else list(idms_file)
        for path in paths:
            command.extend(["--idms-file", path])
    if insecure:
        command.append("--insecure=true")
    try:
        completed = run_oc(command[0], command[1:], timeout)
    except RuntimeError:
        completed = None
    if completed is not None and any(item.is_file() for item in destination.rglob("*")):
        return load_fbc(destination, opm=opm, timeout=timeout)
    print("warning: package extraction produced no content; opm render will pull the full index",
          file=sys.stderr)
    rendered = _run([opm, "render", pullable, "-o", "json"], timeout)
    objects = _decode_json_stream(rendered.stdout, pullable)
    return [obj for obj in objects if _object_package(obj) == package]


def _normalize_arch(arch):
    return "amd64" if arch == "x86_64" else arch


def _object_package(obj):
    if obj.get("schema") == "olm.package":
        return obj.get("name")
    return obj.get("package")


def parse_catalog(objects):
    catalog = Catalog()
    for obj in objects:
        schema = obj.get("schema")
        if schema == "olm.package":
            package = Package(obj["name"], obj.get("defaultChannel"))
            catalog.packages[package.name] = package
        elif schema == "olm.channel":
            entries = tuple(Entry(item["name"], item.get("replaces"),
                                  tuple(item.get("skips", ())), item.get("skipRange"))
                            for item in obj.get("entries", ()))
            channel = Channel(obj["name"], entries, obj.get("package"))
            catalog.channels[(channel.package, channel.name)] = channel
        elif schema == "olm.bundle":
            bundle = _bundle(obj)
            catalog.bundles[bundle.name] = bundle
    return catalog


def _bundle(obj):
    version, required_packages, required_gvks = None, [], []
    for prop in obj.get("properties", ()):
        value = prop.get("value", {})
        if prop.get("type") == "olm.package":
            version = value.get("version")
        elif prop.get("type") == "olm.package.required":
            required_packages.append((value.get("packageName"), value.get("versionRange")))
        elif prop.get("type") == "olm.gvk.required":
            required_gvks.append((value.get("group"), value.get("version"), value.get("kind")))
    if not version:
        raise ValueError(f"bundle {obj.get('name')!r} has no olm.package version property")
    related = tuple(item.get("image") for item in obj.get("relatedImages", ()) if item.get("image"))
    return Bundle(obj["name"], obj["package"], version, obj.get("image"), related,
                  tuple(required_packages), tuple(required_gvks))
