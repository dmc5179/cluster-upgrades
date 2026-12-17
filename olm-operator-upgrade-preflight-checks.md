# OLM operator upgrade preflight checks: are images verified before an Operator upgrade starts?

Researched 2026-12-16 using the Red Hat Offline Knowledge Portal (OCP 4.20 documentation, OLM v1
*Extensions* docs for 4.19 and 5.0, and KCS).

## Question

Does OLM, or anything else on an OpenShift cluster, run preflight checks when upgrading an Operator
to make sure the required container images are available before the upgrade starts? Relevant for
air-gapped clusters, as in
[openshift-upgrade-preflight-checks.md](openshift-upgrade-preflight-checks.md).

## Answer

**No.** I found no documented preflight in OLM, or anywhere else in OpenShift, that checks an
operator's images can be pulled before an operator upgrade starts. Same as for platform updates,
finding out about a missing image means a pull failing during the upgrade.

## Where a missing image shows up

An OLM Classic upgrade pulls images in stages. The upgrade only fails when it reaches the stage
that needs the missing image.

| Stage | Image | Behaviour if it's missing from the mirror |
|---|---|---|
| Catalog | Index or catalog image (CatalogSource pod) | The catalog isn't ready, so OLM never sees the new version and nothing happens. |
| Bundle unpack | Bundle image (pulled by a job in `openshift-marketplace`) | `BundleUnpackFailed … DeadlineExceeded` and the subscription is stuck (KCS 7058183, 7071416, 7093240). The CSV (the operator's version manifest) isn't applied, so the running operator is untouched. The docs describe this case: a subscription that references unreachable images is "stuck in this failing state and the Operator is unable to install or upgrade" (*Operators* 4.20, §4.3.3, "Refreshing failing subscriptions"). |
| CSV install | Operator image (the CSV's Deployment) | The new CSV gets stuck in Installing or Pending with `ImagePullBackOff` / `manifest unknown` (KCS 7119689 MetalLB, KCS 5515251 Service Mesh). By now the InstallPlan has already applied the new CRDs, RBAC and other manifests. |
| Runtime | Operand images (the workloads the operator deploys) | No check at all. They're pulled only when the new operator reconciles its custom resources, which can be well after the CSV reports `Succeeded`. |

The docs on private registries say the same about operator and operand images: if one isn't
reachable, "the Operator will fail to install because the deployment will not have access to the
required registry authentication" (§4.9.6). They describe a failure at deploy time, not a check
made beforehand.

Two parts are reasonably safe in practice:

- **Bundle-unpack failures do no damage.** The upgrade stops before any change to the cluster.
- **A missing operator image usually leaves the old operator running** while the new CSV waits.
  This is a reading of how OLM and Deployments behave, not something the docs promise. Watch out
  for the CRDs: they've already been updated, and an old operator running against new CRDs isn't
  guaranteed to work.

The real risk is a **missing operand image**. The upgrade looks complete, then managed workloads,
such as storage daemons, fail on their next rollout or after a node reboot.

## What `relatedImages` does and doesn't do

Bundles can list `relatedImages` (*Operators* 4.20, §2.2.2.2.3, `olm.bundle` schema). Mirroring
tools read that list to work out which operand images to copy. Nothing on the cluster reads it to
check the images exist before an upgrade. And the list is only as complete as the operator author
made it, which is why KCS 7120074 recommends `full: true` in oc-mirror when images go missing.

## OLM v1 (ClusterExtension)

Nothing in the *Extensions* docs (4.19, 5.0) describes an image preflight for OLM v1 either. It
unpacks the bundle image and applies the manifests, and the operator and operand images are pulled
when the Deployments roll out.

## Tool

The implemented check is `python3 -m preflight.olm_preflight` in [`preflight/`](preflight/). It
computes the classic OLM hop path from `replaces`, `skips`, and `skipRange`; checks the catalog
image plus every hop's bundle and `relatedImages`; and reports package and GVK dependencies. It
supports local inputs or read-only `--from-cluster` discovery, and `--check-blobs` adds config and
layer-blob existence checks without downloading layers.

For the tested `web-terminal` 1.16.0 to 1.17.2 example, the hops are 1.16.1, 1.16.2, 1.16.3,
1.17.0, 1.17.1, and 1.17.2. The deduplicated check covers 25 images including the catalog image and
reports the `devworkspace-operator >=0.6.0` package dependency (local live test recorded in
[preflight-tools-plan.md](preflight-tools-plan.md), status for batch 3). See the
[classic OLM usage guide](preflight/docs/olm.md).

## Recommended controls for air-gapped clusters

These are recommendations built on the documented mechanisms, not documented procedures:

1. **Use `installPlanApproval: Manual`** on Subscriptions. The docs recommend it so admins can
   review an upgrade before approving (*Operators* 4.20, §3.2.3). That pause is where your own
   image check fits.
2. **Before approving, check images against the mirror.** Run
   `python3 -m preflight.olm_preflight`; see the [tool section](#tool) and
   [usage guide](preflight/docs/olm.md). If anything is absent, do not approve the InstallPlan.
3. **Mirror the full upgrade path.** Include every intermediate bundle OLM will step through (via
   `replaces`/`skips`), not just the channel head. Keep both the installed and the target versions
   in the same catalog, and keep the CatalogSource name unchanged (KCS 7128211).
4. **Treat oc-mirror's own output as a gate.** Check `--dry-run` / `missing.txt` and look for
   operators flagged as incomplete (*Disconnected environments* 4.20, §5.7–5.8). oc-mirror still
   writes IDMS/ITMS files when some images fail.

## Sources

- *Operators*, OCP 4.20, §2.2.2.2.3 (`olm.bundle` schema), §2.4.3.1 (OLM install and upgrade
  workflow), §3.2.3 (approval strategy), §4.3.3 (Refreshing failing subscriptions), §4.9.6
  (Accessing images for Operators from private registries)
- *Disconnected environments*, OCP 4.20, §5.7–5.8
- *Extensions* (OLM v1), OCP 4.19 and 5.0
- KCS 7058183: ODF Operator installation failed with bundle unpacking failed in disconnected
  environment
- KCS 7071416: AAP Operator installation failed with bundle unpacking failed in disconnected
  environment
- KCS 7093240: Bundle unpacking failed due to DeadlineExceeded installing operators in OpenShift 4
- KCS 7119689: MetalLB operator upgrade stuck with ImagePullBackOff, manifest unknown
- KCS 5515251: Workaround for "Manifest Unknown" error in restricted network environments
- KCS 7120074: In OpenShift 4 disconnected, oc-mirror does not download all the images
- KCS 7128211: OpenShift Data Foundation upgrade in disconnected environment with oc-mirror
