<!-- SPDX-License-Identifier: Apache-2.0 -->

# Ambient test environment

Prepare this isolated environment before following the
[interceptor/controller setup](../README.md#install). The example
requires dedicated supervisors, one node, the default workspace, and the
`openshell` namespace. It does not share the sidecar evaluation cluster.

Install the repository's mise tools, start Docker, and put the verified official
Istio 1.32.1 `istioctl` binary on your PATH. The controller inspects the ztunnel
configuration format from that release. The smoke test also requires `grpcurl`.
Run these commands from the repository root.

## Create the cluster

Precreate a compatible Kubernetes cluster, then let the Helm development task
install Agent Sandbox and observability. Use an explicit kubeconfig throughout:

```shell
mise exec -- k3d cluster create openshell-istio-ambient \
  --image rancher/k3s:v1.35.0-k3s1 --agents 0 --wait \
  --kubeconfig-update-default=false --kubeconfig-switch-context=false \
  --port 28083:80@loadbalancer --k3s-arg --disable=traefik@server:0

HELM_K3S_CLUSTER_NAME=openshell-istio-ambient \
HELM_K3S_LB_HOST_PORT=28083 \
HELM_K3S_KUBECONFIG=/tmp/openshell-istio-ambient-kubeconfig \
HELM_K3S_PRELOAD_SANDBOX_IMAGE='' mise run helm:k3s:create
```

## Install ambient transport

The CNI paths below match the specified k3s image:

```shell
KUBECONFIG=/tmp/openshell-istio-ambient-kubeconfig istioctl install \
  --set profile=ambient \
  --set values.cni.cniBinDir=/var/lib/rancher/k3s/data/cni \
  --set values.cni.cniConfDir=/var/lib/rancher/k3s/agent/etc/cni/net.d \
  --set values.cni.ambient.dnsCapture=true --skip-confirmation

mesh_kubectl() {
  mise exec -- kubectl \
    --kubeconfig=/tmp/openshell-istio-ambient-kubeconfig "$@"
}
mesh_kubectl create namespace openshell
mesh_kubectl label namespace openshell istio.io/dataplane-mode=ambient
```

The controller installs supervisor mesh guards during reconciliation. Do not
preinstall duplicate policies or add namespace-wide HBONE allowances.

Install the published OpenShell chart with its default images, native gateway
TLS, and client-certificate authentication. Preserve the driver-owned NetworkPolicies
and the default workload token restrictions. Do not set `supervisor_topology`.

The gateway, dedicated supervisors, and workloads are all ambient-enrolled.
Use a matching installed OpenShell CLI for the smoke test.

## Create the receiver

```shell
mesh_kubectl create namespace mesh-target
mesh_kubectl label namespace mesh-target istio.io/dataplane-mode=ambient
mesh_kubectl -n mesh-target run target --image=python:3.12-alpine \
  --labels=app=target --command -- python3 -u -m http.server 8080
mesh_kubectl -n mesh-target expose pod target --port=8080
mesh_kubectl apply -f examples/istio-ambient/lab/ambient-receiver.yaml
```

The receiver requires mesh mTLS and permits only the expected sandbox
ServiceAccount identity on application port 8080. OpenShell's workload fence
must still prevent direct workload access.

## Prepare client access

Keep the client private key outside the checkout. This temporary configuration
does not replace your regular gateway profile:

```shell
umask 077
export XDG_CONFIG_HOME=$(mktemp -d /tmp/openshell-istio-client.XXXXXX)
MESH_MTLS_DIR="$XDG_CONFIG_HOME/openshell/gateways/openshell/mtls"
mkdir -p "$MESH_MTLS_DIR"
for key in ca.crt tls.crt tls.key; do
  mesh_kubectl -n openshell get secret openshell-client-tls \
    -o "jsonpath={.data.${key/./\\.}}" | base64 -d > "$MESH_MTLS_DIR/$key"
done
```

## Create the interceptor TLS Secret

Supply a prebuilt example image. Generate lab credentials through its
`openshell-crypto` helper; the self-signed certificate is also the lab trust anchor:

```shell
export ISTIO_AMBIENT_IMAGE=<published-interceptor-image>
umask 077
MESH_AMBIENT_DIR=$(mktemp -d /tmp/openshell-istio-ambient.XXXXXX)
docker run --rm --user "$(id -u):$(id -g)" \
  -v "$MESH_AMBIENT_DIR:/out" "$ISTIO_AMBIENT_IMAGE" --generate-tls-dir=/out
mesh_kubectl -n openshell create secret generic istio-ambient-tls \
  --type=kubernetes.io/tls \
  --from-file="tls.crt=$MESH_AMBIENT_DIR/tls.crt" \
  --from-file="tls.key=$MESH_AMBIENT_DIR/tls.key" \
  --from-file="ca.crt=$MESH_AMBIENT_DIR/tls.crt"
export KUBECONFIG=/tmp/openshell-istio-ambient-kubeconfig
```

Continue with the [example README](../README.md#install) to install a prebuilt
interceptor image, its admission protection, and its gateway registration.

## Run the smoke test

Forward the gateway in one terminal:

```shell
mesh_kubectl -n openshell port-forward svc/openshell 18090:8080
```

In another terminal, use the private client configuration created above:

```shell
uv run --no-project examples/istio-ambient/smoke.py \
  --cli openshell --kubeconfig /tmp/openshell-istio-ambient-kubeconfig \
  --config-home <private-client-config-directory> \
  --output results/istio/ambient/smoke
```

This test checks mediated traffic, policy isolation, repair, controller outages,
stopped updates, stop/start, and cleanup. It disrupts the controller and admission
protection, so run it only in this isolated environment. It restores protection
and replicas on failure and deletes its test sandboxes. Results are saved in the
output directory; client private keys and bearer tokens are not recorded.
