# Classic OLM operator-upgrade image preflight

This command predicts the bundles that classic Operator Lifecycle Manager (OLM) can install while
upgrading one Subscription, gathers each bundle image and every `relatedImages[].image`, and checks
their manifests through strict IDMS/ITMS/ICSP remaps. It does not pull image layers and it only reads
cluster resources.

## Offline catalog input

Use an already-extracted FBC JSON file or directory:

```console
python3 -m preflight.olm_preflight \
  --catalog-file tests/fixtures/olm/web-terminal-v4.22-catalog.json \
  --package web-terminal --channel fast --from-version 1.16.0 \
  --dependency-version devworkspace-operator=0.30.0 \
  --idms cluster-mirrors.yaml --authfile pull-secret.json
```

FBC JSON may be an array, newline-delimited objects, or concatenated objects. When a catalog path
contains YAML, the command invokes `opm render <directory> -o json`; it does not implement a YAML
parser. `--no-check` prints the path and image count without invoking `skopeo`.

With `--catalog-image`, the command first uses `oc image extract` for `/configs/<package>/`. The
reference should be the actual pullable CatalogSource image. A source tag can instead be supplied
with an ITMS file; the first matching tag mirror is used. If package extraction produces no files,
the command warns and falls back to `opm render` of the image, which pulls the full index.

## Path selection

For channel entries `X` and `E`, `E` upgrades from `X` when any of these is true:

- `E.replaces` names `X`;
- `E.skips` contains `X`; or
- `X`'s bundle version satisfies `E.skipRange`.

The channel head is an entry from which no other entry declares such an upgrade. If malformed data
has several heads, the command warns and selects the highest semantic version. At each hop it picks
the highest-version entry that upgrades from the current entry. An equal-version tie favors the
entry nearest the head along `replaces`. Cycles and unreachable requested targets are errors.

This is a focused, deterministic approximation of classic OLM. Real OLM dependency resolution can
consider other CatalogSources, source priority, installed APIs, constraints, and cluster state not
represented by one FBC package. Package dependency handling here compares
`olm.package.required.versionRange` with explicitly supplied or discovered installed CSV versions.
With `--check-dependency-upgrades`, an unsatisfied dependency found in the same catalog is followed
to the head of its default channel and those images are added; this is intentionally simpler than
OLM's resolver. Required GVKs are reported, not resolved.

For a conservative inventory, `--all-between` ignores graph reachability and checks every channel
bundle whose semantic version is greater than the starting version and at most the target (the
channel head by default). This can overestimate what OLM installs, but is useful when a catalog's
graph behavior is uncertain.

## Cluster-derived input

```console
python3 -m preflight.olm_preflight --from-cluster \
  --subscription web-terminal --namespace openshift-operators \
  --authfile pull-secret.json
```

Cluster mode reads the Subscription, its CatalogSource, mirror-set resources, CSVs in the
Subscription namespace, and a referenced InstallPlan. An unapproved plan's CSV names are shown as
`pending InstallPlan (next hop)`. All cluster operations are `oc get`; the command never approves a
plan or changes cluster state. `--catalog-file` can be added to use saved FBC content while retaining
the cluster-derived package, channel, installed CSV, catalog image, mirrors, and dependency versions.

For a pending manual InstallPlan, the image path starts with that plan's legal target CSV, then
resolves from that CSV to the requested target (the channel head by default). This reflects what
approval installs now, even when a newer catalog entry has become the preferred next hop. Use
`--ignore-installplan` to resolve directly from the installed CSV as before. Human and JSON reports
state which path was selected and why.

## Permissions for a read-only account

The built-in `cluster-reader` role covers ClusterVersion, Subscriptions, CatalogSources,
InstallPlans, CSVs, and the release-signature ConfigMaps in `openshift-config-managed`. It does not
allow the mirror-rule reads. Add `get` and `list` for `imagedigestmirrorsets` and
`imagetagmirrorsets` in API group `config.openshift.io`, and `imagecontentsourcepolicies` in API
group `operator.openshift.io`. Alternatively, pass oc-mirror's generated IDMS/ITMS files with
repeatable `--idms`; a forbidden cluster kind produces a warning and the tool continues with the
other readable kinds and supplied files.

