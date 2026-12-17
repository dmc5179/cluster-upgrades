# Plan: image preflight checks for OpenShift and OLM upgrades

Status: proposed, 2026-12-16. Nothing is built yet; each batch needs approval before it starts.

Background: [openshift-upgrade-preflight-checks.md](openshift-upgrade-preflight-checks.md) and
[olm-operator-upgrade-preflight-checks.md](olm-operator-upgrade-preflight-checks.md). Neither the
Cluster Version Operator nor OLM checks that images are in the mirror before an upgrade, so these
tools do it beforehand, from a host inside the enclave.

## Reference scenarios (used for building and testing; the tools stay generic)

### OpenShift

- Cluster on 4.22.10, upgrading to 4.22.25. The upgrade edge was already confirmed in the update
  graph, so the tool doesn't check edges.

### OLM

- Catalog `registry.redhat.io/redhat/redhat-operator-index:v4.22`, package `web-terminal`, channel
  `fast` (the only channel and the default), installed version 1.16.0.
- I extracted only `/configs/web-terminal/catalog.json` from the index (2026-12-16) with
  `oc image extract --path`. That took seconds and didn't pull the whole index.
- **Target: `web-terminal.v1.17.2`**, the `fast` channel head. The direct next version is 1.16.1.
- The channel is a strict `replaces` chain with no `skips` or `skipRange` from 1.16.0 onward. OLM
  therefore steps through every intermediate bundle, and each must be mirrored:

  `1.16.0 → 1.16.1 → 1.16.2 → 1.16.3 → 1.17.0 → 1.17.1 → 1.17.2`

- Each bundle has 5 `relatedImages`: the bundle, the operator (`web-terminal-rhel9-operator`),
  `web-terminal-exec-rhel9` and `web-terminal-tooling-rhel9`.
- Every bundle requires the package `devworkspace-operator >=0.6.0` (`olm.package.required`) and
  DevWorkspace GVKs (`olm.gvk.required`). The OLM tool has to report and check dependencies, not
  only the named package.

## Design

Two command-line tools share one core. The preferred language is Python 3 (stdlib only), shelling
out to `oc`, `opm` and `skopeo`. It's real logic: graph walking, YAML parsing, parallel checks and
reports. Nothing pulls image layers.

### Shared core

1. **Mirror config.** Turn IDMS/ITMS YAML (multi-document, as oc-mirror writes it) into a
   `registries.conf`, or use the cluster's own `/etc/containers/registries.conf` from a node
   (`oc debug node/... -- chroot /host cat ...`).
2. **No-fallback mode.** By default, `[[registry.mirror]]` falls back to the source registry when
   the mirror misses. That hides a gap whenever the source is reachable. Strict mode writes each
   source as `location = <mirror>`, a remap with no fallback, and tries each mirror in turn. Spike
   S0 confirms the exact behaviour.
3. **Image checker.** Run `skopeo --registries-conf <f> inspect --no-tags --raw` in parallel over a
   list of source pull specs. For a manifest list, also check the child manifest for the cluster's
   architecture. Optional deep mode HEADs every config and layer blob against the mirror (`/v2/`
   API with the pull secret), because a manifest can exist while blobs are missing.
4. **Report.** Readable summary plus JSON (`image, source, resolved_mirror, status, error`).
   Exit codes: 0 all present, 1 missing images, 2 tool or config error.

### `ocp-upgrade-preflight`

Inputs: target release (digest pull spec preferred, or version plus mirror repo), IDMS file(s) or
`--from-cluster`, pull secret, architecture.

1. Resolve the target to a release digest, from the mirror tag or oc-mirror's output.
2. Check the release image itself is in the mirror.
3. List the payload: `oc adm release info --idms-file=... --pullspecs -o json`.
4. Check every component image through the core.
5. Cluster mode (`oc` logged in): check a release-signature ConfigMap exists for the target digest
   in `openshift-config-managed` (label `release.openshift.io/verification-signatures`). Check the
   cluster's IDMS/ICSP covers every source repository in the payload. Report `Upgradeable` /
   `Failing` conditions for context only.

### `olm-upgrade-preflight` (generic for any Red Hat or FBC-based operator)

Inputs: catalog image (source or mirror reference), package, channel, from-version, to-version
(default: channel head), IDMS/ITMS, pull secret. Cluster mode takes these from the Subscription
(`spec.channel`, `spec.source`, `status.installedCSV`), the CatalogSource image and a pending
InstallPlan.

1. Extract `/configs/<package>/` from the catalog with `oc image extract --idms-file`. Fall back to
   `opm render` for catalogs with a different layout.
