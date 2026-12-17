# Batch 0 spike results (2026-12-16)

Tools: `oc` 4.22.18, `skopeo` 1.22.4, `opm` (local), on Fedora 44, connected to the internet.

## 0.1 Language and layout

- Python 3, stdlib only (decided 2026-12-16). Calls `oc`, `opm` and `skopeo` as subprocesses.
- Code lives in this `preflight/` directory: package `preflight/`, tests in `tests/`, test data in
  `tests/fixtures/`.

## 0.2 skopeo mirror behaviour

Files: `spikes/fallback.conf`, `spikes/strict.conf`. Image:
`quay.io/openshift-release-dev/ocp-release@sha256:e753f017d635ed0d1f9a2c11e2a4737da00d6752851c488eb048ce2a04f5c0ce`
(4.22.25 x86_64), with the mirror set to an unresolvable host.

| Mode | registries.conf shape | Result |
|---|---|---|
| Fallback (what IDMS renders on nodes) | `location = <source>`, `[[registry.mirror]] location = <mirror>` | Tried the mirror, then **quietly fetched from quay.io**; exit 0. Hides missing images whenever the source is reachable. |
| Strict remap | `prefix = <source>`, `location = <mirror>` | Tried only the mirror; exit 1. No fallback. |

Conclusions:

- The checker must use **strict remap** by default. Where an IDMS lists several mirrors for one
  source, generate one strict config per mirror and try them in order; the image passes if any
  mirror has it. This is the same "any mirror" logic the nodes use, without the source fallback.
- The hidden global flag `skopeo --registries-conf <file>` works: skopeo loads exactly that file
  (a missing path is a fatal error). `CONTAINERS_REGISTRIES_CONF` did not take effect in a quick
  test, so don't rely on it.
- Always pass `--no-tags`; tag listing ignores mirrors and fails in an air gap (KCS 7149541).
- A strict remap also applies to tag references, which matters for catalog images referenced by
  tag (ITMS).
- The 4.22.25 release image is a single-architecture `manifest.v2` (not a manifest list). The
  checker still has to handle manifest lists (for example multi-arch operator images): `--raw`
  returns the list, and the child for the cluster's architecture must be checked too.

## 0.3 Getting the target release digest

- Connected (done here): `skopeo inspect --no-tags --format '{{.Digest}}' docker://quay.io/openshift-release-dev/ocp-release:4.22.25-x86_64`
  returned `sha256:e753f017d635ed0d1f9a2c11e2a4737da00d6752851c488eb048ce2a04f5c0ce`.
- Inside the enclave, the same command against the mirrored release tag (oc-mirror v2 default
  repository `<mirror>/openshift/release-images:4.22.25-x86_64`) gives the digest without
  contacting Red Hat. Mirroring by digest keeps digests unchanged.
- Cross-check: the release-signature ConfigMap oc-mirror generates has a `binaryData` key
  `sha256-<digest>-1`. The digest found by tag must match a signature, or the CVO rejects the
  update (KCS 7006404).
- `oc adm release info --pullspecs -o json <digest ref>` saved to
  `tests/fixtures/ocp/release-4.22.25-x86_64.json`: version 4.22.25, **191** component images, all
  in `quay.io/openshift-release-dev/ocp-v4.0-art-dev`.

## Test data saved

- `tests/fixtures/ocp/release-4.22.25-x86_64.json`: payload listing for 4.22.25 x86_64.
- `tests/fixtures/olm/web-terminal-v4.22-catalog.json`: `/configs/web-terminal/catalog.json` from
  `registry.redhat.io/redhat/redhat-operator-index:v4.22` (extracted 2026-12-16). Expected path
  from 1.16.0 to the head: 1.16.1, 1.16.2, 1.16.3, 1.17.0, 1.17.1, 1.17.2.
