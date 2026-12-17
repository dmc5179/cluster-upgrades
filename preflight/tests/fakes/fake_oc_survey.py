#!/usr/bin/env python3
import json
import os
import sys


args = sys.argv[1:]
with open(os.environ["PREFLIGHT_SURVEY_CALLS"], "a", encoding="utf-8") as stream:
    stream.write(json.dumps(args) + "\n")
resource = args[1] if args[:1] == ["get"] and len(args) > 1 else ""
names = {"subscriptions.operators.coreos.com": "subscriptions.json",
         "catalogsources": "catalogsources.json", "installplans": "installplans.json",
         "csv": "csvs.json"}
if resource in ("imagedigestmirrorsets", "imagetagmirrorsets",
                "imagecontentsourcepolicies"):
    forbidden = os.environ.get("PREFLIGHT_FAKE_FORBIDDEN_KINDS", "").split(",")
    if resource in forbidden:
        print(f"Error from server (Forbidden): {resource} is forbidden", file=sys.stderr)
        raise SystemExit(1)
    print('{"apiVersion":"v1","kind":"List","items":[]}')
    raise SystemExit(0)
if resource not in names:
    print("unexpected survey oc call: " + " ".join(args), file=sys.stderr)
    raise SystemExit(2)
with open(os.path.join(os.environ["PREFLIGHT_SURVEY_FIXTURES"], names[resource]),
          encoding="utf-8") as stream:
    value = json.load(stream)
if "-n" in args:
    namespace = args[args.index("-n") + 1]
    value["items"] = [item for item in value.get("items", [])
                      if item.get("metadata", {}).get("namespace") == namespace]
sys.stdout.write(json.dumps(value))
