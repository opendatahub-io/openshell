# Create an e2e image for a RHOAI version

These images run OpenShell e2e against RHOAI builds in downstream testing.
Create a branch per RHOAI version by hand: `e2e-3.6` is the image for
`rhoai-3.6`, `e2e-3.7-ea.1` for `rhoai-3.7-ea.1`, and so on.

Pushes to those branches rebuild `odh-openshell-e2e` and publish to Quay.
Creating the branch is a push, so it builds too.

## Branches that build

The PipelineRun in `.tekton/odh-openshell-e2e-branch.yaml` matches `e2e-`
plus a RHOAI version, optionally an EA suffix:

- `e2e-3.6`, `e2e-3.8`, `e2e-3.11`, `e2e-4.1`
- `e2e-3.7-ea.1`

Other `e2e-` names such as `e2e-test` do not build. Pushes to `main` continue
to publish `odh-stable`.

## How to create a branch from a tag

Pick the ODH tag that pins OpenShell for that RHOAI version, then create the
e2e branch from that tag in GitHub.

1. Open [opendatahub-io/openshell](https://github.com/opendatahub-io/openshell).
2. Open the branch/tag switcher and select the **Tags** tab.
3. Choose the pin, for example `v0.1.3-rhaiv.3`.
4. Open the switcher again and select the **Branches** tab.
5. Enter a name that matches [Branches that build](#branches-that-build), for
   example `e2e-3.6`.
6. Create the branch. GitHub creates it from the tag you selected.

The branch name is the Quay tag. After the branch exists, Konflux builds and
pushes `quay.io/opendatahub/odh-openshell-e2e:e2e-3.6`. Confirm the tag on
[Quay](https://quay.io/repository/opendatahub/odh-openshell-e2e?tab=tags).

Note: If the tag is older than this PipelineRun, commit
`.tekton/odh-openshell-e2e-branch.yaml` on the new branch so Konflux has
something to run.

## Image

```text
quay.io/opendatahub/odh-openshell-e2e:e2e-3.6
```

## Use

Pass that image to the same `podman run` as in the
[e2e container image](../e2e/rust/tests/odh/README.md#e2e-container-image)
section, in place of `:odh-stable`.
