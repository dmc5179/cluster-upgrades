#!/usr/bin/env bash
set -uo pipefail

source_root=/tmp/preflight-neg
scratch=$(mktemp -d /tmp/preflight-negative.XXXXXX)
registry_pid=

# Invoked by the trap below.
# shellcheck disable=SC2329
cleanup() {
  if [[ -n $registry_pid ]] && kill -0 "$registry_pid" 2>/dev/null; then
    kill "$registry_pid" 2>/dev/null || true
    wait "$registry_pid" 2>/dev/null || true
  fi
  rm -rf -- "$scratch"
}
trap cleanup EXIT INT TERM

failures=0
pass() { printf 'PASS: %s\n' "$1"; }
fail() { printf 'FAIL: %s\n' "$1"; failures=$((failures + 1)); }
diagnose() { tail -5 "$1" 2>/dev/null || true; }

run_expect() {
  local expected=$1 log=$2
  shift 2
  timeout 240 "$@" >"$log" 2>&1
  local actual=$?
  [[ $actual -eq $expected ]]
}

start_registry() {
  python3 tests/harness/manifest_registry.py "$scratch/root" --port 5055 \
    "$@" \
    >"$scratch/registry.log" 2>&1 &
  registry_pid=$!
  timeout 15 bash -c 'until curl -fsS http://127.0.0.1:5055/healthz >/dev/null; do sleep 0.1; done'
}

