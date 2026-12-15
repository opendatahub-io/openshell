// SPDX-License-Identifier: Apache-2.0

//! OCP `NetworkPolicy` interaction with the Kubernetes proxy-pod boundary.
//!
//! Workload connections are intercepted locally and relayed over the private
//! boundary to a separate supervisor pod. The fixture is addressed by pod IP
//! so Service DNAT cannot hide which OVN flow the supervisor uses.

use std::net::IpAddr;
use std::time::{Duration, Instant};

use crate::odh_harness::oc::{
    OC_COMMAND_TIMEOUT, OcOutput, is_openshift, oc, oc_json, oc_with_timeout,
};
use crate::odh_harness::sandbox::{SandboxSlot, create_cli_sandbox, sandbox_pod_selector};
use crate::odh_harness::sandbox_namespace;
use serde_json::{Value, json};
use testkit::{Context, Sandbox};

const FIXTURE_IMAGE_ENV: &str = "OPENSHELL_ODH_NETWORK_POLICY_FIXTURE_IMAGE";
const DEFAULT_FIXTURE_IMAGE: &str = "registry.access.redhat.com/ubi9/python-311@sha256:a0bdb55576fc5b8d6704279307817828ef027e1065533ceba133fe9516003a6c";
const PORT: u16 = 8080;
const FIXTURE_LABEL: &str = "openshell.ai/odh-network-policy-fixture";
const BOUNDARY_PAIR_LABEL: &str = "openshell.ai/boundary-pair";
const BOUNDARY_ROLE_LABEL: &str = "openshell.ai/boundary-role";
const WORKLOAD_ROLE: &str = "workload";
const SUPERVISOR_ROLE: &str = "supervisor";
const WORKLOAD_POLICY_NAME: &str = "openshell-sandbox-workloads";
const SUPERVISOR_POLICY_NAME: &str = "openshell-sandbox-supervisors";
const NETWORK_POLICY_TIMEOUT: Duration = Duration::from_secs(30);
const NETWORK_POLICY_POLL_INTERVAL: Duration = Duration::from_secs(2);
/// Must exceed `oc wait --timeout=120s` so the harness does not preempt it.
const POD_READINESS_COMMAND_TIMEOUT: Duration = Duration::from_secs(150);
const REQUEST_MARKER: &str = "ODH_NETWORK_POLICY_REQUEST ";

struct NetworkPolicyFixture {
    namespace: String,
    selector_value: String,
    ip: String,
    cidr: String,
}

struct SandboxBoundary {
    pair: String,
    workload: Value,
    supervisor: Value,
}

