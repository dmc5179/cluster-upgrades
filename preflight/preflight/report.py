"""Machine-readable and human-readable preflight reports."""

import json
from collections import Counter
from dataclasses import asdict


def summary(results):
    counts = Counter(result.status for result in results)
    statuses = ["present", "missing"]
    if any(result.blobs_checked is not None or result.status == "blob-missing"
           for result in results):
        statuses.append("blob-missing")
    statuses.extend(("no-mirror-rule", "platform-missing", "error"))
    return {status: counts.get(status, 0) for status in statuses}


def result_dict(result):
    value = asdict(result)
    if result.blobs_checked is None and not result.missing_blobs:
        value.pop("blobs_checked")
        value.pop("missing_blobs")
    return value


def write_json(path, results):
    payload = {"results": [result_dict(result) for result in results],
               "summary": summary(results)}
    with open(path, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, indent=2, sort_keys=True)
        stream.write("\n")


def print_summary(results, file=None):
    import sys
    stream = file or sys.stdout
    counts = summary(results)
    print(" ".join(f"{key}={value}" for key, value in counts.items()), file=stream)
    for result in results:
        if result.status != "present":
            detail = f": {result.error}" if result.error else ""
            print(f"{result.status} {result.image}{detail}", file=stream)


def exit_code(results):
    statuses = {result.status for result in results}
    if statuses & {"missing", "blob-missing", "no-mirror-rule", "platform-missing"}:
        return 1
    if "error" in statuses:
        return 2
    return 0
