#!/usr/bin/env python3
import json
import os
import sys


def main():
    args = sys.argv[1:]
    root = os.environ["PREFLIGHT_OLM_CLUSTER_FIXTURES"]
    resource = args[1] if len(args) > 1 and args[0] == "get" else ""
    if resource == "subscription.operators.coreos.com":
        name = "subscription.json"
    elif resource == "catalogsource":
        name = "catalogsource.json"
    elif resource in ("imagedigestmirrorsets", "imagetagmirrorsets",
                      "imagecontentsourcepolicies"):
        forbidden = os.environ.get("PREFLIGHT_FAKE_FORBIDDEN_KINDS", "").split(",")
        if resource in forbidden:
            print(f"Error from server (Forbidden): {resource} is forbidden", file=sys.stderr)
            return 1
        kinds = {"imagedigestmirrorsets": "ImageDigestMirrorSet",
                 "imagetagmirrorsets": "ImageTagMirrorSet",
                 "imagecontentsourcepolicies": "ImageContentSourcePolicy"}
        with open(os.path.join(root, "mirror-list.json"), encoding="utf-8") as stream:
            value = json.load(stream)
        value["items"] = [item for item in value.get("items", [])
                          if item.get("kind") == kinds[resource]]
        print(json.dumps(value))
        return 0
    elif resource == "csv":
        name = "csv-list.json"
    elif resource == "installplan":
        name = "installplan.json"
    else:
        print("unsupported fake oc invocation: " + " ".join(args), file=sys.stderr)
        return 2
    with open(os.path.join(root, name), encoding="utf-8") as stream:
        print(json.dumps(json.load(stream)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
