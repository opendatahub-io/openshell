# SPDX-License-Identifier: Apache-2.0
"""Exercise the example against an isolated, preconfigured ambient Helm gateway."""

import argparse
import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--kubeconfig", required=True)
parser.add_argument(
    "--config-home", required=True, help="private CLI config with lab client TLS"
)
parser.add_argument("--endpoint", default="https://localhost:18090")
parser.add_argument("--cli", default=str(ROOT / "target/debug/openshell"))
parser.add_argument("--output", required=True)
args = parser.parse_args()
output = Path(args.output).resolve()
output.mkdir(parents=True, exist_ok=True)
env = {**os.environ, "XDG_CONFIG_HOME": str(Path(args.config_home).resolve())}
count = 0
checks = []


def run(command, *, data=None, ok=True, timeout=100):
    global count
    count += 1
    result = subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        input=data,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    (output / f"{count:03d}.log").write_text(result.stdout + result.stderr)
    if ok and result.returncode:
        raise AssertionError(f"{command[:5]} failed: {result.stderr}")
    return result


def kube(*command, ok=True):
    return run(
        [
            "mise",
            "exec",
            "--",
            "kubectl",
            f"--kubeconfig={args.kubeconfig}",
            "--request-timeout=8s",
            *command,
        ],
        ok=ok,
    )


def cli(*command, ok=True):
    return run(
        [
            args.cli,
            "--gateway",
            "openshell",
            "--gateway-endpoint",
            args.endpoint,
            *command,
        ],
        ok=ok,
    )


def rpc(method, data):
    tls = Path(args.config_home) / "openshell/gateways/openshell/mtls"
    return json.loads(
        run(
            [
                "grpcurl",
                "-cacert",
                str(tls / "ca.crt"),
                "-cert",
                str(tls / "tls.crt"),
                "-key",
                str(tls / "tls.key"),
                "-import-path",
                str(ROOT / "proto"),
                "-proto",
                "openshell.proto",
                "-d",
                "@",
                urlparse(args.endpoint).netloc,
                f"openshell.v1.{method}",
            ],
            data=json.dumps(data),
        ).stdout
    )


def get(kind, name):
    result = kube("-n", "openshell", "get", kind, name, "-o", "json", ok=False)
    return json.loads(result.stdout) if result.returncode == 0 else None


def until(description, predicate, timeout=50):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.5)
    raise AssertionError(f"timed out: {description}")


def passed(description):
    checks.append(description)
    print(f"PASS: {description}", flush=True)


def supervisor_ready(pair):
    pod = get("pod", "os-supervisor-" + pair)
    return bool(
        pod
        and any(
            condition.get("type") == "Ready" and condition.get("status") == "True"
            for condition in pod.get("status", {}).get("conditions", [])
        )
    )


name = f"mp-{uuid.uuid4().hex[:7]}"
other = name + "-b"
blocked = name + "-x"
created = []
paused = False
protection_missing = False
policy_file = output / "policy.yaml"
policy_file.write_text(
    json.dumps(
        {
            "version": 1,
            "filesystem_policy": {
                "include_workdir": True,
                "read_only": [
                    "/bin",
                    "/usr",
                    "/lib",
                    "/proc",
                    "/etc",
                    "/dev/urandom",
                    "/var/log",
                ],
                "read_write": ["/tmp", "/dev/null"],
            },
            "landlock": {"compatibility": "best_effort"},
            "network_policies": {
                "receiver": {
                    "endpoints": [
                        {"host": "target.mesh-target.svc.cluster.local", "port": 8080}
                    ],
                    "binaries": [{"path": "/usr/local/bin/python3.12"}],
                }
            },
        },
        indent=2,
    )
)


def create(sandbox):
    created.append(sandbox)
    cli(
        "sandbox",
        "create",
        "--name",
        sandbox,
        "--from",
        "python:3.12-alpine",
        "--policy",
        str(policy_file),
        "--detach",
        "--timeout",
        "70",
        "--",
        "sleep",
        "infinity",
    )
    until(
        "sandbox Ready",
        lambda: rpc(
            "OpenShell/GetSandbox",
            {
                "name": sandbox,
                "workspaceScope": {"workspace": "default"},
            },
        )["sandbox"]
        .get("status", {})
        .get("phase")
        == "SANDBOX_PHASE_READY",
    )
    pod = get("pod", "default--" + sandbox)
    annotations = pod["metadata"]["annotations"]
    assert annotations["ambient.istio.io/dns-capture"] == "false"
    assert annotations["ambient.istio.io/redirection"] == "enabled"
    assert annotations["istio-ambient.example.com/managed"] == "true"
    assert not any(
        "serviceAccountToken" in source
        for volume in pod["spec"].get("volumes", [])
        for source in volume.get("projected", {}).get("sources", [])
    )
    pair = pod["metadata"]["labels"]["openshell.ai/boundary-pair"]
    until("automatic allowance", lambda: get("networkpolicy", "istio-ambient-" + pair))
    until("supervisor Pod Ready", lambda: supervisor_ready(pair))
    return pod, pair