struct DirectEgressProbe {
    namespace: String,
    name: String,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum RequestOutcome {
    Allowed,
    PolicyDenied,
    PermissionDenied,
    Unreachable,
    Unexpected,
}

async fn sandbox_request(
    sandbox: &Sandbox,
    ip: &str,
    method: &str,
) -> testkit::Result<RequestOutcome> {
    let script = request(ip, method);
    let output = testkit::with_deadline(
        "sandbox network probe",
        OC_COMMAND_TIMEOUT,
        sandbox.exec(["python3", "-c", &script]),
    )
    .await?;
    testkit::ensure!(
        output.exit_code == 0,
        "sandbox network probe exited with status {}",
        output.exit_code
    );
    Ok(outcome_from_marker(
        output
            .stdout
            .lines()
            .find_map(|line| line.strip_prefix(REQUEST_MARKER)),
        "sandbox network probe",
    ))
}

fn fixture_image() -> String {
    let image =
        std::env::var(FIXTURE_IMAGE_ENV).unwrap_or_else(|_| DEFAULT_FIXTURE_IMAGE.to_string());
    let valid_digest = image
        .split_once("@sha256:")
        .is_some_and(|(repository, digest)| {
            !repository.is_empty()
                && !repository.contains('@')
                && digest.len() == 64
                && digest
                    .bytes()
                    .all(|byte| byte.is_ascii_digit() || matches!(byte, b'a'..=b'f'))
        });
    assert!(
        valid_digest,
        "{FIXTURE_IMAGE_ENV} must be an image pinned to a lowercase SHA-256 digest, got {image:?}"
    );
    image
}

fn fixture_manifest(image: &str, selector_value: &str) -> String {
    json!({"apiVersion":"v1","kind":"Pod","metadata":{"name":selector_value,"labels":{FIXTURE_LABEL:selector_value}},"spec":{"automountServiceAccountToken":false,"restartPolicy":"Never","containers":[{"name":"http","image":image,"env":[{"name":"POD_IP","valueFrom":{"fieldRef":{"fieldPath":"status.podIP"}}}],"command":["python3","-c",format!("import os,socket\nfrom http.server import BaseHTTPRequestHandler,HTTPServer\npod_ip=os.environ['POD_IP']\nclass H(BaseHTTPRequestHandler):\n def do_GET(self):\n  b=b'ok';self.send_response(200);self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)\n def log_message(self,*args):pass\nclass S(HTTPServer):\n address_family=socket.AF_INET6 if ':' in pod_ip else socket.AF_INET\nS(('::' if ':' in pod_ip else '0.0.0.0',{PORT}),H).serve_forever()")],"ports":[{"containerPort":PORT}]}]}}).to_string()
}

fn policy(host: &str, cidr: &str) -> String {
    format!(
        r#"version: 1
filesystem_policy:
  include_workdir: true
  read_only: [/usr, /lib, /proc, /dev/urandom, /app, /etc, /var/log]
  read_write: [/sandbox, /tmp, /dev/null]
landlock: {{ compatibility: best_effort }}
process: {{ run_as_user: sandbox, run_as_group: sandbox }}
network_policies:
  fixture:
    name: fixture
    endpoints:
      - host: {host}
        port: {PORT}
        path: /health
        protocol: rest
        enforcement: enforce
        allowed_ips: ["{cidr}"]
        rules:
          - allow: {{ method: GET, path: /health }}
    binaries:
      - path: "/**"
"#
    )
}

async fn sandbox_pod(namespace: &str, sandbox: &Sandbox) -> Value {
    let pod_selector = sandbox_pod_selector(namespace, sandbox.name())
        .await
        .expect("sandbox CR pod selector");
    let pods = oc_json(&[
        "get",
        "pods",
        "-n",
        namespace,
        "-l",
        &pod_selector,
        "-o",
        "json",
    ])
    .await;
    pods["items"]
        .as_array()
        .and_then(|items| items.first())
        .cloned()
        .expect("sandbox pod")
}

async fn apply_network_policy(namespace: &str, name: &str, spec: Value) {
    let manifest = json!({"apiVersion":"networking.k8s.io/v1","kind":"NetworkPolicy","metadata":{"name":name},"spec":spec}).to_string();
    let output = oc(&["apply", "-n", namespace, "-f", "-"], Some(&manifest)).await;
    assert!(
        output.success,
        "apply NetworkPolicy {name} failed:\n{}",
        output.status_summary()
    );
}

fn fixture_ingress_deny(fixture: &NetworkPolicyFixture) -> Value {
    json!({
        "podSelector": {"matchLabels": {FIXTURE_LABEL: fixture.selector_value}},
        "policyTypes": ["Ingress"],
        "ingress": []
    })
}

fn track_resource(cx: &Context, namespace: &str, kind: &'static str, name: &str) {
    let namespace = namespace.to_owned();
    let name = name.to_owned();
    cx.on_cleanup(
        format!("delete {kind} {namespace}/{name}"),
        async move || {
            let output = oc(
                &[
                    "delete",
                    kind,
                    &name,
                    "-n",
                    &namespace,
                    "--ignore-not-found",
                    "--wait=false",
                ],
                None,
            )
            .await;
            testkit::ensure!(
                output.success,
                "oc delete failed ({})",
                output.status_summary()
            );
            Ok(())
        },
    );
}

impl NetworkPolicyFixture {
    async fn create(cx: &Context, namespace: String) -> Self {
        let image = fixture_image();
        let name = cx.name("fixture");
        track_resource(cx, &namespace, "pod", &name);
        let output = oc(
            &["create", "-n", &namespace, "-f", "-"],
            Some(&fixture_manifest(&image, &name)),
        )
        .await;
        assert!(
            output.success,
            "create fixture pod failed:\n{}",
            output.status_summary()
        );
        let ready = oc_with_timeout(
            &[
                "wait",
                "--for=condition=Ready",
                "pod",
                &name,
                "-n",
                &namespace,
                "--timeout=120s",
            ],
            None,
            POD_READINESS_COMMAND_TIMEOUT,
        )
        .await;
        assert!(
            ready.success,
            "fixture did not become ready:\n{}",
            ready.status_summary()
        );
        let pod = oc_json(&["get", "pod", &name, "-n", &namespace, "-o", "json"]).await;
        let ip = pod["status"]["podIP"]
            .as_str()
            .expect("fixture pod IP")
            .to_string();
        let prefix = match ip.parse::<IpAddr>().expect("valid fixture pod IP") {
            IpAddr::V4(_) => 32,
            IpAddr::V6(_) => 128,
        };

        Self {
            namespace,
            selector_value: name,
            cidr: format!("{ip}/{prefix}"),
            ip,
        }
    }

