# Kubernetes autoscaling E2E

Run against an exclusive disposable gateway. The installer provisions the
official KEDA and Prometheus charts before installing OpenShell with shared
supervisors, PostgreSQL, mTLS and push configuration delivery.

```shell
nix run .#openshell-test-runner -- run --matrix tests/suites/ci-matrix.yaml \
  --suite destructive/kubernetes-autoscaling \
  --environment ubuntu-k3s-autoscaling --installer k3s-autoscaling
```

The dedicated environment uses the same Kubernetes runtime as `ubuntu-k3s`.
Charts and images for both supported architectures are pinned and staged before
boot; guest installation needs no registry access.

CPU and memory triggers are disabled in this fixture so capacity is the only
cause of replica changes. Each supervisor has four slots, each gateway has
capacity for two supervisors, and both capacity targets are 75%. With the
standard 10% HPA tolerance, scale-up starts above approximately 82.5% allocation.

| Allocated sandboxes | Supervisor replicas | Gateway replicas |
|---|---|---|
| 6 (exactly 75%) | 2 | 2 |
| 7 (87.5% before scale-up) | 3 | 2 |
| 9 (exactly 75%) | 3 | 2 |
| 10 (83.3% before scale-up) | 4 | 3 |
| 1 after stabilized scale-in | 2 | 2 |

The test creates real sandboxes, checks Prometheus allocation snapshots and
live external HPA metrics, and verifies that KEDA owns each HPA and uses the
cluster-wide tolerance. It never patches replicas or metric values.
Target occupancy holds span multiple HPA sync periods. The test shortens the
fixture's scale-down stabilization to 60 seconds and limits removal to one
replica per 30 seconds; product defaults remain unchanged.

A surviving sandbox keeps its workload Pod UID, runtime generation, main
process identity and increasing in-memory counter. Exec and policy-mediated
HTTP are probed during convergence. Sandbox log reads are checked after
scale-out and scale-in using fresh gateway Service connections, accommodating
the existing replica-local gateway buffers. This suite does not promise log
history persistence across gateway removal.

On failure it reports Deployment, HPA and ScaledObject state, Kubernetes
events, and Prometheus pool gauges. The testkit cleans up sandboxes even if an
assertion fails; the runner discards the cluster session. CI runs this suite
with the `test:e2e` label.