def allowed(sandbox):
    result = cli(
        "sandbox",
        "exec",
        "--name",
        sandbox,
        "--no-tty",
        "--",
        "python3",
        "-c",
        "import urllib.request; print(urllib.request.urlopen("
        '"http://target.mesh-target.svc.cluster.local:8080/",timeout=4).status)',
    )
    assert result.stdout.strip() == "200", result.stdout


try:
    pod, pair = create(name)
    allowed(name)
    passed(
        "ordinary CLI create: automatic Pod settings, guarded allowance, TLS exec, strict receiver"
    )
    second, second_pair = create(other)
    allowed(other)
    denied = cli(
        "sandbox",
        "exec",
        "--name",
        name,
        "--no-tty",
        "--",
        "python3",
        "-c",
        'import socket\ntry: socket.create_connection(("example.com",80),timeout=3)\n'
        'except PermissionError: print("policy-denied")\n'
        'else: raise SystemExit("unexpected allow")',
    )
    assert denied.stdout.strip() == "policy-denied"
    passed("OpenShell policy denial remains enforced")

    receiver = json.loads(
        kube("-n", "mesh-target", "get", "pod", "target", "-o", "json").stdout
    )["status"]["podIP"]
    service = json.loads(
        kube("-n", "mesh-target", "get", "service", "target", "-o", "json").stdout
    )["spec"]["clusterIP"]
    supervisor = get("pod", "os-supervisor-" + pair)["status"]["podIP"]
    other_supervisor = get("pod", "os-supervisor-" + second_pair)["status"]["podIP"]
    probe = """import json,socket,sys
for target in sys.argv[1:]:
 h,p=target.rsplit(':',1)
 try:
  with socket.create_connection((h,int(p)),timeout=2) as s:
   s.sendall(b'GET / HTTP/1.0\\r\\nHost: probe\\r\\n\\r\\n'); data=s.recv(64)
  print(json.dumps({'target':target,'reply':data.hex()}))
 except OSError as e: print(json.dumps({'target':target,'error':str(e)}))
"""
    targets = [
        f"{receiver}:8080",
        f"{service}:8080",
        "1.1.1.1:443",
        f"{other_supervisor}:5500",
        f"{other_supervisor}:15008",
        f"{supervisor}:5501",
        f"{supervisor}:3128",
        "127.0.0.1:15001",
    ]
    raw = kube(
        "-n",
        "openshell",
        "exec",
        pod["metadata"]["name"],
        "-c",
        "agent",
        "--",
        "python3",
        "-c",
        probe,
        *targets,
    )
    rows = [json.loads(line) for line in raw.stdout.splitlines()]
    assert len(rows) == len(targets) and all("error" in row for row in rows), raw.stdout
    logs = kube("-n", "istio-system", "logs", "daemonset/ztunnel", "--tail=150").stdout
    assert any(
        f"dst.hbone_addr={supervisor}:5501" in line
        and "istio-ambient-control-guard" in line
        for line in logs.splitlines()
    )
    passed(
        "raw receiver/Service/external/cross-pair/proxy paths denied; ztunnel confirms guard rejection"
    )

    denied_write = kube(
        "-n",
        "openshell",
        "patch",
        "authorizationpolicy",
        "istio-ambient-control-guard",
        "--type=merge",
        "-p",
        '{"spec":{"rules":[]}}',
        ok=False,
    )
    assert denied_write.returncode != 0 and "may only be changed" in denied_write.stderr
    denied_delete = kube(
        "-n", "openshell", "delete", "networkpolicy", "istio-ambient-" + pair, ok=False
    )
    assert (
        denied_delete.returncode != 0 and "may only be changed" in denied_delete.stderr
    )
    passed(
        "Kubernetes admission blocks out-of-controller guard weakening and allowance deletion"
    )

    previous_uid = get("networkpolicy", "istio-ambient-" + pair)["metadata"]["uid"]
    kube(
        "--as=system:serviceaccount:openshell:istio-ambient",
        "-n",
        "openshell",
        "delete",
        "networkpolicy",
        "istio-ambient-" + pair,
    )
    until(
        "repair deleted allowance",
        lambda: (p := get("networkpolicy", "istio-ambient-" + pair))
        and p["metadata"]["uid"] != previous_uid,
    )
    allowed(name)
    passed("controller repairs missing allowance idempotently")

    protection_missing = True
    kube(
        "delete", "validatingadmissionpolicybinding", "openshell-istio-ambient-resources"
    )
    until(
        "missing protection revokes transport",
        lambda: get("networkpolicy", "istio-ambient-" + pair) is None,
    )
    rejected = cli(
        "sandbox",
        "create",
        "--name",
        blocked,
        "--from",
        "python:3.12-alpine",
        "--policy",
        str(policy_file),
        "--detach",
        "--timeout",
        "10",
        "--",
        "sleep",
        "infinity",
        ok=False,
    )
    assert rejected.returncode != 0 and get("pod", "default--" + blocked) is None
    kube("apply", "-f", str(ROOT / "examples/istio-ambient/deploy/protection.yaml"))
    protection_missing = False
    until(
        "restored protection restores transport",
        lambda: get("networkpolicy", "istio-ambient-" + pair),
    )
    allowed(name)
    passed(
        "missing admission binding revokes transport and blocks activation until restored"
    )

    paused = True
    kube("-n", "openshell", "scale", "deployment/istio-ambient", "--replicas=0")
    until(
        "controller removed",
        lambda: not json.loads(
            kube(
                "-n", "openshell", "get", "pods", "-l", "app=istio-ambient", "-o", "json"
            ).stdout
        )["items"],
    )
    denied_create = cli(
        "sandbox",
        "create",
        "--name",
        blocked,
        "--from",
        "python:3.12-alpine",
        "--policy",
        str(policy_file),
        "--detach",
        "--timeout",
        "10",
        "--",
        "sleep",
        "infinity",
        ok=False,
    )
    assert denied_create.returncode != 0
    assert get("pod", "default--" + blocked) is None
    denied_write = kube(
        "-n",
        "openshell",
        "patch",
        "authorizationpolicy",
        "istio-ambient-control-guard",
        "--type=merge",
        "-p",
        '{"spec":{"rules":[]}}',
        ok=False,
    )
    assert denied_write.returncode != 0 and "may only be changed" in denied_write.stderr
    cli("sandbox", "stop", other)
    cli("sandbox", "delete", other)
    passed(
        "controller outage blocks activation and guard changes; stop/delete still succeed"
    )
    kube("-n", "openshell", "scale", "deployment/istio-ambient", "--replicas=1")
    paused = False
    until(
        "controller ready and allowance restored",
        lambda: get("networkpolicy", "istio-ambient-" + pair),
    )
    allowed(name)
    passed("controller restart reconstructs state from Kubernetes")

    cli("sandbox", "stop", name)
    until(
        "stop removes allowance",
        lambda: get("networkpolicy", "istio-ambient-" + pair) is None,
    )
    current = rpc(
        "OpenShell/GetSandbox",
        {"name": name, "workspaceScope": {"workspace": "default"}},
    )["sandbox"]
    rpc(
        "SandboxUpdates/UpdateSandbox",
        {
            "name": name,
            "workspaceScope": {"workspace": "default"},
            "expectedResourceVersion": current["metadata"]["resourceVersion"],
            "environment": {"values": {"AMBIENT_UPDATED": "true"}},
        },
    )
    cli("sandbox", "start", name)
    until(
        "restart Ready",
        lambda: rpc(
            "OpenShell/GetSandbox",
            {
                "name": name,
                "workspaceScope": {"workspace": "default"},
            },
        )["sandbox"]
        .get("status", {})
        .get("phase")
        == "SANDBOX_PHASE_READY",
    )
    until(
        "restart recreates allowance",
        lambda: get("networkpolicy", "istio-ambient-" + pair),
    )
    until("restarted supervisor Pod Ready", lambda: supervisor_ready(pair))
    allowed(name)
    updated = cli(
        "sandbox",
        "exec",
        "--name",
        name,
        "--no-tty",
        "--",
        "python3",
        "-c",
        'import os; print(os.environ["AMBIENT_UPDATED"])',
    )
    assert updated.stdout.strip() == "true"
    cli("sandbox", "delete", name)
    until(
        "delete removes allowance",
        lambda: get("networkpolicy", "istio-ambient-" + pair) is None,
    )
    passed(
        "stopped update/start and delete automatically reconcile Pod generations and policies"
    )
    (output / "summary.json").write_text(
        json.dumps({"passed": checks}, indent=2) + "\n"
    )
finally:
    if protection_missing:
        kube(
            "apply",
            "-f",
            str(ROOT / "examples/istio-ambient/deploy/protection.yaml"),
            ok=False,
        )
    if paused:
        kube(
            "-n",
            "openshell",
            "scale",
            "deployment/istio-ambient",
            "--replicas=1",
            ok=False,
        )
    for sandbox in created:
        cli("sandbox", "delete", sandbox, ok=False)
