# Cluster upgrades research

Research notes on OpenShift Container Platform (OCP) cluster and Operator upgrades, focused on
air-gapped (disconnected) clusters whose images are mirrored into the enclave with `oc-mirror`.

## Sources

- Use official Red Hat sources: product documentation, KCS solutions and articles, errata.
- Query them through the local Red Hat Offline Knowledge Portal (OKP) MCP tools
  (`search_portal`, `get_document`), not docs.redhat.com or access.redhat.com directly.
- Cite every claim: doc title, OCP version and section number, or KCS number.
- Mark anything that is inference or recommendation rather than documented behaviour.

## Findings

| Topic | File |
|---|---|
| Does an OCP platform upgrade verify that all needed images are available first? | [openshift-upgrade-preflight-checks.md](openshift-upgrade-preflight-checks.md) |
| Does OLM verify Operator images are available before an Operator upgrade? | [olm-operator-upgrade-preflight-checks.md](olm-operator-upgrade-preflight-checks.md) |
| Plan and batch status for the preflight tools | [preflight-tools-plan.md](preflight-tools-plan.md) |
| Run the disconnected upgrade image preflight tools | [preflight/README.md](preflight/README.md) |

## Preflight tools: standing decisions

- Python 3, stdlib only, calling `oc`, `opm` and `skopeo`; never pull image layers.
- Don't provision clusters. Only read-only queries against clusters the maintainer provides; never
  run real upgrades, approve InstallPlans or change anything. Environment-specific notes live in
  `LOCAL-NOTES.md` (gitignored, never commit).
- Full plan and batch status: [preflight-tools-plan.md](preflight-tools-plan.md).
- Code: `preflight/` (`python3 -m preflight.ocp_preflight`, `python3 -m preflight.olm_preflight`,
  `python3 -m preflight.check_images`); docs in `preflight/docs/`. Delegate coding to Codex; never
  give workers registry credential files (run credentialed live tests yourself with
  `PREFLIGHT_LIVE=1 PREFLIGHT_AUTHFILE=...`).

## To-do

- [ ] openshift upgrade preflight checks
  - Status: tool built and tested locally and live against Red Hat registries (2026-12-16);
    read-only validation on a connected lab cluster done (2026-12-17).
- [ ] OLM operator upgrade preflight checks
  - Status: tool built and tested locally and live against Red Hat registries (2026-12-16);
    read-only validation on a connected lab cluster done (2026-12-17).