generate_blob_markers() {
  local manifest repo digest
  while IFS= read -r manifest; do
    if ! jq -e '(.manifests | type) != "array"' "$manifest" >/dev/null; then
      continue
    fi
    repo=${manifest%/manifests/*}
    mkdir -p -- "$repo/blobs"
    while IFS= read -r digest; do
      : > "$repo/blobs/$digest"
    done < <(jq -r '.config.digest, .layers[]?.digest | select(type == "string")' "$manifest")
  done < <(fd -t f . "$scratch/root" | rg '/manifests/')
}

stop_registry() {
  if [[ -n $registry_pid ]]; then
    kill "$registry_pid" 2>/dev/null || true
    wait "$registry_pid" 2>/dev/null || true
    registry_pid=
  fi
}

mirror_manifest() {
  local image=$1 repo ref best='' best_m='' src mir
  if [[ $image == *@* ]]; then
    repo=${image%@*}
    ref=${image#*@}
  else
    repo=${image%:*}
    ref=${image##*:}
  fi
  while read -r src mir; do
    [[ -z $src || $src == \#* ]] && continue
    if [[ $repo == "$src" || $repo == "$src"/* ]] && (( ${#src} > ${#best} )); then
      best=$src
      best_m=$mir
    fi
  done < "$source_root/map.txt"
  [[ -n $best ]] || return 1
  printf '%s/%s/manifests/%s\n' "$scratch/root" "${best_m#*/}${repo#"$best"}" "$ref"
}

delete_manifest_and_aliases() {
  local image=$1 target dir candidate
  target=$(mirror_manifest "$image") || return 1
  [[ -f $target && $target == "$scratch/root/"* ]] || return 1
  dir=${target%/*}
  for candidate in "$dir"/*; do
    [[ -f $candidate ]] || continue
    if cmp -s "$target" "$candidate"; then
      rm -f -- "$candidate"
    fi
  done
}

unique_layer_for_image() {
  local image=$1 target repo_dir digest unique_file
  local -a manifests
  target=$(mirror_manifest "$image") || return 1
  repo_dir=${target%/manifests/*}
  manifests=("$repo_dir"/manifests/sha256:*)
  [[ -f ${manifests[0]} ]] || return 1
  unique_file="$scratch/unique-layers.txt"
  jq -r '.layers[]?.digest | select(type == "string")' "${manifests[@]}" |
    LC_ALL=C sort | uniq -c | awk '$1 == 1 {print $2}' | LC_ALL=C sort > "$unique_file"
  digest=$(comm -12 "$unique_file" <(jq -r '.layers[]?.digest' "$target" | LC_ALL=C sort) |
    sed -n '1p')
  [[ -n $digest ]] || return 1
  printf '%s\n' "$digest"
}

blob_marker() {
  local image=$1 digest=$2 target
  target=$(mirror_manifest "$image") || return 1
  printf '%s/blobs/%s\n' "${target%/manifests/*}" "$digest"
}

ocp_cmd=(python3 -m preflight.ocp_preflight
  --to-image quay.io/openshift-release-dev/ocp-release@sha256:e753f017d635ed0d1f9a2c11e2a4737da00d6752851c488eb048ce2a04f5c0ce
  --idms /tmp/preflight-neg/mirrors.yaml
  --release-info-json tests/fixtures/ocp/release-4.22.25-x86_64.json
  --insecure-host 127.0.0.1:5055)
olm_cmd=(python3 -m preflight.olm_preflight
  --catalog-file tests/fixtures/olm/web-terminal-v4.22-catalog.json
  --catalog-image registry.redhat.io/redhat/redhat-operator-index:v4.22
  --package web-terminal --channel fast --from-version 1.16.0
  --idms /tmp/preflight-neg/mirrors.yaml
  --insecure-host 127.0.0.1:5055)

if [[ ! -d $source_root/root || ! -f $source_root/map.txt || ! -f $source_root/mirrors.yaml ]]; then
  fail "prepared manifest store is available"
  exit 1
fi
if ! timeout 60 cp -a "$source_root/root" "$scratch/root"; then
  fail "manifest store copied to scratch"
  exit 1
fi
if ! generate_blob_markers; then
  fail "blob markers generated in scratch copy"
  exit 1
fi

export HTTPS_PROXY=http://127.0.0.1:9
export HTTP_PROXY=http://127.0.0.1:9
export NO_PROXY=127.0.0.1,localhost
export https_proxy=$HTTPS_PROXY
export http_proxy=$HTTP_PROXY
export no_proxy=$NO_PROXY

if ! start_registry; then
  fail "local registry starts and becomes ready"
  exit 1
fi

if run_expect 0 "$scratch/ocp-positive.log" "${ocp_cmd[@]}" --json "$scratch/ocp-pos.json"; then
  pass "OCP complete manifest store exits 0"
else
  fail "OCP complete manifest store exits 0"
  diagnose "$scratch/ocp-positive.log"
fi
if run_expect 0 "$scratch/olm-positive.log" "${olm_cmd[@]}" --json "$scratch/olm-pos.json"; then
  pass "OLM complete manifest store exits 0"
else
  fail "OLM complete manifest store exits 0"
  diagnose "$scratch/olm-positive.log"
fi

if run_expect 0 "$scratch/ocp-blob-positive.log" "${ocp_cmd[@]}" --check-blobs \
     --json "$scratch/ocp-blob-pos.json"; then
  pass "OCP complete blob store exits 0 with --check-blobs"
else
  fail "OCP complete blob store exits 0 with --check-blobs"
  diagnose "$scratch/ocp-blob-positive.log"
fi
if run_expect 0 "$scratch/olm-blob-positive.log" "${olm_cmd[@]}" --check-blobs \
     --json "$scratch/olm-blob-pos.json"; then
  pass "OLM complete blob store exits 0 with --check-blobs"
else
  fail "OLM complete blob store exits 0 with --check-blobs"
  diagnose "$scratch/olm-blob-positive.log"
fi

ocp_blob_image=
ocp_blob_digest=
while IFS= read -r candidate; do
  if digest=$(unique_layer_for_image "$candidate"); then
    ocp_blob_image=$candidate
    ocp_blob_digest=$digest
    break
  fi
done < <(LC_ALL=C sort "$source_root/ocp-images.txt")
olm_blob_image=registry.redhat.io/web-terminal/web-terminal-exec-rhel9@sha256:027e8485bf62d74dda72809cf70616aaae9bbf582a7c4bc9558d505ebbff6bdb
olm_blob_digest=$(unique_layer_for_image "$olm_blob_image" || true)
ocp_blob_marker=$(blob_marker "$ocp_blob_image" "$ocp_blob_digest" || true)
olm_blob_marker=$(blob_marker "$olm_blob_image" "$olm_blob_digest" || true)
if [[ -z $ocp_blob_image || -z $ocp_blob_digest || -z $olm_blob_digest ||
      ! -f $ocp_blob_marker || ! -f $olm_blob_marker ]]; then
  fail "unique OCP and web-terminal layer markers selected"
  exit 1
fi
rm -f -- "$ocp_blob_marker" "$olm_blob_marker"

if run_expect 0 "$scratch/ocp-blob-opt-in.log" "${ocp_cmd[@]}" \
     --json "$scratch/ocp-blob-opt-in.json" &&
   run_expect 0 "$scratch/olm-blob-opt-in.log" "${olm_cmd[@]}" \
     --json "$scratch/olm-blob-opt-in.json"; then
  pass "deleted blobs do not affect checks without --check-blobs"
else
  fail "deleted blobs do not affect checks without --check-blobs"
fi

if run_expect 1 "$scratch/ocp-blob-negative.log" "${ocp_cmd[@]}" --check-blobs \
     --json "$scratch/ocp-blob-neg.json" &&
   jq -e --arg image "$ocp_blob_image" --arg digest "$ocp_blob_digest" '
     ([.results[] | select(.status == "blob-missing") | .image] == [$image])
     and ([.results[] | select(.image == $image) | .missing_blobs] == [[$digest]])
   ' "$scratch/ocp-blob-neg.json" >/dev/null; then
  pass "OCP deleted layer is exactly one blob-missing image"
else
  fail "OCP deleted layer is exactly one blob-missing image"
  diagnose "$scratch/ocp-blob-negative.log"
fi
if run_expect 1 "$scratch/olm-blob-negative.log" "${olm_cmd[@]}" --check-blobs \
     --json "$scratch/olm-blob-neg.json" &&
   jq -e --arg image "$olm_blob_image" --arg digest "$olm_blob_digest" '
     ([.images[] | select(.status == "blob-missing") | .image] == [$image])
     and ([.images[] | select(.image == $image) | .missing_blobs] == [[$digest]])
     and ([.images[] | select(.image == $image) | .hops] == [["web-terminal.v1.17.0"]])
   ' "$scratch/olm-blob-neg.json" >/dev/null; then
  pass "OLM deleted layer is web-terminal-exec at v1.17.0"
else
  fail "OLM deleted layer is web-terminal-exec at v1.17.0"
  diagnose "$scratch/olm-blob-negative.log"
fi

: > "$ocp_blob_marker"
: > "$olm_blob_marker"
auth_value=$(printf 'preflight:test' | base64 -w0)
wrong_auth_value=$(printf 'preflight:wrong' | base64 -w0)
printf '{"auths":{"127.0.0.1:5055":{"auth":"%s"}}}\n' "$auth_value" > "$scratch/auth.json"
printf '{"auths":{"127.0.0.1:5055":{"auth":"%s"}}}\n' "$wrong_auth_value" > "$scratch/wrong-auth.json"
stop_registry
if ! start_registry --require-token; then
  fail "token-auth registry starts"
  exit 1
fi
token_cmd=(python3 -m preflight.check_images --idms "$source_root/mirrors.yaml"
  --insecure-host 127.0.0.1:5055 --check-blobs
  --image "$ocp_blob_image" --image "$olm_blob_image")
if run_expect 0 "$scratch/token-positive.log" "${token_cmd[@]}" \
     --authfile "$scratch/auth.json" --json "$scratch/token-pos.json" &&
   jq -e '.results | length == 2 and all(.status == "present" and .blobs_checked > 0)' \
     "$scratch/token-pos.json" >/dev/null; then
  pass "Bearer token auth checks manifests and blobs"
else
  fail "Bearer token auth checks manifests and blobs"
  diagnose "$scratch/token-positive.log"
fi
if run_expect 2 "$scratch/token-negative.log" "${token_cmd[@]}" \
     --authfile "$scratch/wrong-auth.json" --json "$scratch/token-neg.json"; then
  pass "wrong token-service password exits 2 as error"
else
  fail "wrong token-service password exits 2 as error"
  diagnose "$scratch/token-negative.log"
fi
stop_registry
if ! start_registry; then
  fail "unauthenticated registry restarts"
  exit 1
fi

mapfile -t ocp_missing < <(LC_ALL=C sort "$source_root/ocp-images.txt" |
  awk '/quay.io\/openshift-release-dev\/ocp-v4[.]0-art-dev/ {n++; if (n == 1 || n == 100) print}')
olm_missing=registry.redhat.io/web-terminal/web-terminal-tooling-rhel9@sha256:32a99331df0e76541ff7ba61b7f7c5393aff035729bf0a8becb5a2a4880c9f84
if [[ ${#ocp_missing[@]} -ne 2 ]] ||
   ! delete_manifest_and_aliases "${ocp_missing[0]}" ||
   ! delete_manifest_and_aliases "${ocp_missing[1]}" ||
   ! delete_manifest_and_aliases "$olm_missing"; then
  fail "selected manifests and aliases deleted from scratch copy"
  exit 1
fi

if run_expect 1 "$scratch/ocp-negative.log" "${ocp_cmd[@]}" --json "$scratch/ocp-neg.json" &&
   jq -e --arg first "${ocp_missing[0]}" --arg hundredth "${ocp_missing[1]}" '
     ([.results[] | select(.status != "present") | .image] | sort) == ([$first, $hundredth] | sort)
     and ([.results[] | select(.status != "present") | .status] | all(. == "missing"))
   ' "$scratch/ocp-neg.json" >/dev/null; then
  pass "OCP deleted manifests are exactly two missing images"
else
  fail "OCP deleted manifests are exactly two missing images"
  diagnose "$scratch/ocp-negative.log"
fi

if run_expect 1 "$scratch/olm-negative.log" "${olm_cmd[@]}" --json "$scratch/olm-neg.json" &&
   jq -e --arg image "$olm_missing" '
     ([.images[] | select(.status != "present") | .image] == [$image])
     and ([.images[] | select(.status != "present") | .status] | all(. == "missing"))
     and ([.images[] | select(.image == $image) | .hops] == [["web-terminal.v1.17.0"]])
   ' "$scratch/olm-neg.json" >/dev/null; then
  pass "OLM deleted manifest is missing only at web-terminal.v1.17.0"
else
  fail "OLM deleted manifest is missing only at web-terminal.v1.17.0"
  diagnose "$scratch/olm-negative.log"
fi

stop_registry
timeout 10 sed 's/127[.]0[.]0[.]1:5055/127.0.0.1:5056/g' \
  "$source_root/mirrors.yaml" > "$scratch/mirrors-unreachable.yaml"
olm_unreachable=("${olm_cmd[@]}")
for index in "${!olm_unreachable[@]}"; do
  [[ ${olm_unreachable[index]} == "$source_root/mirrors.yaml" ]] &&
    olm_unreachable[index]="$scratch/mirrors-unreachable.yaml"
done
if run_expect 2 "$scratch/olm-unreachable.log" "${olm_unreachable[@]}" --json "$scratch/olm-error.json" &&
   jq -e '.images | length > 0 and all(.status == "error")' \
     "$scratch/olm-error.json" >/dev/null; then
  pass "OLM unreachable mirror exits 2 with error statuses"
else
  fail "OLM unreachable mirror exits 2 with error statuses"
  diagnose "$scratch/olm-unreachable.log"
fi

if (( failures == 0 )); then
  printf 'PASS: all local negative-test scenarios\n'
else
  printf 'FAIL: %d local negative-test scenario(s)\n' "$failures"
fi
exit "$failures"