2. Build the channel graph from `olm.channel` entries: `replaces`, `skips`, `olm.skipRange`.
   Compute the hops OLM would take from the installed CSV to the target. At each step, take the
   newest entry that replaces, skips or skipRange-covers the current one.
3. For each bundle on the path, collect the bundle image and all `relatedImages`. Optional deep
   mode extracts the bundle's CSV and adds any images it references that aren't in
   `relatedImages` (Deployment containers, `RELATED_IMAGE_*` env vars).
4. Dependencies (`olm.package.required`): compare with what's installed in cluster mode, or report
   them in offline mode. Optionally resolve the dependency's own upgrade path from the same catalog
   and check it too.
5. Check the catalog image itself, then every collected image, through the core. Report per hop,
   so it's clear which step of the upgrade would break.
6. OLM v1 (`ClusterExtension`): later and optional. Same graph logic; inputs come from the
   ClusterExtension and ClusterCatalog.

## Batches

Effort: S is under half a day, M is about 1 day, L is 2 or more days of work, whether done by an
agent or by hand.

Delegation follows the global rules: Codex by default for coding; opencode only for Jira/Drive
work or if Codex isn't available. Every delegated task gets a runnable acceptance check.

| Batch | Item | Effort | Done by | Live cluster | Acceptance check |
|---|---|---|---|---|---|
| **0: Spikes and decisions** | 0.1 Confirm language (Python, recommended) and repo layout | S | Claude | No | Decision recorded in AGENTS.md |
| | 0.2 Spike: skopeo strict remap vs mirror fallback; manifest-list child check; hidden `--registries-conf` vs `registries.conf.d` | S | Claude | No | Saved command output showing that strict mode fails on an image missing from the mirror |
| | 0.3 Spike: how to get the 4.22.25 digest inside the enclave (mirror tag, oc-mirror results, signature ConfigMap) | S | Claude | No | Documented command that returns the digest |
| **1: Shared core** | 1.1 IDMS/ITMS → `registries.conf` converter, strict and fallback modes | M | Codex (`/codex-delegate`) | No | Unit tests on sample oc-mirror v2 IDMS/ITMS; `registries.conf` compared against expected file |
| | 1.2 Parallel image checker, JSON and summary reports, exit codes | M | Codex | No | Unit tests with a fake `skopeo`; real run against registry.redhat.io with an identity config passes |
| | 1.3 Optional deep blob check | M | Codex | No | Test against a local registry with a deleted blob reports it missing |
| **2: OpenShift preflight** | 2.1 Offline mode: release resolution, payload listing via `oc adm release info --idms-file`, core check | M | Codex | No | Saved 4.22.25 `--pullspecs` fixture yields the expected image count; connected run passes |
| | 2.2 Cluster mode: signature ConfigMap, IDMS coverage, conditions | M | Codex | Read-only `oc` against a cluster | Tests against recorded `oc get -o json` fixtures |
| **3: OLM preflight** | 3.1 Catalog extraction (`oc image extract --path`, `opm render` fallback) | S | Codex | No | Extracts web-terminal from the v4.22 index via `--idms-file` |
| | 3.2 Upgrade-path resolver (replaces, skips, skipRange) | L | Codex, plus review by Claude | No | Test: web-terminal fixture gives the 6-hop path to 1.17.2; synthetic graphs for skips/skipRange; a second real package from the same index that uses `skipRange` |
| | 3.3 Image collection per hop, dependency reporting, optional CSV deep scan | M | Codex | No | web-terminal path yields 7 bundles × 5 related images (deduplicated) plus the devworkspace dependency in the report |
| | 3.4 Cluster mode: Subscription, CatalogSource, pending InstallPlan | M | Codex | Read-only `oc` against a cluster | Tests against recorded fixtures |
| **4: Local negative testing** | 4.1 Small local mirror registry with deliberately partial content, upstream unreachable; prove both tools catch missing images | M | Claude (Codex for scripts) | No | Both tools exit 1 and name exactly the images that were left out |
| **5: Live cluster validation** | 5.1 Disconnected 4.22.10 cluster with mirror registry; oc-mirror 4.22.25 and web-terminal 1.16.0–1.17.2 plus devworkspace | L | Claude; long steps in named tmux sessions | **Yes** | oc-mirror finishes; IDMS/ITMS and signatures applied |
| | 5.2 Positive runs of both tools in cluster mode | S | Claude | **Yes** | Both exit 0 |
| | 5.3 Negative runs: remove one payload image and one web-terminal related image from the mirror | S | Claude | **Yes** | Both exit 1 and name the removed images |
| | 5.4 Optional: restore the images, run the real upgrades, confirm they finish (web-terminal with Manual InstallPlan approval) | M | Claude | **Yes, makes changes** | ClusterVersion 4.22.25 `Completed`; web-terminal CSV `v1.17.2` `Succeeded` |
| **6: Docs** | 6.1 README with usage, update findings files and AGENTS.md to-dos | S | Codex draft, Claude final | No | Commands in README run as written |

