<!-- SPDX-License-Identifier: Apache-2.0 -->

# Istio ambient integration

This standalone interceptor/controller connects OpenShell's sandbox lifecycle to
Istio ambient networking. It disables workload DNS capture, verifies mesh identity
and supervisor policy, and reconciles pair-specific HBONE allowances. Native
OpenShell authentication and workload policy remain enabled.

The example uses the `openshell` release and namespace, the default workspace,
and one node. Its ztunnel inspection targets Istio 1.32.1.
For a disposable environment and regression checks, see the [lab](lab/README.md).

## Install

Start with an ambient-enrolled OpenShell namespace and a working gateway using
the published chart's default images. Supply:

- A prebuilt interceptor image.
- A TLS Secret named `istio-ambient-tls`, containing `tls.crt`, `tls.key`, and the
  issuing CA bundle in `ca.crt`. The certificate must cover
  `istio-ambient.openshell.svc.cluster.local`.
- The chart's existing `openshell-jwt-keys` Secret. The controller mounts only
  its public key; the gateway mounts only the interceptor's CA certificate.

The lab includes a self-signed TLS setup if you need one. Configure `kubectl`
for your cluster, then deploy the controller and its resource protection:

```shell
export ISTIO_AMBIENT_IMAGE=<published-interceptor-image>
sed "s|openshell/istio-ambient:dev|${ISTIO_AMBIENT_IMAGE}|g" \
  examples/istio-ambient/deploy/controller.yaml | kubectl apply -f -
kubectl apply -f examples/istio-ambient/deploy/protection.yaml
kubectl -n openshell logs deployment/istio-ambient
```

Wait for `ambient controller ready`. The controller creates the supervisor mesh
policies itself and grants no pair transport until they are enforced. Keep the
RBAC and admission protection: they let it inspect ztunnel and protect its policies
during outages without granting cluster-wide Pod access.

Register the interceptor using your existing release values and chart version:

```shell
helm upgrade openshell oci://quay.io/ai-openshell/charts/openshell \
  --version <chart-version> --namespace openshell \
  --values <existing-values.yaml> \
  --values examples/istio-ambient/deploy/values.yaml --wait
```

Merge existing `server.extraVolumes`, `server.extraVolumeMounts`, and interceptor
lists before upgrading; Helm replaces lists. Create new sandboxes normally and
verify allowed HTTP and denied direct egress as described in the
[Istio guide](../../docs/kubernetes/istio.mdx#verify-the-integration).
Existing unmarked sandboxes and named reusable templates are not adopted.

## Scope

The controller fails activation closed when its checks are stale, repairs missing
allowances, and removes stale allowances after stop or deletion. A pair awaiting
ztunnel enrollment receives no transport allowance; healthy pairs keep theirs.
Failures of shared mesh guards revoke all allowances. Cleanup remains
available during controller outages. It has one replica, no leader election, and
loads TLS and gateway verification keys at startup; rotation requires a restart.

Keep optional supervisor application and metrics listeners disabled; the example's
mesh guards allow only control traffic. Other NetworkPolicy
writers remain trusted because Kubernetes policies are additive. Admission does
not protect against a cluster administrator changing the protection itself, and
revocation is asynchronous. This external integration is not part of OpenShell's
isolation evidence.

To remove it, stop managed sandboxes, remove the gateway interceptor registration,
then remove the admission binding before deleting example resources. Keep mesh
guards until all corresponding transport allowances are gone.