If all three cluster mirror-rule reads are forbidden, `--idms` is required. A `cluster-reader`
account also cannot read the cluster pull secret, so provide a registry auth file explicitly with
`--authfile`.

## All-Subscriptions survey

```console
python3 -m preflight.olm_preflight --from-cluster --all-subscriptions \
  --namespace openshift-operators --no-check --json olm-survey.json
```

Survey mode batch-reads Subscriptions, CatalogSources, InstallPlans, and CSVs, then reports each
Subscription's installed/current CSV, pending unapproved InstallPlan CSVs, predicted next hop, and
path to the channel head. It compares the prediction with the pending plan, then `currentCSV`, or
requires an empty path for an up-to-date Subscription. Legal older pending targets are reported as
`STALE-INSTALLPLAN`, and a legal older `currentCSV` as `STALE-CURRENTCSV`; neither is a mismatch or
causes a nonzero survey exit by itself. Other results are `MATCH`, `MISMATCH`, or `UNKNOWN`.
Omit `--namespace` for all namespaces. `--catalog-dir DIR` reads pre-extracted `DIR/<package>/`
content; otherwise each needed package is extracted once per catalog image. `--no-check` skips all
image checks; without it, each path is checked using cluster mirror rules merged cluster-first with
any `--idms` files.

All package subprocesses that invoke `oc` pass through a read-only guard. It permits only `oc get`,
`oc adm release info`, `oc image extract/info`, `oc version`, and `oc whoami`; all other verbs are
refused before a subprocess can start. The survey never approves an InstallPlan or changes cluster
state.

## Worked web-terminal example

For `web-terminal` in the 4.22 `fast` channel, starting at `1.16.0`, the graph resolves:

```text
web-terminal.v1.16.1
web-terminal.v1.16.2
web-terminal.v1.16.3
web-terminal.v1.17.0
web-terminal.v1.17.1
web-terminal.v1.17.2
```

Each bundle requires `devworkspace-operator >=0.6.0` and two GVKs. A discovered or supplied
devworkspace version of `0.30.0` satisfies that package range. The check includes all six bundle
images, their deduplicated related images, and (when supplied) the catalog image itself. A missing
image is printed under every hop that needs it.

## Exit codes and JSON

- `0`: all checked images are present, or `--no-check` was used.
- `1`: at least one image is missing, has no mirror rule, or lacks the requested platform.
- `2`: catalog, graph, configuration, subprocess, or checker error.

`--json OUT` writes package/channel/path metadata, dependencies, required GVKs, image-to-hop
ownership, per-image results, the pending InstallPlan, and status counts.

## Blob check (`--check-blobs`)

Add `--check-blobs` to prove that every config and distributable layer referenced
by each selected platform manifest exists in the same mirror repository. It
sends one concurrent `HEAD` per unique blob and never downloads layer content.
Large inventories can add thousands of registry requests. Foreign and
nondistributable layers are skipped, and redirects to object storage count as
present without being followed. Environment proxies are honoured like `skopeo`;
plain-HTTP credentials are visible to the proxy, while HTTPS uses a CONNECT
tunnel. Any 3xx is treated as present (an accepted risk: a misconfigured proxy
login redirect can mask a missing blob), and authfile lookup matches exact
host:port.

Bearer and Basic challenges use credentials from `--authfile`. TLS uses the
system trust store by default. Bearer credentials are sent only to HTTPS token
realms, unless the realm host is explicitly allowed with `--insecure-host`;
other realm schemes are refused. `--ca-file CA.pem` adds a CA bundle, while
`--insecure-host HOST` permits unverified HTTPS with plain-HTTP fallback. The
option is off by default and does not change normal manifest-only checks.

## Local negative test

Run `timeout 600 bash tests/harness/run_negative.sh` from the repository root. The test uses a
local registry to prove strict remapping, missing-manifest and missing-blob handling, and registry
authentication. The release payload listing comes from a saved fixture.