## Decisions (2026-12-16)

- **Approved:** batches 0, 1–3, 4 and 6.
- **Language:** Python 3, stdlib only.
- **No cluster building.** Don't provision a cluster (batch 5.1 as written is out).
- **No real upgrades:** batch 5.4 is dropped. Batch 5 is preflight runs only.
- **Batch 5 cluster:** an existing connected lab cluster with many operators installed, accessed
  with a read-only ServiceAccount bound to `cluster-reader`. Read-only queries only; never attempt
  an upgrade or approve an InstallPlan there.
- **What batch 5 can prove on a connected cluster:** cluster-mode parsing against real objects
  (ClusterVersion, Subscriptions, CatalogSources, pending InstallPlans, CSVs, signature
  ConfigMaps), and whether the predicted OLM paths match what OLM itself reports (Subscription
  `currentCSV`, pending InstallPlan CSV names) across many operators. Mirror paths can't be
  exercised there; image checks use an identity mirror mapping.

## Status (2026-12-16)

| Batch | Status | Evidence |
|---|---|---|
| 0 Spikes | Done | `preflight/SPIKES.md` |
| 1 Core | Done (Codex `cx-preflight-core-20261216`) | Unit tests; strict remap, error vs missing classification |
| 2 OpenShift tool | Done (Codex `cx-preflight-ocp-20261216`) | Live run vs quay.io: 192/192 images present for 4.22.25 |
| 3 OLM tool | Done (Codex `cx-preflight-olm-20261216`) | Live run vs registry.redhat.io: web-terminal 1.16.0 → 1.17.2, 6 hops, 25/25 present |
| 4 Local negative test | Done (Codex `cx-preflight-negtest-20261216`) | `tests/harness/run_negative.sh`: 5/5 scenarios pass |
| 1.3 Blob check (`--check-blobs`, opt-in) | Done (Codex `cx-preflight-blobs-`, `-blobfix-`, `-httpfixes-20261216`; adversarial review opencode `ses-ocu1-preflight-secreview-20261216`) | Live: 1,098 blob references across the 4.22.25 payload present; harness 13/13; review findings F2, F4–F9 fixed, F1 (env proxies) and F3 (3xx = present) kept as documented accepted behaviour |
| 5 prep: read-only `oc` guard, OCP rule merge, OLM `--all-subscriptions` survey | Done (Codex `cx-preflight-clusterprep-20261216`) | All `oc` calls go through the `preflight/ocrun.py` allowlist (get, version, whoami, adm release info, image extract/info); survey compares predicted next hop with pending InstallPlan / `currentCSV`; 94 unit tests, harness 13/13 |
| 5 Live cluster (read-only, connected lab cluster) | Done (2026-12-17) | Read-only access confirmed with `oc auth can-i`. OLM survey of 17 Subscriptions: 15 MATCH, 2 stale pending InstallPlans (created before newer skipRange bundles reached the catalog). Findings fixed (Codex `cx-preflight-b5fixes-20261216`): `cluster-reader` can't list IDMS/ITMS/ICSP (now warn and continue with `--idms` files); new `STALE-INSTALLPLAN` / `STALE-CURRENTCSV` classifications and InstallPlan-first image path (`--ignore-installplan` to opt out). Forbidden handling confirmed live; connected clusters have no signature ConfigMaps, so the signature check reports missing there. Final reruns (2026-12-17): OCP cluster mode 192/192 present, conditions parsed from a real ClusterVersion (absent `Upgradeable` = nothing blocking; `Failing` without message fixed); survey 15 MATCH, 2 STALE-INSTALLPLAN, 0 MISMATCH |
| 6 Docs | Done (Codex `cx-preflight-docs-20261216`) | `preflight/README.md`; findings files updated |

Unit suite: 100 tests pass, 3 live tests skipped unless `PREFLIGHT_LIVE=1`
(`python3 -m unittest discover -s tests` in `preflight/`).

## Still open

- Whether OLM v1 (ClusterExtension) support is in scope. (1.3 blob check: built as an opt-in
  flag, 2026-12-16.)
- Graceful handling when a read-only account can't list mirror-rule objects (batch 5 finding).
