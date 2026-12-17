#!/usr/bin/env bash
# Fill a manifest_registry.py root with REAL manifests (no layers) for a list of source images,
# stored under their mirror names, skipping any image listed in an omit file.
#
# Usage: populate.sh <root> <images-file> <map-file> [omit-file]
#   images-file: one source pullspec per line (digest or tag refs)
#   map-file:    lines "<source-prefix> <mirror-prefix>", longest prefix wins
#                e.g. "quay.io/openshift-release-dev/ocp-v4.0-art-dev 127.0.0.1:5000/ocp4/openshift4"
#   omit-file:   source pullspecs to leave out (simulates images oc-mirror failed to mirror)
# Env: AUTHFILE (registry credentials for the SOURCE registries), ARCH (default amd64)
set -euo pipefail
root=$1 images=$2 map=$3 omit=${4:-/dev/null}
arch=${ARCH:-amd64}
auth=()
[[ -n ${AUTHFILE:-} ]] && auth=(--authfile "$AUTHFILE")

mirror_repo() {  # source repo -> mirror repo using the longest matching prefix
  local repo=$1 best="" best_m=""
  while read -r src mir; do
    [[ -z $src || $src == \#* ]] && continue
    if [[ $repo == "$src" || $repo == "$src"/* ]] && (( ${#src} > ${#best} )); then
      best=$src best_m=$mir
    fi
  done < "$map"
  [[ -n $best ]] || { echo "no mapping for $repo" >&2; return 1; }
  echo "${best_m}${repo#"$best"}"
}

store() {  # store <mirror repo> <ref> <manifest file>
  local dir="$root/${1#*/}/manifests"   # drop the host part of the mirror repo
  mkdir -p "$dir"
  cp "$3" "$dir/$2"
}

tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
count=0 skipped=0
while read -r ref; do
  [[ -z $ref ]] && continue
  if grep -qxF "$ref" "$omit"; then skipped=$((skipped + 1)); continue; fi
  if [[ $ref == *@* ]]; then repo=${ref%@*} tag=${ref#*@}; else repo=${ref%:*} tag=${ref##*:}; fi
  mrepo=$(mirror_repo "$repo")
  timeout 60 skopeo inspect "${auth[@]}" --no-tags --raw "docker://$ref" > "$tmp"
  store "$mrepo" "$tag" "$tmp"
  # Digest refs are stored by digest; tag refs also need the digest so by-digest lookups work.
  digest="sha256:$(sha256sum "$tmp" | cut -d' ' -f1)"
  store "$mrepo" "$digest" "$tmp"
  # Manifest lists: also store the child for our architecture.
  child=$(jq -r --arg a "$arch" '.manifests[]? | select(.platform.architecture==$a and .platform.os=="linux") | .digest' "$tmp" | head -1)
  if [[ -n $child ]]; then
    timeout 60 skopeo inspect "${auth[@]}" --no-tags --raw "docker://$repo@$child" > "$tmp"
    store "$mrepo" "$child" "$tmp"
  fi
  count=$((count + 1))
done < "$images"
echo "stored $count images, omitted $skipped" >&2