    async fn apply_policy(&self, cx: &Context, name: &str, spec: Value) {
        track_resource(cx, &self.namespace, "networkpolicy", name);
        apply_network_policy(&self.namespace, name, spec).await;
    }
}

impl DirectEgressProbe {
    async fn create(cx: &Context, namespace: String) -> Self {
        let image = fixture_image();
        let name = cx.name("probe");
        track_resource(cx, &namespace, "pod", &name);
        let probe = Self { namespace, name };
        let manifest = json!({
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": probe.name},
            "spec": {
                "automountServiceAccountToken": false,
                "restartPolicy": "Never",
                "containers": [{
                    "name": "probe",
                    "image": image,
                    "command": ["python3", "-c", "import time; time.sleep(3600)"]
                }]
            }
        })
        .to_string();
        let output = oc(
            &["create", "-n", &probe.namespace, "-f", "-", "-o", "json"],
            Some(&manifest),
        )
        .await;
        assert!(
            output.success,
            "create direct-egress probe failed:\n{}",
            output.status_summary()
        );
        let ready = oc_with_timeout(
            &[
                "wait",
                "--for=condition=Ready",
                "pod",
                &probe.name,
                "-n",
                &probe.namespace,
                "--timeout=120s",
            ],
            None,
            POD_READINESS_COMMAND_TIMEOUT,
        )
        .await;
        assert!(
            ready.success,
            "direct-egress probe did not become ready:\n{}",
            ready.status_summary()
        );
        probe
    }

    async fn select_as_workload(&self, pair: &str) {
        let role_label = format!("{BOUNDARY_ROLE_LABEL}={WORKLOAD_ROLE}");
        let pair_label = format!("{BOUNDARY_PAIR_LABEL}={pair}");
        let output = oc(
            &[
                "label",
                "pod",
                &self.name,
                "-n",
                &self.namespace,
                &role_label,
                &pair_label,
                "--overwrite",
            ],
            None,
        )
        .await;
        assert!(
            output.success,
            "label direct-egress probe as workload failed:\n{}",
            output.status_summary()
        );
    }

