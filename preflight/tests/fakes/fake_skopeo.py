#!/usr/bin/env python3
"""Table-driven fake for the skopeo inspect subset used by preflight."""

import json
import os
import re
import sys


def setting(text, name):
    match = re.search(r"^" + re.escape(name) + r'\s*=\s*"((?:\\.|[^"\\])*)"',
                      text, re.MULTILINE)
    if not match:
        raise ValueError("missing " + name)
    return bytes(match.group(1), "utf-8").decode("unicode_escape")


def main():
    try:
        config_path = sys.argv[sys.argv.index("--registries-conf") + 1]
        original = sys.argv[-1].removeprefix("docker://")
        with open(config_path, encoding="utf-8") as stream:
            config = stream.read()
        prefix = setting(config, "prefix")
        location = setting(config, "location")
        if original != prefix and not original.startswith(prefix + "/") \
                and not original.startswith(prefix + "@") \
                and not original.startswith(prefix + ":"):
            raise ValueError("original pullspec does not match strict prefix")
        remapped = location + original[len(prefix):]
        if os.environ.get("PREFLIGHT_FAKE_ALL_PRESENT") == "1":
            missing = set(filter(None, os.environ.get("PREFLIGHT_FAKE_MISSING", "").split("|")))
            if remapped in missing or original in missing:
                print("manifest unknown: " + remapped, file=sys.stderr)
                return 1
            if "--format" in sys.argv:
                print(os.environ.get("PREFLIGHT_FAKE_DIGEST",
                    "sha256:e753f017d635ed0d1f9a2c11e2a4737da00d6752851c488eb048ce2a04f5c0ce"))
                return 0
            print(json.dumps({"schemaVersion": 2,
                "mediaType": "application/vnd.docker.distribution.manifest.v2+json"}))
            return 0
        with open(os.environ["PREFLIGHT_FAKE_TABLE"], encoding="utf-8") as stream:
            table = json.load(stream)
        value = table.get(remapped)
        if value is None:
            print("manifest unknown: " + remapped, file=sys.stderr)
            return 1
        if isinstance(value, dict) and "_error" in value:
            print(value["_error"], file=sys.stderr)
            return int(value.get("_exit", 1))
        if "--format" in sys.argv:
            if isinstance(value, dict) and "_digest" in value:
                print(value["_digest"])
                return 0
            print("fake skopeo: table entry has no _digest", file=sys.stderr)
            return 2
        print(json.dumps(value))
        return 0
    except Exception as exc:
        print("fake skopeo: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
