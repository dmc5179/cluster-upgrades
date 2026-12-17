# OpenShift upgrade preflight checks: are all images verified before the upgrade starts?

Researched 2026-12-16 using the Red Hat Offline Knowledge Portal (OCP 4.20 documentation and KCS).

## Question

When you start an OpenShift upgrade, does the cluster check that it can reach every container image
the upgrade will need before it begins? This matters for air-gapped clusters, where images are
moved into the enclave with oc-mirror and an upgrade that starts with missing images would be
dangerous.

## Answer

**No.** I found nothing in the official docs saying the cluster checks that every image in the
target release is reachable before the update starts. The cluster pulls and verifies only the
**release image itself**. It pulls the component images that image references (operators, RHCOS,
and so on) later, as it rolls out each one. Checking that everything was mirrored is left to you.

## What the cluster does check first

From *Updating clusters*, OCP 4.20, §1.2.4 "Update process workflow", in order:

1. The Cluster Version Operator (CVO, the component that runs updates) turns the requested version
   into a pull spec for the release image.
2. It checks that the release image is genuine using Red Hat's signatures. In a disconnected
   cluster that only works if you applied the release-image signature ConfigMap. If you didn't, the
   update never starts: `The update cannot be verified: unable to locate a valid signature`
   (KCS 7006404).
3. It creates a job (`version-$version-$hash` in `openshift-cluster-version`) that runs the release
   image, which "downloads the image through the container runtime". The job extracts the manifests
   and metadata. If that image isn't in the mirror, or the pull times out, the update stalls at
   `RetrievePayload` before anything changes, and `oc adm upgrade --clear` resets it
   (KCS 7145185, 7065133).
4. The CVO "checks some preconditions to ensure that no problematic condition is detected in the
   cluster". These are cluster health and `Upgradeable` conditions, such as admin-acks, cloud
   credentials and degraded operators. They don't check whether images exist.
5. It records the accepted release in `status.desired` and starts applying manifests runlevel by
   runlevel. **Component images are pulled only at this point**, each time an operator's
   Deployment or DaemonSet is updated, and later on nodes when the Machine Config Operator applies
   the new RHCOS image.

The release image (§1.2.3) holds "a list of SHA digest-versioned references to all container images
that make up this version". The CVO validates that list as metadata only; nothing in the docs says
it confirms those images can be pulled.

## Why this matters in an air-gapped cluster

If the release image was mirrored but some component images weren't, steps 1–4 all pass and the
update gets under way. It then stalls partway, with the affected operator stuck in
`ImagePullBackOff` / `manifest unknown`. By then some operators may already be on the new version,
so the cluster is part-upgraded, and you can't simply roll back. KCS 6973901 describes a related
failure: the update breaks when the new release's images sit in a different mirror repository from
the current version's.

## What the docs tell you to do instead

- **KCS 7072378, "How to upgrade a disconnected OpenShift 4 cluster":** mirror the release images
  and, if you run operators, the operator catalogs. Then "it can be then tested that the images are
  available in the mirror before starting the upgrade." The verification step is described as
  yours to do.
- ***Disconnected environments*, OCP 4.20, §5.7–5.8:** `oc mirror ... --dry-run --v2` checks the
  ImageSetConfiguration and writes `missing.txt` and `mapping.txt`. Look in the oc-mirror output
  for any image that failed to mirror. Even when some images fail, oc-mirror v2 still generates
  IDMS/ITMS files for the ones that succeeded, so a "successful-looking" run can still have gaps.
- **Apply the generated resources** (IDMS/ITMS, CatalogSource, release-signature ConfigMaps) before
  starting the update (§7.8).

## Using an IDMS for the check (oc and skopeo)

The available interfaces do not by themselves provide a documented upgrade preflight:

- **Official documentation:** *Images*, OCP 4.20, §3.3 shows only `oc adm release extract
  --icsp-file=<file>` for extracting the installer on a mirror host without internet access. I found
  no documented procedure there that uses `--idms-file` or verifies every payload image against a
  mirror before an upgrade.
- **Red Hat KCS:** KCS 7008958 demonstrates `--icsp-file` with `oc adm release extract`. KCS 7111547
  shows `--icsp-file` and `--idms-file` with `oc adm release info`, including the warning: “Flag
  --icsp-file has been deprecated, support for it will be removed in a future release. Use
  --idms-file instead.”
- **Local tool help and testing:** with `oc` 4.22.18, `oc adm release info`, `oc adm release extract`,
  and `oc image extract` accept `--idms-file`; `oc image info` accepts only `--icsp-file`; and
  `oc image mirror` accepts neither. With `skopeo` 1.22.4, the hidden global
  `--registries-conf <file>` option works even though it is absent from `--help`; `skopeo` has no
  direct IDMS input.

KCS 7149541 (RHEL 8, 9, and 10; `skopeo` 1.14 and later) explains that `skopeo inspect` honours
`registries.conf(5)` mirrors and remaps when reading the manifest and configuration metadata, but
repository tag listing always contacts the original registry. Air-gapped checks must therefore use
`--no-tags`. The same KCS confirms that inspect reads metadata and never downloads image layers.

OpenShift renders an IDMS on nodes in fallback form, as `[[registry]]` plus
`[[registry.mirror]]` entries in `/etc/containers/registries.conf`. (*Images*, OCP 4.20, §9.3.3
shows this rendered form for an ICSP mirror; IDMS mirrors are rendered the same way by the Machine
Config Operator, though that section's example is the ICSP one.) Local measurement in [SPIKES.md](preflight/SPIKES.md), §0.2 found that this
fallback form silently fetched from the source registry when the mirror missed and exited 0. A
strict remap with `prefix = <source>` and `location = <mirror>` contacted only the mirror and failed
correctly. The preflight tools therefore generate temporary strict remaps rather than using
fallback-style configuration.

One caveat remains: a present manifest does not prove that all referenced layers are present. Use
`--check-blobs` when blob completeness must also be checked.

## A practical pre-flight check

The implemented check is in [`preflight/`](preflight/). Run `python3 -m preflight.ocp_preflight`
from that directory; see its [README](preflight/README.md) and
[OCP usage guide](preflight/docs/ocp.md). This is a project recommendation, not a Red Hat documented
upgrade procedure.

OLM operator updates are a separate process (see
[olm-operator-upgrade-preflight-checks.md](olm-operator-upgrade-preflight-checks.md)), and missing
images there show up as `ResolutionFailed` or `ImagePullBackOff` (KCS 7128211, 7120074).

## Sources

- *Updating clusters*, OCP 4.20, §1.2.3 "Release images", §1.2.4 "Update process workflow"
- *Images*, OCP 4.20, §3.3
- *Disconnected environments*, OCP 4.20, §5.7, §5.8, §7.8
- KCS 7072378: How to upgrade a disconnected OpenShift 4 cluster
- KCS 7006404: Signature validation failed when upgrading a disconnected OpenShift cluster
- KCS 7145185: OpenShift upgrade stalled with RetrievePayload "context deadline exceeded"
- KCS 7065133: OpenShift update fails due to a custom SCC
- KCS 6973901: Cluster upgrade of disconnected environment fails when using container images from
  another mirror repository
- KCS 7120074: In OpenShift 4 disconnected, oc-mirror does not download all the images
- KCS 7128211: OpenShift Data Foundation upgrade in disconnected environment with oc-mirror
- KCS 7149541: skopeo inspect tag listing with registry remapping in air-gapped environments
- KCS 7008958: Error extracting openshift-install with an ICSP file from an OpenShift mirror
- KCS 7111547: OpenShift Agent-Based Installer fails in disconnected environments