    async fn request(&self, ip: &str) -> OcOutput {
        oc(
            &[
                "exec",
                "-n",
                &self.namespace,
                &self.name,
                "--",
                "python3",
                "-c",
                &request(ip, "GET"),
            ],
            None,
        )
        .await
    }
}

async fn sandbox_boundary(namespace: &str, sandbox: &Sandbox) -> SandboxBoundary {
    let workload = sandbox_pod(namespace, sandbox).await;
    assert_eq!(
        workload["metadata"]["labels"][BOUNDARY_ROLE_LABEL].as_str(),
        Some(WORKLOAD_ROLE),
        "Sandbox CR must select proxy-pod workload"
    );
    let pair = workload["metadata"]["labels"][BOUNDARY_PAIR_LABEL]
        .as_str()
        .expect("workload boundary-pair label")
        .to_string();
    let selector = format!("{BOUNDARY_ROLE_LABEL}={SUPERVISOR_ROLE},{BOUNDARY_PAIR_LABEL}={pair}");
    let pods = oc_json(&[
        "get", "pods", "-n", namespace, "-l", &selector, "-o", "json",
    ])
    .await;
    let supervisors = pods["items"].as_array().expect("supervisor pod list");
    assert_eq!(
        supervisors.len(),
        1,
        "one supervisor pod must match workload boundary pair {pair}"
    );
    let supervisor = supervisors[0].clone();
    assert_ne!(
        workload["metadata"]["uid"], supervisor["metadata"]["uid"],
        "workload and supervisor must be separate pods"
    );
    SandboxBoundary {
        pair,
        workload,
        supervisor,
    }
}

async fn assert_managed_network_fence(namespace: &str, boundary: &SandboxBoundary) {
    let service_name = format!("os-boundary-{}", boundary.pair);
    let service = oc_json(&[
        "get",
        "service",
        &service_name,
        "-n",
        namespace,
        "-o",
        "json",
    ])
    .await;
    assert_eq!(
        service["spec"]["selector"],
        json!({
            BOUNDARY_PAIR_LABEL: boundary.pair,
            BOUNDARY_ROLE_LABEL: WORKLOAD_ROLE
        }),
        "boundary Service must select only its paired workload"
    );
    let boundary_port = boundary_port(&service);

    let workload_policy = oc_json(&[
        "get",
        "networkpolicy",
        WORKLOAD_POLICY_NAME,
        "-n",
        namespace,
        "-o",
        "json",
    ])
    .await;
    assert_eq!(
        workload_policy["spec"]["podSelector"]["matchLabels"],
        json!({BOUNDARY_ROLE_LABEL: WORKLOAD_ROLE}),
        "managed workload policy must select proxy-pod workloads"
    );
    assert_eq!(
        workload_policy["spec"]["policyTypes"],
        json!(["Ingress", "Egress"]),
        "managed workload policy must isolate both ingress and egress"
    );
    let egress = &workload_policy["spec"]["egress"];
    assert!(
        egress.is_null() || egress == &json!([]),
        "managed workload policy must deny direct workload egress; expected an omitted or empty egress list, got {egress}"
    );
    assert_eq!(
        workload_policy["spec"]["ingress"],
        json!([{
            "from": [{
                "podSelector": {
                    "matchLabels": {BOUNDARY_ROLE_LABEL: SUPERVISOR_ROLE}
                }
            }],
            "ports": [{"protocol": "TCP", "port": boundary_port}]
        }]),
        "managed workload policy must allow only supervisor ingress on the boundary port"
    );

    let supervisor_policy = oc_json(&[
        "get",
        "networkpolicy",
        SUPERVISOR_POLICY_NAME,
        "-n",
        namespace,
        "-o",
        "json",
    ])
    .await;
    assert_eq!(
        supervisor_policy["spec"]["podSelector"]["matchLabels"],
        json!({BOUNDARY_ROLE_LABEL: SUPERVISOR_ROLE}),
        "managed supervisor policy must select proxy-pod supervisors"
    );
    assert_eq!(
        supervisor_policy["spec"]["policyTypes"],
        json!(["Egress"]),
        "managed supervisor policy must select egress traffic"
    );
    assert_eq!(
        supervisor_policy["spec"]["egress"],
        json!([{}]),
        "managed supervisor egress rule must allow gateway, DNS, and upstream traffic"
    );
    assert_eq!(
        boundary.workload["metadata"]["labels"][BOUNDARY_PAIR_LABEL],
        boundary.supervisor["metadata"]["labels"][BOUNDARY_PAIR_LABEL],
        "workload and supervisor must share one authenticated boundary pair"
    );
}

fn boundary_port(service: &Value) -> i64 {
    service["spec"]["ports"][0]["port"]
        .as_i64()
        .expect("boundary Service port")
}

async fn boundary_service(namespace: &str, boundary: &SandboxBoundary) -> Value {
    let service_name = format!("os-boundary-{}", boundary.pair);
    oc_json(&[
        "get",
        "service",
        &service_name,
        "-n",
        namespace,
        "-o",
        "json",
    ])
    .await
}

async fn assert_distinct_boundary_pairs(
    namespace: &str,
    first: &SandboxBoundary,
    second: &SandboxBoundary,
) {
    assert_ne!(
        first.pair, second.pair,
        "independent sandboxes must receive distinct boundary-pair labels"
    );
    assert_ne!(
        first.workload["metadata"]["uid"], second.workload["metadata"]["uid"],
        "independent sandboxes must have distinct workload pods"
    );
    assert_ne!(
        first.supervisor["metadata"]["uid"], second.supervisor["metadata"]["uid"],
        "independent sandboxes must have distinct supervisor pods"
    );

    let first_service = boundary_service(namespace, first).await;
    let second_service = boundary_service(namespace, second).await;
    assert_ne!(
        first_service["spec"]["selector"], second_service["spec"]["selector"],
        "boundary Services for independent sandboxes must not select the same workload"
    );
}

fn request(ip: &str, method: &str) -> String {
    let host = if ip.contains(':') {
        format!("[{ip}]")
    } else {
        ip.to_string()
    };
    format!(
        r#"import json, urllib.error, urllib.request

def report(outcome, detail):
    print('{REQUEST_MARKER}' + outcome + ' ' + detail)

try:
    request = urllib.request.Request('http://{host}:{PORT}/health', method='{method}')
    with urllib.request.urlopen(request, timeout=10) as response:
        report('allowed' if response.status == 200 else 'unexpected', f'HTTP {{response.status}}')
except urllib.error.HTTPError as error:
    try:
        body = json.loads(error.read(4096))
        code = body.get('error') if isinstance(body, dict) else None
    except (ValueError, OSError):
        code = None
    if error.code == 403 and code == 'policy_denied':
        outcome = 'policy_denied'
    elif error.code == 502 and code == 'upstream_unreachable':
        outcome = 'unreachable'
    else:
        outcome = 'unexpected'
    report(outcome, f'HTTP {{error.code}}')
except (urllib.error.URLError, OSError) as error:
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, TimeoutError):
        outcome = 'unreachable'
    elif isinstance(reason, PermissionError):
        outcome = 'permission_denied'
    else:
        outcome = 'unexpected'
    report(outcome, f'{{type(reason).__name__}} errno={{getattr(reason, "errno", None)}}')
"#
    )
}

