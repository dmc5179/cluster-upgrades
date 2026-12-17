# Shared image preflight core

This Python 3.9+ standard-library package parses OpenShift
`ImageDigestMirrorSet`, `ImageTagMirrorSet`, and legacy
`ImageContentSourcePolicy` resources, resolves image pullspecs to ordered mirror
candidates, and checks manifests without pulling layers.

Run the generic checker with either explicit images or a line-oriented file:

```console
python3 -m preflight.check_images --idms mirrors.yaml \
  --authfile pull-secret.json --image quay.io/example/app@sha256:...
python3 -m preflight.check_images --idms mirrors.yaml \
  --images-file images.txt --json results.json
```

For each candidate, the checker gives skopeo a temporary strict
`containers-registries.conf` remap and inspects the **original source name**.
Unlike the fallback-style configuration rendered on a node, this cannot fall
back to an Internet-accessible source and conceal an absent mirror image. For a
multi-architecture index, the selected OS/architecture child manifest is
inspected separately through the same strict remap.

OpenShift release-upgrade preflight usage is documented in [docs/ocp.md](../docs/ocp.md).

Classic OLM operator-upgrade preflight usage is documented in [docs/olm.md](../docs/olm.md).

## Blob check (`--check-blobs`)

The optional `--check-blobs` check proves that the selected platform manifest's
config and distributable layer blobs exist in the same mirror repository as the
manifest. It sends one concurrent `HEAD` request per unique blob, never a blob
`GET`, so it still does not download layers. A full OpenShift payload can require
a few thousand requests. HTTP redirects to object storage count as present and
are not followed. Environment proxies are honoured like `skopeo`; plain-HTTP
credentials are visible to the proxy, while HTTPS uses a CONNECT tunnel. Any
3xx is treated as present (an accepted risk: a misconfigured proxy login
redirect can mask a missing blob), and authfile lookup matches exact host:port.

Registry Bearer and Basic challenges use credentials from `--authfile`; tokens
and credentials are never reported. Bearer credentials are sent only to HTTPS
token realms, unless the realm host was explicitly allowed with
`--insecure-host`; token realms using other URL schemes are refused. TLS uses
the system trust store by default.
Use `--ca-file CA.pem` to add a CA bundle, or `--insecure-host HOST` for an
unverified HTTPS check with plain-HTTP fallback. The check is off by default.
