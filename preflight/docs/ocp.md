# OpenShift release-upgrade image preflight

`preflight.ocp_preflight` verifies that a target OpenShift release image and every
component image in its payload exist in the configured mirrors. It inspects
manifests without pulling layers. Each mirror is tried through a strict
`containers-registries.conf` remap, so an accessible source registry cannot hide
a missing mirror image.

This check assumes that the upgrade edge and target version are otherwise
supported and valid.

## Usage

```console
python3 -m preflight.ocp_preflight \
  --to-image quay.io/openshift-release-dev/ocp-release@sha256:<digest> \
  --to-version 4.22.25 \
  --idms working-dir/cluster-resources/idms-oc-mirror.yaml \
  --signatures-dir working-dir/cluster-resources \
  --authfile pull-secret.json \
  --insecure-host mirror.example:8443 \
  --json preflight-4.22.25.json
```

`--idms` is repeatable and accepts `ImageDigestMirrorSet`,
`ImageTagMirrorSet`, and legacy `ImageContentSourcePolicy` resources. Use
`--from-cluster` to read those resources from the current kubeconfig. It may be combined with
repeatable `--idms` files: cluster rules come first, file-only sources are added, and mirrors for a
shared source are appended in file order with duplicates removed.
Cluster mode also reads release-signature ConfigMaps and reports the current
ClusterVersion and the Upgradeable, Failing, and Progressing conditions. Every
cluster command is read-only.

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

`--arch` defaults to `amd64`; `x86_64` is accepted as an alias. Use
`--release-info-json` with previously saved `oc adm release info --pullspecs -o
json` output when the release metadata must be supplied offline. `--oc` and
`--skopeo` select alternate executable paths.

## What it checks

1. A tag target is resolved to a digest through its tag mirror rule. A target
   already expressed by digest is used directly.
2. The release image manifest is checked through digest mirror rules.
3. The command creates one temporary IDMS from all loaded digest rules and runs
   `oc adm release info --idms-file=... --pullspecs -o json` against the digest
   reference. The generated file is temporary and is not applied to the cluster.
4. Every image from `references.spec.tags[].from.name` is checked. Multi-arch
   indexes must contain the requested platform child, and that child manifest is
   checked separately.
5. If `--signatures-dir` or `--from-cluster` is used, a release-signature
   ConfigMap must contain a `binaryData` key named
   `sha256-<target-hex-digest>-<number>`.

If neither signature source is selected, the report says `signature not
checked`; that state does not fail the preflight.

## Blob check (`--check-blobs`)

Add `--check-blobs` to prove that every config and distributable layer referenced
by each selected platform manifest exists in the mirror repository. The command
sends one concurrent `HEAD` per unique blob and never downloads layer content.
A full OCP payload commonly costs a few thousand additional registry requests.
Foreign and nondistributable layers are skipped; a redirect to object storage is
accepted as proof of presence without following it. Environment proxies are
honoured like `skopeo`; plain-HTTP credentials are visible to the proxy, while
HTTPS uses a CONNECT tunnel. Any 3xx is treated as present (an accepted risk: a
misconfigured proxy login redirect can mask a missing blob), and authfile lookup
matches exact host:port.

Bearer and Basic registry challenges use the matching `--authfile` credentials.
Bearer credentials are sent only to HTTPS token realms, unless the realm host
is explicitly allowed with `--insecure-host`; other realm schemes are refused.
TLS is verified with the system trust store; `--ca-file CA.pem` adds a CA bundle,
and `--insecure-host HOST` permits unverified HTTPS with plain-HTTP fallback.
The option is disabled by default, so the normal manifest-only behavior is
unchanged.

## oc-mirror v2 example: 4.22.10 to 4.22.25

After mirroring the 4.22.25 release with oc-mirror v2, retain the generated
cluster resources. The mirror rules are typically in
`working-dir/cluster-resources/idms-oc-mirror.yaml`; release-signature ConfigMap
YAML or JSON files are in the same `working-dir/cluster-resources` tree.

```console
python3 -m preflight.ocp_preflight \
  --to-image quay.io/openshift-release-dev/ocp-release@sha256:e753f017d635ed0d1f9a2c11e2a4737da00d6752851c488eb048ce2a04f5c0ce \
  --to-version 4.22.25 \
  --idms working-dir/cluster-resources/idms-oc-mirror.yaml \
  --signatures-dir working-dir/cluster-resources \
  --authfile pull-secret.json \
  --workers 16 \
  --json preflight-4.22.25.json
```

The human report names every non-present image and its final diagnostic. The
JSON report contains the resolved target, release metadata, counts, individual
results, signature status, and (in cluster mode) ClusterVersion information.

## Exit codes

- `0`: all release and payload manifests are present, and the signature is
  present or was not requested.
- `1`: an image is definitely missing, lacks a mirror rule, lacks the requested
  platform, or the requested release signature is missing.
- `2`: invalid input, an external tool/configuration failure, a version mismatch,
  or image checks produced only indeterminate `error` failures such as auth,
  TLS, DNS, connection, or timeout errors.

## Local negative test

Run `timeout 600 bash tests/harness/run_negative.sh` from the repository root. The test uses a
local registry to prove strict remapping, missing-manifest and missing-blob handling, and registry
authentication. The release payload listing comes from a saved fixture.
