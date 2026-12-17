# Disconnected upgrade image preflight

These tools verify mirrored images before an OpenShift Container Platform or classic Operator
Lifecycle Manager (OLM) upgrade. They are intended for air-gapped clusters: neither the Cluster
Version Operator nor OLM checks that every required image is available in the mirror before an
upgrade begins. Run the preflight on a host inside the enclave, using the same mirror resources and
registry credentials that the cluster uses.

The tools inspect manifests and selected-platform child manifests without pulling image layers.
They use Python's standard library only: no pip packages or Podman are required.

## Requirements

- Python 3.9 or newer
- `oc`, `skopeo`, and `opm` on `PATH`
- The generated IDMS/ITMS/ICSP resources and an authfile that can read the mirror
- Network access from the preflight host to the enclave's mirror registry

Run commands from this `preflight/` directory so Python finds the local package.

## OpenShift release preflight

This example checks a planned 4.22.10 to 4.22.25 update using oc-mirror v2 output. The ITMS resolves
the release tag, the IDMS resolves its digest and payload images, and the signature directory is
searched for the generated release-signature ConfigMap.

```console
python3 -m preflight.ocp_preflight \
  --to-image quay.io/openshift-release-dev/ocp-release:4.22.25-x86_64 \
  --to-version 4.22.25 \
  --idms working-dir/cluster-resources/idms-oc-mirror.yaml \
  --idms working-dir/cluster-resources/itms-oc-mirror.yaml \
  --signatures-dir working-dir/cluster-resources \
  --authfile pull-secret.json \
  --json preflight-4.22.25.json
```

The command checks the release image, all component images in the release payload, the requested
platform for multi-architecture images, and the signature when one is supplied. It assumes the
4.22.10 to 4.22.25 update edge has been validated separately.

## Classic OLM preflight

This example computes and checks the complete `web-terminal` path from 1.16.0 through 1.17.2 in the
`fast` channel of the OpenShift 4.22 Red Hat catalog.

```console
python3 -m preflight.olm_preflight \
  --catalog-image registry.redhat.io/redhat/redhat-operator-index:v4.22 \
  --package web-terminal \
  --channel fast \
  --from-version 1.16.0 \
  --to-version 1.17.2 \
  --idms working-dir/cluster-resources/idms-oc-mirror.yaml \
  --idms working-dir/cluster-resources/itms-oc-mirror.yaml \
  --authfile pull-secret.json \
  --json preflight-web-terminal.json
```

The command emulates the classic OLM `replaces`, `skips`, and `skipRange` path, then checks the
catalog image plus each hop's bundle and `relatedImages`. It also reports package and GVK
dependencies.

## Generic image check

Use the shared checker for any source pull specs covered by the supplied mirror resources. Put one
image per line in `images.txt`.

```console
python3 -m preflight.check_images \
  --idms working-dir/cluster-resources/idms-oc-mirror.yaml \
  --idms working-dir/cluster-resources/itms-oc-mirror.yaml \
  --images-file images.txt \
  --authfile pull-secret.json \
  --json image-results.json
```

## Offline and cluster-derived input

Offline mode takes local mirror resources, catalog data, and signatures. It does not require a
cluster connection. The examples above are offline except that catalog extraction reads the
mirrored catalog registry.

For OCP or OLM, `--from-cluster` reads the current kubeconfig and merges cluster mirror rules with
any `--idms` files. OCP mode reads mirror resources, release signatures, and ClusterVersion conditions. OLM mode also
requires `--subscription` and `--namespace`; it reads the Subscription, CatalogSource, CSVs, and a
referenced InstallPlan. Cluster commands are read-only (`oc get`); the tools never start an upgrade,
approve an InstallPlan, or change cluster state.

For a read-only account, `cluster-reader` covers ClusterVersion, Subscriptions, CatalogSources,
InstallPlans, CSVs, and the signature ConfigMaps in `openshift-config-managed`, but not IDMS, ITMS,
or ICSP mirror rules. Grant the additional `get`/`list` permissions described in the usage docs or
pass oc-mirror's IDMS/ITMS files with `--idms`. The account also cannot read the cluster pull secret;
pass registry credentials with `--authfile`.

To survey every classic OLM Subscription with batched reads, use `--from-cluster
--all-subscriptions`; add `--namespace NS` to limit Subscriptions or `--catalog-dir DIR` for
pre-extracted per-package catalog content. The report compares each predicted next hop with OLM's
pending InstallPlan or current CSV. A central command guard refuses every `oc` invocation outside
the read-only `get`, release-info, image-info/extract, version, and whoami allowlist before execution.

## Strict mirror checks

OpenShift renders an IDMS as fallback-style `registries.conf`: if a mirror misses, a connected host
can silently pull from the source registry. That would hide exactly the gap this preflight is meant
to detect. The tools instead give `skopeo` a temporary strict `--registries-conf` remap for each
mirror candidate and use `--no-tags`. There is no source-registry fallback.

By default, a check proves only that the manifest, configuration metadata, and selected-platform
manifest can be inspected. Add `--check-blobs` to send `HEAD` requests for every config and
distributable layer blob in the selected platform. It still never downloads layers, but a full OCP
payload can require thousands of registry requests.

## Exit codes and image statuses

| Exit | Meaning | Image statuses |
|---:|---|---|
| 0 | Every requested check passed. | `present` |
| 1 | At least one definite mirror-content gap was found. | `missing`, `blob-missing`, `no-mirror-rule`, `platform-missing` |
| 2 | Input, configuration, external-tool, authentication, TLS, DNS, connection, timeout, catalog, or graph failure prevented a definite result. | `error` |

For the OCP command, a requested but missing release signature also exits 1. OLM `--no-check` exits
0 after reporting the computed path and inventory without invoking `skopeo`.

## Testing

Run the unit suite and local negative harness from this directory:

```console
python3 -m unittest discover -s tests
timeout 600 bash tests/harness/run_negative.sh
```

Live registry tests are opt-in and require an explicitly supplied authfile:

```console
PREFLIGHT_LIVE=1 PREFLIGHT_AUTHFILE=/path/to/pull-secret.json \
  python3 -m unittest discover -s tests
```

## Known limits and accepted risks

- The OLM path is a deterministic approximation of classic OLM. OLM v1 `ClusterExtension` is not
  supported, and the real resolver can consider additional catalogs, APIs, priorities, constraints,
  and cluster state.
- Checks are manifest-only by default; use `--check-blobs` when blob completeness must be proved.
- Blob checks treat any HTTP 3xx response as present without following it. This accepts object-store
  redirects but risks treating a misconfigured proxy login redirect as success.
- Environment proxy variables are honoured. Plain-HTTP registry credentials are visible to the
  proxy; HTTPS uses a CONNECT tunnel.
- The tools verify image availability, not upgrade-edge support, cluster health, or upgrade safety.

See [OpenShift usage](docs/ocp.md), [classic OLM usage](docs/olm.md), and the measured
[spike results](SPIKES.md) for implementation details and evidence.
