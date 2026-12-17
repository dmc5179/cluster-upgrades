"""Execute only explicitly read-only ``oc`` commands."""

import subprocess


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
