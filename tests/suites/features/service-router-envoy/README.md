<!-- SPDX-License-Identifier: Apache-2.0 -->

# Envoy service routing tests

The suite deploys three sandboxes behind the chart-managed Envoy service router.
It checks distinct service URLs, HTTP responses from the correct sandbox,
WebSocket echo, and service withdrawal without disrupting other services.
The same suite runs against dedicated and shared supervisors:

```shell
nix run .#openshell-test-runner -- run --matrix tests/suites/ci-matrix.yaml \
  --suite features/service-router-envoy --environment ubuntu-k3s \
  --installer k3s-service-router-envoy-dedicated

nix run .#openshell-test-runner -- run --matrix tests/suites/ci-matrix.yaml \
  --suite features/service-router-envoy --environment ubuntu-k3s \
  --installer k3s-service-router-envoy
```

For local Helm development, use
[`values-proxy-dedicated.yaml`](../../../../deploy/helm/openshell/ci/values-proxy-dedicated.yaml)
with matching local images and application/discovery TLS Secrets. Keep the
chart's default registry and repository names when tagging imported images.
To exercise Gateway API as well, install a GatewayClass supporting TLSRoute,
set `proxy.gateway.className`, and send requests through that Gateway's
data-plane Service. Preserve the advertised hostname as TLS SNI and HTTP Host.

Local k3d validation on 2026-12-16 used one OpenShell gateway, two router replicas,
and three dedicated supervisors. Each sandbox ran separate HTTP/WebSocket
applications on ports 8080 and 8081. All six hashed service URLs appeared in
discovery, resolving to three distinct supervisor Pod IPs on port 9443.
Sixty concurrent HTTP checks reached the expected sandbox and application port
through the chart-created Gateway/TLSRoute and Envoy router. WebSocket echo
succeeded; withdrawing one service closed its WebSocket and left all five other
services running with unchanged process identities. Gateway-based service
routing was disabled throughout this test.
