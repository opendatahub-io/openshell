# Manually sync NVIDIA OpenShell into opendatahub-io

There is automation to auto-sync upstream commits to downstream, but in case of conflicts, the sync will fail and you will need to manually sync and resolve the conflicts by following this guide.

Merge `NVIDIA/OpenShell` `main` into `opendatahub-io/openshell` `main`. Use merge, not rebase.

## ODH release and dependency checks

ODH and RHDS build and release OpenShell through Konflux. The upstream
GitHub release instructions in `CI.md` apply to the upstream repository.
Keep the workflows retired in the `openshell-upstream` source-sync mapping
deleted when resolving a manual sync. The ODH-to-RHDS sync carries the
workflow deletions downstream.

Use **ODH Cargo Deny** in GitHub Actions for the scheduled dependency scan
or to run it manually. It checks advisories, bans, licenses, and sources and
runs the crypto dependency policy fixtures.

## Fetch remotes

Clone your fork of `opendatahub-io/openshell`. That remote is `origin`, which you push to for the PR. Add NVIDIA as `upstream` and the ODH repo as `odh` if they are missing.

```shell
git clone git@github.com:<you>/OpenShell.git
cd OpenShell
git remote add upstream git@github.com:NVIDIA/OpenShell.git
git remote add odh git@github.com:opendatahub-io/openshell.git
git fetch upstream
git fetch odh
```

## Branch from odh/main

Start from current ODH `main`. Do not replay NVIDIA commits onto the branch first.

```shell
git checkout -b <any-branch-name> odh/main
git merge upstream/main
```

## Resolve conflicts

Keep both sides. NVIDIA owns product behavior. ODH commits own Konflux, UBI and RPM lockfiles, OpenShift e2e, `odh/`, and other fork-only files.

- Open every unmerged path.
- Keep upstream changes. Keep ODH carry patches in the same file when both apply.
- Agents can propose a resolution. Review each file before you stage it.

Stage resolved files, then finish the merge.

## Open a PR

Push the branch and open a pull request against `opendatahub-io/openshell` `main`. Wait for CI and Konflux checks to pass. Merge the PR with **Create a merge commit**. Do not use Rebase and merge or Squash and merge.

```shell
git push -u origin HEAD
```

## Run the existing ODH image tests on Kata

Add `--env KATA_CONTAINERS_RUNTIME_CLASS=kata` to your existing test-image
invocation and keep the same image command, such as `smoke` or `tier2`. Use
the name of a RuntimeClass configured for Kata on the target cluster. Check
its handler on that cluster:

```shell
oc get runtimeclass kata -o custom-columns=NAME:.metadata.name,HANDLER:.handler
```

When the image deploys OpenShell, it temporarily sets
`openshell.ai/sandbox-attachable=true` on that RuntimeClass and restores the
original label during cleanup, including after test failure. An already
approved RuntimeClass only requires `get` permission. Temporary approval
also requires `patch` permission. Avoid overlapping runs that use the same
RuntimeClass. If the process is forcibly killed, use the restoration command
printed in the run log.

The ODH deploy script passes the class as the gateway's default for sandbox
pods on each Helm install. With `OPENSHELL_E2E_DEPLOY_GATEWAY=0`, approve the
RuntimeClass and configure it on the existing gateway before starting the
tests. During a run, check the class selected by each pod:

```shell
oc get pods -A -l openshell.ai/sandbox-id \
  -o custom-columns=POD:.metadata.name,RUNTIMECLASS:.spec.runtimeClassName
```
