# SPDX-License-Identifier: Apache-2.0
import argparse
import json
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def observations(values, prefix, instance):
    labels = (
        'namespace="openshell",openshell_release="openshell",'
        f'job="openshell",instance={json.dumps(instance)}'
    )
    return [
        {"series": f"{prefix}{name}{{{labels}}}", "values": f"{value}+0x8"}
        for name, value in values.items()
    ]


def pool_series(slots=6, members=2, safe=1, snapshot=120, instance="gateway-a"):
    return observations(
        {
            "allocated_slots": slots,
            "members": members,
            "max_instances_per_member": 4,
            "max_members_per_gateway": 2,
            "downscale_safe": safe,
            "snapshot_timestamp_seconds": snapshot,
        },
        "openshell_server_supervisor_pool_",
        instance,
    )


def gateway_series(members=2, stable=1, snapshot=120, instance="gateway-a"):
    return observations(
        {
            "members": members,
            "membership_stable": stable,
            "membership_snapshot_timestamp_seconds": snapshot,
        },
        "openshell_server_gateway_",
        instance,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    rendered = subprocess.run(
        [
            "helm",
            "template",
            "openshell",
            "deploy/helm/openshell",
            "--namespace",
            "openshell",
            "--kube-version",
            "1.33.0",
            "--values",
            "deploy/helm/openshell/ci/values-keda.yaml",
            "--set",
            "agentSandbox.preflight.enabled=false",
            "--show-only",
            "templates/autoscaling.yaml",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    expressions = {}
    for document in yaml.safe_load_all(rendered.stdout):
        if not document:
            continue
        triggers = {
            item["name"]: item
            for item in document["spec"]["triggers"]
            if item["type"] == "prometheus"
        }
        capacity = triggers["capacity"]
        guard = triggers["membership-guard"]
        assert capacity["metricType"] == "AverageValue"
        assert guard["metricType"] == "Value"
        assert guard["metadata"]["threshold"] == "1"
        component = document["metadata"]["labels"]["app.kubernetes.io/component"]
        expressions[component] = (
            f"ceil(({capacity['metadata']['query']}) / {capacity['metadata']['threshold']})",
            guard["metadata"]["query"],
        )

    # Desired replica counts are inputs to the HPA, never collected by the
    # queries. A Value guard of one recommends that current count; zero lets
    # demand choose it. Each expected pair is (capacity recommendation, guard).
    cases = [
        (
            "exactly 75 percent",
            pool_series(),
            gateway_series(),
            (2, 2),
            ((2, 0), (2, 1)),
        ),
        (
            "capacity can scale up while guard holds",
            pool_series(slots=7),
            gateway_series(),
            (2, 2),
            ((2, 0), (3, 1)),
        ),
        (
            "gateway capacity can scale up while guard holds",
            pool_series(slots=10, members=4),
            gateway_series(),
            (2, 3),
            ((3, 1), (4, 0)),
        ),
        (
            "duplicate observations are not summed",
            pool_series() + pool_series(instance="gateway-b"),
            gateway_series() + gateway_series(instance="gateway-b"),
            (2, 2),
            ((2, 0), (2, 1)),
        ),
        (
            "use larger fresh allocation",
            pool_series() + pool_series(slots=7, instance="gateway-b"),
            gateway_series(),
            (2, 2),
            ((2, 0), (3, 1)),
        ),
        (
            "ignore stale higher allocation",
            pool_series() + pool_series(slots=100, snapshot=1, instance="gateway-b"),
            gateway_series(),
            (2, 2),
            ((2, 0), (2, 1)),
        ),
        (
            "handoff holds both deployments",
            pool_series(slots=1, safe=0),
            gateway_series(members=4),
            (4, 6),
            ((2, 1), (1, 1)),
        ),
        (
            "gateway membership changes hold both deployments",
            pool_series(slots=1),
            gateway_series(members=4, stable=0),
            (4, 6),
            ((2, 1), (1, 1)),
        ),
        (
            "stable membership and spare capacity release holds",
            pool_series(slots=1, members=3),
            gateway_series(members=4),
            (4, 4),
            ((2, 0), (1, 0)),
        ),
        (
            "available but detached supervisor cannot cause another usable member to be removed",
            pool_series(slots=6, members=2),
            gateway_series(),
            (2, 3),
            ((2, 0), (2, 1)),
        ),
        (
            "third attached supervisor provides spare capacity",
            pool_series(slots=6, members=3),
            gateway_series(),
            (2, 3),
            ((2, 1), (2, 0)),
        ),
        (
            "never remove the last live member even with extra desired replicas",
            pool_series(slots=1, members=1),
            gateway_series(members=1),
            (6, 6),
            ((1, 1), (1, 1)),
        ),
        (
            "empty observed pool holds until membership exists",
            pool_series(slots=0, members=0),
            gateway_series(),
            (2, 2),
            ((0, 0), (0, 1)),
        ),
        (
            "smaller live gateway count protects its surviving capacity",
            pool_series(slots=6, members=3),
            gateway_series(),
            (3, 3),
            ((2, 1), (2, 0)),
        ),
        (
            "any fresh unsettled observation holds",
            pool_series(slots=1) + pool_series(slots=1, safe=0, instance="gateway-b"),
            gateway_series(),
            (4, 4),
            ((2, 1), (1, 1)),
        ),
        (
            "any fresh smaller membership protects capacity",
            pool_series(slots=6, members=3)
            + pool_series(slots=6, members=2, instance="gateway-b"),
            gateway_series(),
            (3, 3),
            ((2, 1), (2, 1)),
        ),
        (
            "stale smaller membership is ignored",
            pool_series(slots=6, members=3)
            + pool_series(slots=6, members=1, snapshot=1, instance="gateway-b"),
            gateway_series(),
            (3, 3),
            ((2, 1), (2, 0)),
        ),
        (
            "missing pool is not zero",
            [],
            gateway_series(),
            (2, 2),
            ((None, None), (None, None)),
        ),
        (
            "stale pool is not zero",
            pool_series(snapshot=1),
            gateway_series(),
            (2, 2),
            ((None, None), (None, None)),
        ),
        (
            "uninitialized pool is not zero",
            pool_series(snapshot=0),
            gateway_series(),
            (2, 2),
            ((None, None), (None, None)),
        ),
        (
            "missing gateway observations prevent downscale",
            pool_series(slots=1),
            [],
            (4, 4),
            ((2, None), (1, None)),
        ),
        (
            "stale gateway observations prevent downscale",
            pool_series(slots=1),
            gateway_series(snapshot=1),
            (4, 4),
            ((2, None), (1, None)),
        ),
        (
            "invalidated gateway observations prevent downscale",
            pool_series(slots=1),
            gateway_series(snapshot=0),
            (4, 4),
            ((2, None), (1, None)),
        ),
        (
            "missing guard still permits capacity scale-up",
            pool_series(slots=10, members=4),
            [],
            (2, 3),
            ((3, None), (4, None)),
        ),
    ]
    tests = []
    check_count = 0
    for name, pool, gateways, current, expected in cases:
        checks = []
        for component, replicas, (capacity_value, guard_value) in zip(
            ("gateway", "supervisor"), current, expected, strict=True
        ):
            capacity, guard = expressions[component]
            for expression, result in [
                (capacity, capacity_value),
                (guard, guard_value),
            ]:
                checks.append(
                    {
                        "expr": expression,
                        "eval_time": "2m",
                        "exp_samples": []
                        if result is None
                        else [{"labels": "{}", "value": result}],
                    }
                )
            # Reflect the HPA's largest-recommendation rule, including its
            # refusal to scale in when one metric fails. The guard is always
            # exactly zero or one, so its Value recommendation is 0/current.
            combined = (
                f'max(label_replace(({capacity}), "signal", "capacity", "", "") or '
                f'label_replace(({guard}) * {replicas}, "signal", "guard", "", "")) '
                f"and on() ((({guard}) >= 0) or (({capacity}) > {replicas}))"
            )
            if capacity_value is None:
                recommendation = None
            elif guard_value is None:
                recommendation = capacity_value if capacity_value > replicas else None
            else:
                recommendation = max(capacity_value, replicas * guard_value)
            checks.append(
                {
                    "expr": combined,
                    "eval_time": "2m",
                    "exp_samples": []
                    if recommendation is None
                    else [{"labels": "{}", "value": recommendation}],
                }
            )
        check_count += len(checks)
        tests.append(
            {
                "name": name,
                "interval": "15s",
                "input_series": pool + gateways,
                "promql_expr_test": checks,
            }
        )
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "queries.yaml").write_text(
        yaml.safe_dump({"evaluation_interval": "15s", "tests": tests})
    )
    print(f"Generated {check_count} PromQL checks from the rendered ScaledObjects")


if __name__ == "__main__":
    main()