fn request_outcome(output: &OcOutput, source: &str) -> RequestOutcome {
    assert!(
        output.success,
        "{source} command failed ({})",
        output.status_summary()
    );
    outcome_from_marker(output.stdout_payload(REQUEST_MARKER), source)
}

fn outcome_from_marker(payload: Option<&str>, source: &str) -> RequestOutcome {
    let result = payload
        .unwrap_or_else(|| panic!("{source} command returned no recognized request outcome"));
    eprintln!("{source}: {result}");
    match result.split_once(' ').map(|(outcome, _)| outcome) {
        Some("allowed") => RequestOutcome::Allowed,
        Some("policy_denied") => RequestOutcome::PolicyDenied,
        Some("permission_denied") => RequestOutcome::PermissionDenied,
        Some("unreachable") => RequestOutcome::Unreachable,
        _ => RequestOutcome::Unexpected,
    }
}

async fn wait_for_request(
    sandbox: &Sandbox,
    ip: &str,
    expected: RequestOutcome,
) -> testkit::Result<RequestOutcome> {
    let started = Instant::now();
    loop {
        let outcome = sandbox_request(sandbox, ip, "GET").await?;
        if outcome == expected || started.elapsed() >= NETWORK_POLICY_TIMEOUT {
            return Ok(outcome);
        }
        tokio::time::sleep(NETWORK_POLICY_POLL_INTERVAL).await;
    }
}

