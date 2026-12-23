# Registered middleware HTTP hooks

CI runs the suite on k3s with the `k3s-middleware-http-hooks` installer, which
starts the content-guard example on the node and registers it for supervisors.
Build the inputs:

```shell
nix run .#build-artifacts
```

Run the suite:

```shell
nix run .#openshell-test-runner -- run \
  --environment ubuntu-k3s --installer k3s-middleware-http-hooks \
  --family features --package middleware-http-hooks
```

`OPENSHELL_TEST_CONTENT_GUARD_REGISTRATION` must name the registered guard.
The gateway and supervisor must reach it, and the sandbox must reach the test
server at `host.openshell.internal`.
