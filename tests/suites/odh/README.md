# ODH Rust qualification suite

This standalone suite runs against an existing OpenShift gateway. See the
[gate runbook](../../../e2e/rust/tests/odh/README.md) for the current deployment
and teardown workflow. Run this suite manually against an existing gateway.
The default ODH gates continue to run the legacy suite until the gate migration
follow-up.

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