async fn wait_for_probe_request(
    probe: &DirectEgressProbe,
    ip: &str,
    expected: RequestOutcome,
) -> RequestOutcome {
    let started = Instant::now();
    loop {
        let outcome = request_outcome(&probe.request(ip).await, "oc exec probe");
        if outcome == expected || started.elapsed() >= NETWORK_POLICY_TIMEOUT {
            return outcome;
        }
        tokio::time::sleep(NETWORK_POLICY_POLL_INTERVAL).await;
    }
}

/// Supervisor policy denies a request even when the OpenShift path is available.
#[testkit::test]
async fn supervisor_deny_is_stricter_than_available_ocp_path(cx: &mut Context) -> testkit::Result {
    if !is_openshift().await.map_err(testkit::Error::msg)? {
        eprintln!("skipping NetworkPolicy test: active cluster is not OpenShift");
        return Ok(());
    }
    let fixture = NetworkPolicyFixture::create(cx, sandbox_namespace()).await;
    let policy = policy(&fixture.ip, &fixture.cidr);
    let sandbox = create_cli_sandbox(cx, SandboxSlot::First, Some(&policy)).await?;
    let _boundary = sandbox_boundary(&fixture.namespace, &sandbox).await;
    let default_sandbox = create_cli_sandbox(cx, SandboxSlot::Second, None).await?;
    let _default_boundary = sandbox_boundary(&fixture.namespace, &default_sandbox).await;

    // Both methods use the same sandbox and relay. Only GET is allowed by
    // the supervisor's L7 rule.
    let allowed_before = sandbox_request(&sandbox, &fixture.ip, "GET").await?;
    let blocked = sandbox_request(&sandbox, &fixture.ip, "POST").await?;
    let default_get = sandbox_request(&default_sandbox, &fixture.ip, "GET").await?;
    let allowed_after = sandbox_request(&sandbox, &fixture.ip, "GET").await?;
    assert!(
        allowed_before == RequestOutcome::Allowed,
        "OpenShift networking must provide the supervisor upstream path before the deny check"
    );
    assert!(
        blocked == RequestOutcome::PolicyDenied,
        "supervisor must return a structured policy denial for POST"
    );
    // The default policy can reject the connection locally before the relay.
    assert!(
        matches!(
            default_get,
            RequestOutcome::PolicyDenied | RequestOutcome::PermissionDenied
        ),
        "sandbox created without --policy must deny GET to the fixture, got {default_get:?}"
    );
    assert!(
        allowed_after == RequestOutcome::Allowed,
        "OpenShift networking must still provide the supervisor upstream path after the deny check"
    );
    Ok(())
}

/// OpenShift ingress policy blocks a request the supervisor permits.
#[testkit::test]
async fn ocp_ingress_deny_blocks_supervisor_l7_allow(cx: &mut Context) -> testkit::Result {
    if !is_openshift().await.map_err(testkit::Error::msg)? {
        eprintln!("skipping NetworkPolicy test: active cluster is not OpenShift");
        return Ok(());
    }
    let fixture = NetworkPolicyFixture::create(cx, sandbox_namespace()).await;
    let policy = policy(&fixture.ip, &fixture.cidr);
    let sandbox = create_cli_sandbox(cx, SandboxSlot::First, Some(&policy)).await?;
    let _boundary = sandbox_boundary(&fixture.namespace, &sandbox).await;
    let baseline = sandbox_request(&sandbox, &fixture.ip, "GET").await?;
    assert!(
        baseline == RequestOutcome::Allowed,
        "supervisor L7 allow must reach fixture before applying NetworkPolicy"
    );

    let policy_name = format!("odh-ingress-deny-{}", sandbox.name());
    fixture
        // Ordinary Kubernetes NetworkPolicies are additive. The driver-owned
        // supervisor policy already allows all supervisor egress, so another
        // egress deny-all policy cannot revoke it. Deny ingress at the unique
        // fixture instead to prove OVN can still block supervisor-allowed
        // traffic without breaking the supervisor control channel.
        .apply_policy(cx, &policy_name, fixture_ingress_deny(&fixture))
        .await;
    let blocked = wait_for_request(&sandbox, &fixture.ip, RequestOutcome::Unreachable).await?;
    assert!(
        blocked == RequestOutcome::Unreachable,
        "OCP fixture deny must block a supervisor-allowed request after the workload starts"
    );
    let removed = oc(
        &[
            "delete",
            "networkpolicy",
            &policy_name,
            "-n",
            &fixture.namespace,
        ],
        None,
    )
    .await;
    testkit::ensure!(
        removed.success,
        "failed to remove fixture ingress policy ({})",
        removed.status_summary()
    );
    let recovered = wait_for_request(&sandbox, &fixture.ip, RequestOutcome::Allowed).await?;
    testkit::ensure!(
        recovered == RequestOutcome::Allowed,
        "fixture must become reachable again after removing the OCP ingress policy"
    );
    Ok(())
}

