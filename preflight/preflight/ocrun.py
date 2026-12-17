"""Execute only explicitly read-only ``oc`` commands."""

import json
import subprocess


MIRROR_RESOURCES = (
    "imagedigestmirrorsets",
    "imagetagmirrorsets",
    "imagecontentsourcepolicies",
)


def run(oc, arguments, timeout=120):
    """Run an allowlisted read-only oc invocation and return CompletedProcess.

    Validation happens before process creation, so rejected commands cannot execute.
    """
    args = list(arguments)
    allowed = (
        args[:1] in (["get"], ["version"], ["whoami"])
        or args[:3] == ["adm", "release", "info"]
        or args[:2] in (["image", "extract"], ["image", "info"])
    )
    if not allowed:
        rendered = " ".join(str(item) for item in args) or "<empty>"
        raise RuntimeError(f"refusing non-read-only oc invocation: oc {rendered}")
    try:
        completed = subprocess.run([oc] + args, check=False, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"oc timed out after {timeout}s") from exc
    except OSError as exc:
        raise RuntimeError(f"cannot run {oc}: {exc}") from exc
    if completed.returncode:
        detail = " ".join((completed.stderr or completed.stdout).strip().split())
        raise RuntimeError(f"oc exited {completed.returncode}: {detail}")
    return completed


def read_mirror_resources(oc, timeout=120):
    """Read each mirror kind independently, retaining kinds allowed by RBAC."""
    items, warnings, readable = [], [], 0
    for kind in MIRROR_RESOURCES:
        try:
            completed = run(oc, ["get", kind, "-o", "json"], timeout)
        except RuntimeError as exc:
            if "forbidden" not in str(exc).lower():
                raise
            warnings.append(f"{kind}: forbidden; rules for it were not read")
            continue
        value = json.loads(completed.stdout)
        readable += 1
        if value.get("kind") == "List":
            items.extend(value.get("items", []))
        else:
            items.append(value)
    return {"apiVersion": "v1", "kind": "List", "items": items}, warnings, readable
