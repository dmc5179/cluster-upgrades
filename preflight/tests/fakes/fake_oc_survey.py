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
if resource not in names:
    print("unexpected survey oc call: " + " ".join(args), file=sys.stderr)
    raise SystemExit(2)
with open(os.path.join(os.environ["PREFLIGHT_SURVEY_FIXTURES"], names[resource]),
          encoding="utf-8") as stream:
    sys.stdout.write(stream.read())