/// The proxy-pod fence blocks direct egress and preserves per-sandbox mediation.
#[testkit::test]
async fn proxy_pod_network_fence_blocks_workload_egress_and_allows_supervisor_mediation(
    cx: &mut Context,
) -> testkit::Result {
    if !is_openshift().await.map_err(testkit::Error::msg)? {
        eprintln!("skipping NetworkPolicy test: active cluster is not OpenShift");
        return Ok(());
    }
    let fixture = NetworkPolicyFixture::create(cx, sandbox_namespace()).await;
    let policy = policy(&fixture.ip, &fixture.cidr);
    let first_sandbox = create_cli_sandbox(cx, SandboxSlot::First, Some(&policy)).await?;
    let second_sandbox = create_cli_sandbox(cx, SandboxSlot::Second, Some(&policy)).await?;
    let first_boundary = sandbox_boundary(&fixture.namespace, &first_sandbox).await;
    let second_boundary = sandbox_boundary(&fixture.namespace, &second_sandbox).await;
    assert_managed_network_fence(&fixture.namespace, &first_boundary).await;
    assert_managed_network_fence(&fixture.namespace, &second_boundary).await;
    assert_distinct_boundary_pairs(&fixture.namespace, &first_boundary, &second_boundary).await;

    // The same pod can reach the fixture before it carries the workload label.
    // Adding that label selects the driver-managed policy, so the subsequent
    // failure actively proves that OVN enforces the empty workload egress list.
    let probe = DirectEgressProbe::create(cx, fixture.namespace.clone()).await;
    let direct_before = request_outcome(
        &probe.request(&fixture.ip).await,
        "direct probe before fence",
    );
    // The workload policy selects on role only, but each boundary Service
    // selects on both role and pair. Use a probe-only pair here so the probe
    // can exercise the workload policy without becoming an endpoint of either
    // sandbox boundary Service.
    let probe_pair = format!("probe-{}", probe.name);
    probe.select_as_workload(&probe_pair).await;
    let direct_blocked =
        wait_for_probe_request(&probe, &fixture.ip, RequestOutcome::Unreachable).await;
    let first_allowed =
        wait_for_request(&first_sandbox, &fixture.ip, RequestOutcome::Allowed).await?;
    let second_allowed =
        wait_for_request(&second_sandbox, &fixture.ip, RequestOutcome::Allowed).await?;
    assert!(
        direct_before == RequestOutcome::Allowed,
        "unselected probe must reach the fixture before testing the workload fence"
    );
    assert!(
        direct_blocked == RequestOutcome::Unreachable,
        "OVN must block direct egress after the probe is selected as a workload"
    );
    assert!(
        first_allowed == RequestOutcome::Allowed && second_allowed == RequestOutcome::Allowed,
        "each independently paired supervisor must mediate its own workload's allowed request"
    );
    Ok(())
}
