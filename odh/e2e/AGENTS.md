# Agent Instructions — ODH Downstream E2E Tests

Scope: this file governs the downstream ODH tier plan and runbook under
`odh/e2e/`. It layers on top of the repository-root `AGENTS.md`. Rust tests
and their phase runner live under `tests/suites/odh/` and `odh/scripts/`.

## Required reading

Before changing the ODH gate, read `README.md` in this directory and
`tests/suites/odh/README.md`. The runbook is authoritative for deployment and
environment setup; the suite README is authoritative for Rust test layout,
filters, and standalone workspace commands. Together they describe:

- how the downstream tier plan maps to modules in `tests/suites/odh`;
- `tiers.toml` (validated gateway modes and ordered tier phases);
- how to run each `mise run e2e:odh:*` task and the single-test invocation;
- the image-provenance check and its required env vars
  (`ALLOWED_IMAGE_REGISTRY_PREFIXES`, `NAMESPACE`, `RELEASE`);
- the `KUBECONFIG` isolation gotcha for `mise` tasks;
- the Konflux e2e image, its gateway lifecycle, and report artifacts;
- the ownership boundary between downstream gate plumbing and upstream-shared
  files.

Follow `README.md` for these; do not restate or duplicate its content here — if
a rule and the README disagree, fix the drift rather than guessing.

## Downstream ownership and sync safety

- The tier plan and runbook under `odh/e2e/`, Rust suite under
  `tests/suites/odh/`, runner under `odh/scripts/`, `tasks/test-odh.toml`, and
  ODH-specific Konflux files are downstream-owned. Keep ODH-specific logic
  there, outside upstream's `e2e/` tree.
- Keep ODH-specific tests and helpers in `tests/suites/odh/`; do not add
  downstream registrations or gate logic to upstream-owned manifests or
  `.config/nextest.toml`.
- The generic managed-workspace tests remain upstream-owned in
  `tests/suites/drivers/kubernetes/workspace-managed`. The ODH tier plan runs
  that package through a separate archive runner in managed mode. Do not copy
  or patch those tests in this repository.
- Keep the ODH suite profile in `odh/e2e/nextest.toml`, loaded with
  `--tool-config-file`. Keep the upstream workspace-managed runner profile in
  `odh/e2e/workspace-managed-nextest.toml`; it must not depend on the shared
  upstream profile or its old workspace paths. The phase runners and
  image-reference helper live under `odh/scripts/`.
  `deploy/konflux/build-local.sh` is downstream-owned: keep all Hermeto
  prefetch inputs and archive workspace remaps aligned with
  `deploy/docker/Dockerfile.konflux.e2e-odh`.
- Never edit the root `AGENTS.md` for ODH-specific rules; put them here.

## Commit messages

- Prefix the commit title of any downstream-only (fork carry) commit with
  `CARRY:` followed by a space so it is identifiable when rebasing against
  `NVIDIA/OpenShell`.
- Keep the repository-root Conventional Commits format after the prefix, e.g.
  `CARRY: test(odh): add SELinux enforcing coverage`.
- Sign off every commit for DCO (`git commit --signoff`) and never reference AI
  agents in the message, per the root `AGENTS.md`.

## Keep verification in the right layer

- Implement test and verification logic as Rust tests in the standalone suite
  tier modules (`tests/suites/odh/smoke/`, `tier1/`, and `tier2/`). Do not add
  bespoke bash runners to carry verification logic. Tier 3 currently runs
  image provenance only; add a tier-specific test only when one exists.
- Infrastructure contract tests for the plan resolver, deploy script, phase
  entrypoint, and report merger belong in `odh/scripts/tests/`.
- Shelling out to `oc`/`kubectl` from a test is fine and already established
  (see `tests/suites/odh/smoke/image_provenance.rs`). Node-level checks such as
  `oc debug node ... chroot /host ausearch` work the same from Rust — put them
  in a shared helper (see below), not a shell script.
- Cluster/deployment setup (Helm values, in-cluster fixtures, proxies) is
  environment setup, not a test. Keep it out of test bodies and the phase test
  runner. The shared local/image entrypoint deploys and tears down each mode;
  Rust tests still assume an already-deployed, working gateway.

## Shared helpers

- ODH shared test code lives in `tests/suites/odh/odh_harness/`, declared with
  `mod odh_harness;` in the standalone suite's `main.rs` and used as
  `crate::odh_harness::...` from any tier. All ODH tests compile into the single
  `odh` test binary, so a module is enough — no new crate or workspace change.
- Put ODH-specific helpers here: the `oc` command builder (honoring
  `OPENSHELL_E2E_KUBE_CONTEXT_ACTIVE`), node discovery, `getenforce`, and the
  AVC-audit guard. Do not duplicate helpers across tier files.
- Do not add ODH helpers to upstream harness files — keep ODH-specific helpers
  in the standalone suite and generic helpers in their upstream-owned package.
- The name is `odh_harness` (not `harness`) so `use` statements never collide
  with the upstream `openshell_e2e::harness` module.

## Expose tests only through the existing tiered tasks

- Add tests by creating a `.rs` file under the right tier in
  `tests/suites/odh/` and a `mod` line in that tier's `mod.rs`; update the
  selectors in `tiers.toml`. Do not add new one-off `mise` tasks for
  individual test lanes.
- The sole narrow exception is `e2e:odh:python`: it is the plan-backed,
  full upstream Python gateway-E2E suite, not an individual test lane. It
  must continue to use the same tier-plan resolver and shared entrypoint as
  every other ODH task.
- Keep the four standard tier entry points
  (`e2e:odh:smoke|tier1|tier2|tier3`) stable. The OpenShift AI Shift-Left
  pipeline consumes those tiers as quality gates; the image entrypoint handles
  deployment around them.
- Route local tasks and the image through
  `odh/scripts/e2e-odh-entrypoint.sh`. Extend gateway modes with validated data
  in `tiers.toml`; never add executable shell fragments to the plan. Only
  single-phase tiers support `OPENSHELL_E2E_DEPLOY_GATEWAY=0`.

## Gate environment-specific tests, don't fork the task

- Tests that require a specific environment (OpenShift, SELinux enforcing, node
  debug access) must self-skip cleanly when that environment is absent, so the
  tier tasks stay usable on any deployed cluster. Detect the environment
  (e.g. `route.openshift.io` presence, `getenforce`) or gate on the documented
  env vars rather than creating a separate task.
- Document any RBAC or cluster prerequisites (e.g. `oc debug node` host access)
  in `odh/e2e/README.md`.

## Keep tests hermetic and self-cleaning

- Use openshell-testkit to track sandbox and workspace cleanup. Clean up
  OpenShift resources created directly through `oc`.
- Never hard-code values that vary per cluster/pod (e.g. SELinux MCS
  categories); assert on stable properties only.
