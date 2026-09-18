# ODH Rust qualification suite

This standalone suite runs against an existing OpenShift gateway. See the
[gate runbook](../../../odh/e2e/README.md) for the current deployment and
teardown workflow. ODH tier gates build and run this suite from its own Cargo
workspace. The legacy ODH target registration in `e2e/rust` has been retired;
the next upstream sync is expected to remove its old manifest and source tree.

List all standalone tests from the repository root.

```shell
cargo nextest list --locked --manifest-path tests/suites/odh/Cargo.toml \
  --test odh
```

Use these nextest filters with `-E` to list the ODH cases for each phase.

| Gate and mode | Filter |
|---|---|
| Smoke, shared | `test(/^smoke::/)` |
| Tier 1, shared | `test(/^tier1::/) + test(/^smoke::image_provenance::/)` |
| Tier 2, shared | `test(/^tier2::network_policy::/) + test(/^smoke::image_provenance::/)` |
| Tier 2, managed | `test(/^tier2::managed_identity::/)` |
| Tier 3, shared | `test(/^smoke::image_provenance::/)` |
| Tier 3, HA | `test(/^tier3::gateway_failover::/)` (ignored by default) |

Run the CLI lifecycle smoke test against a gateway registered with the CLI.

```shell
export OPENSHELL_GATEWAY=my-registered-gateway
export OPENSHELL_BIN=/absolute/path/to/openshell
cargo nextest run --locked --manifest-path tests/suites/odh/Cargo.toml \
  --test odh -E 'test(=smoke::sandbox::test_create_delete)'
```

For the image provenance scenario, point `oc` at the same OpenShift cluster
and set `NAMESPACE`, `RELEASE`, and `ALLOWED_IMAGE_REGISTRY_PREFIXES` for
the deployment. Set `OPENSHELL_E2E_RESULTS_DIR` to collect the evidence in a
specific directory. When a runtime reports a child manifest for a pinned
multi-architecture image, the runner needs registry access through
`oc image info`. Set `REGISTRY_AUTH_FILE` if that registry requires credentials.
The gate runbook describes the provenance settings.

For Tier 1 and Tier 2, point `oc` at the gateway's cluster and set `NAMESPACE`
to its namespace. Set `SANDBOX_NAMESPACE` if sandbox pods run in a different
namespace. Run the SELinux and managed identity selections with
`--test-threads 1` to serialize node audits. For managed identity, use a
managed-mode gateway and set `OPENSHELL_E2E_GATEWAY_MODE=managed`. See the gate
runbook for the OpenShift permissions and Tier 2 fixture image settings.


Run the Tier 3 HA scenario only against a dedicated OpenShift deployment
with at least two ready gateway replicas, external PostgreSQL, and a client
registered through the mTLS Route. Set `OPENSHELL_GATEWAY` to that
registration, `NAMESPACE` and `RELEASE` to the gateway deployment, and
`SANDBOX_NAMESPACE` if workloads run in a separate namespace. Set
`OPENSHELL_ODH_HA_GATEWAY_SELECTOR` if the deployment uses custom labels.
The test deletes one gateway pod. The active `oc` identity needs permission
to list and delete gateway pods, port-forward to them, read the gateway
Deployment and database Secret, and list Sandbox resources and workload pods.

```shell
cargo nextest run --locked --manifest-path tests/suites/odh/Cargo.toml \
  --test odh -E 'test(/^tier3::gateway_failover::/)' --run-ignored only
```
