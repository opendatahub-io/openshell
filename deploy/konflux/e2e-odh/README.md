# ODH E2E Image Build

The ODH Konflux e2e image is a separate test artifact. Its
multi-stage UBI9 build compiles the CLI and separate nextest archives for the
standalone ODH, conformance, SSH supervision, and managed-workspace suites.
Hermeto prefetches Cargo lockfiles for the root, ODH, and conformance workspaces,
plus RPMs and cluster tools, for a network-isolated build. The managed-workspace
and SSH supervision archives use the combined vendor directory. The tier-plan
check verifies that the prefetched lockfiles cover both workspaces' locked
registry dependencies. The runtime image carries the four compiled archives,
Cargo and nextest executables, cluster tools, the SSH client needed by sandbox
lifecycle tests, and Git for repository workloads.

At runtime, the image entrypoint reads the fork-local tier plan, deploys each
phase's gateway mode through the shared Quay deployment script, runs the
phase's configured ODH Rust, upstream Rust, and Python runners,
then tears down that deployment before moving to the next phase. Local
mise e2e:odh tasks use the same plan, entrypoint, and deployment path. Tier 2
runs shared mode followed by managed-workspace mode; its shared phase also runs
the Python gateway E2E, and its managed phase runs both Rust packages.
Tier 3 runs image provenance in shared mode, then gateway failover with
external PostgreSQL. The entrypoint preserves cleanup on failures and signals,
continues after a
test-phase failure, and merges ordered JUnit files into agent-ops_xunit.xml
with one agent-ops suite for Jenkins discovery, plus a tier-specific HTML report. A
missing or empty phase report becomes a failure testcase, including when
deployment fails before tests start. Phase reports remain available as
`e2e-odh-<tier>-<phase>.xml`. The no-deploy option is supported only for
single-phase tiers. Extracted client mTLS material is stored in a mode 0700
directory with mode 0600 files. The runtime image owns its home and workspace
as UID/GID 1001:1001, matching the Shift-Left pipeline's Podman user and
namespace settings.

Each deployed invocation has a DNS-safe run ID. The default namespace and Helm
release are both `openshell`; the gateway registration and Route host remain
run-scoped.
Do not run ODH E2E invocations concurrently against the same cluster. Explicit
resource-name overrides remain exact. The entrypoint pins phase CLI commands to
that invocation's gateway and exports the run identity for follow-up test modes.

Gateway modes and tier phases are data in `odh/e2e/tiers.toml`. Mode overlays are validated repository paths,
and the deploy script checks the deployed Helm values before the tests start.
Image repository, tag, and digest overrides can vary between local and image
runs; phase selection and gateway configuration come from the shared plan.
The entrypoint discovers digest-pinned runtime images from the installed
RHOAI/ODH operator CSV before deploying using a bash-only `discover_e2e_images`
function compatible with Bash 3.2 and later. It fetches the selected CSV's
deployment env vars and related images in one request. Discovery retries
transient query failures up to three attempts and stops before deployment
if a query still fails. Discovered images must come from the expected registry
(`registry.redhat.io/rhoai/` for RHOAI, `quay.io/opendatahub/` for ODH) and
match `^[a-z0-9._/-]+@sha256:[0-9a-f]{64}$`. Per-image environment overrides
take precedence. See [runtime image selection](../../../odh/e2e/README.md#runtime-image-selection)
for selection rules, permissions, and fallback behavior.

The image also carries a fully prefetched Python 3.11 test environment. The
`python` entrypoint mode uses that environment to run the supported upstream
Python gateway E2E on OpenShift without runtime dependency downloads. The
Python SDK itself comes from the locked `odh/requirements.txt` (the published
`openshell` package from ai-openshell/sdk-python) and ships with generated
protobuf bindings.

Konflux onboarding must use the linux-m2xlarge/* builders and retain Hermeto
prefetch inputs for the root, ODH, and conformance workspaces, the locked Python
dependencies at `odh`, RPMs, and the generic artifacts:

```json
{
  "path": "odh",
  "type": "pip",
  "requirements_files": ["requirements.txt"],
  "binary": {
    "packages": ":all:",
    "arch": "x86_64,aarch64",
    "os": "linux",
    "py_version": 311,
    "py_impl": "cp"
  }
}
```

The image name is `odh-openshell-e2e`. Pushes to `main` publish `:odh-stable`.
Pushes to versioned `e2e-*` branches are documented in
[odh/e2e-images.md](../../../odh/e2e-images.md).
The pull-request Konflux build validates the hermetic image on both
linux/amd64 and linux/arm64. The downstream-owned build-local helper follows
the same Cargo inputs, vendor sources, archives, and workspace remaps as the
image build.

`sync-generic-fetcher.py` keeps the Dockerfile tool versions and the Hermeto
generic artifacts consistent. `--check` (offline) verifies that the URLs and
filenames derive from the Dockerfile versions and that checksums are
well-formed. `--update <tool>` recomputes checksums by downloading both
architectures concurrently, retrying transient failures and comparing each
hash with the publisher-provided checksum sidecar. This catches corruption or
inconsistent responses, but the sidecar is not an independent trust root
because it comes from the same origin as the artifact. Run it after a Renovate
bump, as the PR note instructs. Nothing is written unless every download
succeeds and matches its sidecar.
