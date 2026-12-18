// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

//! Gateway failover coverage for an external-PostgreSQL HA deployment.
//!
//! This test is ignored by default because it deletes a gateway pod. The ODH
//! standalone suite exposes it for explicit runs on a dedicated HA deployment.
//! The test keeps the client's
//! local endpoint stable while switching its pod port-forward
//! from the deleted replica to a surviving replica, then verifies that the
//! original client reconnects.

use std::net::TcpListener;
use std::panic::AssertUnwindSafe;
use std::process::Stdio;
use std::time::Duration;

use base64::Engine as _;
use futures_util::FutureExt as _;
use serde_json::Value;
use testkit::{Cli, CliChild, CliOutput, Context};
use tokio::process::Child;
use tokio::time::{Instant, sleep, timeout};

use crate::odh_harness::WORKLOAD_IMAGE;
use crate::odh_harness::oc::{
    is_openshift, oc_command, oc_get_json, oc_json, oc_with_timeout, pod_is_ready,
};
use crate::odh_harness::sandbox::sandbox_pod_selector;

// constants
const GATEWAY_SELECTOR_ENV: &str = "OPENSHELL_ODH_HA_GATEWAY_SELECTOR";
const GATEWAY_NAME_ENV: &str = "OPENSHELL_ODH_HA_GATEWAY_NAME";
const GATEWAY_PORT: u16 = 8080;
const POD_READY_TIMEOUT: Duration = Duration::from_secs(120); // sets timeouts
const SESSION_TIMEOUT: Duration = Duration::from_secs(60);
const CREATE_TIMEOUT: Duration = Duration::from_secs(300);
const CREATE_RECOVERY_TIMEOUT: Duration = Duration::from_secs(120);
const CLI_COMMAND_TIMEOUT: Duration = Duration::from_secs(120);
// Polling must make progress even if one request stalls; the enclosing loops
// retain the larger scenario budgets.
const CLI_POLL_ATTEMPT_TIMEOUT: Duration = Duration::from_secs(30);
const ROUTE_STATUS_TIMEOUT: Duration = Duration::from_secs(120);
// Allow the pod's default 30-second termination grace period while staying
// below the CLI's one-minute reconnect window.
const PORT_FORWARD_EXIT_TIMEOUT: Duration = Duration::from_secs(45);
const PORT_FORWARD_BIND_ATTEMPTS: usize = 3;
const PORT_FORWARD_REBIND_TIMEOUT: Duration = Duration::from_secs(10);
const SANDBOX_DELETION_TIMEOUT: Duration = Duration::from_secs(300);
const SESSION_START_ATTEMPTS: usize = 3;
// The CLI only opens its reconnect window after an attachment has survived
// two seconds. Keep a one-second margin so pod deletion cannot race that
// threshold on a slow runner.
const SESSION_ESTABLISHED_DURATION: Duration = Duration::from_secs(3);
const POLL_INTERVAL: Duration = Duration::from_secs(2);
const SENTINEL: &str = "odh-ha-workspace-sentinel"; // marker written to disk to test file persistence
const OUTPUT_MARKER: &str = "odh-ha-session-alive"; // prefix for a process-specific heartbeat used to detect workload restarts

struct GatewayPod {
    name: String,
    ready: bool,
} // tracks pod readiness

struct PodPortForward {
    endpoint: String,
    port: u16,
    child: Child,
} // tracks a local tunnel directly to a single pod

struct SessionMarker {
    process_id: String,
    emitted_at: u64,
}

fn gateway_selector(release: &str) -> String {
    std::env::var(GATEWAY_SELECTOR_ENV).unwrap_or_else(|_| {
        format!("app.kubernetes.io/name=openshell,app.kubernetes.io/instance={release}")
    })
}

async fn gateway_pods(namespace: &str, selector: &str) -> Result<Vec<GatewayPod>, String> {
    let pods = oc_get_json(&["get", "pods", "-n", namespace, "-l", selector, "-o", "json"]).await?;
    Ok(pods["items"]
        .as_array()
        .ok_or_else(|| "gateway pod list should contain items".to_string())?
        .iter()
        .filter_map(|pod| {
            pod["metadata"]["name"].as_str().map(|name| GatewayPod {
                name: name.to_string(),
                ready: pod_is_ready(pod),
            })
        })
        .collect())
} // uses pod_is_ready() on the array of gateway pods

async fn wait_for_gateway_pod_ready(namespace: &str, selector: &str, pod_name: &str) {
    let mut last_observation = "no pod query completed".to_string();
    let result = timeout(POD_READY_TIMEOUT, async {
        loop {
            match gateway_pods(namespace, selector).await {
                Ok(pods) if pods.iter().any(|pod| pod.name == pod_name && pod.ready) => return,
                Ok(pods) => {
                    last_observation = format!(
                        "gateway pod {pod_name} was not Ready; observed {} gateway pod(s)",
                        pods.len()
                    );
                }
                Err(error) => last_observation = error,
            }
            sleep(POLL_INTERVAL).await;
        }
    })
    .await;
    assert!(
        result.is_ok(),
        "gateway pod {pod_name} did not become Ready within {POD_READY_TIMEOUT:?}; last observation: {last_observation}"
    );
} // continuously polls OpenShift until a specific pre-existing gateway is ready

fn configured_gateway_name() -> String {
    std::env::var("OPENSHELL_GATEWAY")
        .or_else(|_| std::env::var(GATEWAY_NAME_ENV))
        .unwrap_or_else(|_| {
            panic!(
                "set OPENSHELL_GATEWAY or {GATEWAY_NAME_ENV} to the configured mTLS gateway name"
            )
        })
}

/// Matches the CLI transport-close forms expected when a pod port-forward
/// disconnects. Keep this in sync with the core classifier without importing
/// the full product crate into the standalone E2E workspace.
fn is_expected_transport_close_message(message: &str) -> bool {
    let message = message.to_ascii_lowercase();
    [
        "h2 protocol error",
        "broken pipe",
        "connection reset",
        "connection aborted",
        "connection closed",
        "connection error",
        "error reading a body from connection",
        "peer closed connection",
        "unexpected eof",
        "cancelled",
        "canceled",
    ]
    .iter()
    .any(|expected| message.contains(expected))
}

// Keep the registered gateway identity so direct requests still use its mTLS credentials.
fn direct_cli(cli: &Cli, endpoint: &str, args: &[&str]) -> testkit::Result<CliChild> {
    let gateway_name = configured_gateway_name();
    cli.spawn_with_stdin(
        ["--gateway", &gateway_name, "--gateway-endpoint", endpoint]
            .into_iter()
            .chain(args.iter().copied()),
        Stdio::null(),
    )
}

async fn direct_output(
    cli: &Cli,
    endpoint: &str,
    args: &[&str],
    budget: Duration,
) -> Result<CliOutput, String> {
    direct_cli(cli, endpoint, args)
        .map_err(|error| error.to_string())?
        .output(budget)
        .await
        .map_err(|error| error.to_string())
}

async fn delete_sandbox(cli: &Cli, endpoint: &str, name: &str) -> Result<(), String> {
    direct_output(
        cli,
        endpoint,
        &["sandbox", "delete", name],
        CLI_COMMAND_TIMEOUT,
    )
    .await?
    .success()
    .map(|_| ())
    .map_err(|error| error.to_string())
}

async fn assert_route_client_connected(phase: &str) {
    let mut last_observation = "no status response received".to_string();
    let result = timeout(ROUTE_STATUS_TIMEOUT, async {
        loop {
            let gateway_name = configured_gateway_name();
            // Resolve the Route from the registration independently of any
            // direct endpoint override inherited by testkit.
            let binary = std::env::var_os("OPENSHELL_BIN")
                .filter(|value| !value.is_empty())
                .unwrap_or_else(|| "openshell".into());
            let mut command = tokio::process::Command::new(binary);
            command
                .args(["--gateway", &gateway_name, "status", "--output", "json"])
                .env_remove("OPENSHELL_GATEWAY_ENDPOINT")
                .stdin(Stdio::null())
                .kill_on_drop(true);
            let output = match timeout(CLI_POLL_ATTEMPT_TIMEOUT, command.output()).await {
                Ok(Ok(output)) => output,
                Ok(Err(error)) => {
                    last_observation = format!("failed to run status: {error}");
                    sleep(POLL_INTERVAL).await;
                    continue;
                }
                Err(_) => {
                    last_observation =
                        format!("status command timed out after {CLI_POLL_ATTEMPT_TIMEOUT:?}");
                    sleep(POLL_INTERVAL).await;
                    continue;
                }
            };
            match serde_json::from_slice::<Value>(&output.stdout) {
                Ok(status) => {
                    let connection = status["status"].as_str();
                    let authentication = status["authentication"]["status"].as_str();
                    if output.status.success()
                        && connection == Some("connected")
                        && authentication == Some("authenticated")
                    {
                        return;
                    }
                    last_observation = format!(
                        "exit {:?}, status {connection:?}, authentication {authentication:?}",
                        output.status.code()
                    );
                }
                Err(error) => {
                    last_observation = format!(
                        "exit {:?}, invalid status JSON: {error}",
                        output.status.code()
                    );
                }
            }
            sleep(POLL_INTERVAL).await;
        }
    })
    .await;
    assert!(
        result.is_ok(),
        "authenticated openshell status through the configured Route did not connect {phase} gateway failover within {ROUTE_STATUS_TIMEOUT:?}; last observation: {last_observation}"
    );
}

async fn assert_ha_deployment(namespace: &str, selector: &str) {
    let deployments = oc_json(&[
        "get",
        "deployments",
        "-n",
        namespace,
        "-l",
        selector,
        "-o",
        "json",
    ])
    .await;
    let items = deployments["items"]
        .as_array()
        .expect("gateway deployment list should contain items");
    assert_eq!(
        items.len(),
        1,
        "HA test requires exactly one gateway Deployment selected by '{selector}'"
    );
    let deployment = &items[0];
    assert!(
        deployment["spec"]["replicas"]
            .as_u64()
            .is_some_and(|n| n >= 2),
        "HA test requires a gateway Deployment configured for at least two replicas"
    );
    let containers = deployment["spec"]["template"]["spec"]["containers"]
        .as_array()
        .expect("gateway Deployment should contain containers");
    let secret_name = containers
        .iter()
        .find_map(|container| {
            container["env"].as_array().and_then(|env| {
                env.iter().find_map(|entry| {
                    (entry["name"].as_str() == Some("OPENSHELL_DB_URL")
                        && entry["valueFrom"]["secretKeyRef"]["key"].as_str() == Some("uri"))
                    .then(|| entry["valueFrom"]["secretKeyRef"]["name"].as_str())
                    .flatten()
                    .filter(|name| !name.is_empty())
                })
            })
        })
        .expect("HA test requires OPENSHELL_DB_URL to reference a nonempty uri key in a Secret");
    let secret = oc_json(&["get", "secret", secret_name, "-n", namespace, "-o", "json"]).await;
    let encoded_url = secret["data"]["uri"]
        .as_str()
        .expect("HA test requires the referenced Secret to contain data.uri");
    let url = base64::engine::general_purpose::STANDARD
        .decode(encoded_url)
        .expect("HA test requires the referenced Secret data.uri to be valid base64");
    let url = std::str::from_utf8(&url)
        .expect("HA test requires the referenced Secret data.uri to be valid UTF-8");
    assert!(
        url.starts_with("postgres://") || url.starts_with("postgresql://"),
        "HA test requires the referenced Secret data.uri to contain a PostgreSQL URL"
    );
}

fn reserve_loopback_port() -> u16 {
    let listener = TcpListener::bind("127.0.0.1:0").expect("reserve a loopback port");
    listener.local_addr().expect("read reserved port").port()
}

async fn port_forward_gateway_pod(
    namespace: &str,
    pod: &str,
    requested_port: Option<u16>,
) -> PodPortForward {
    let mut last_error = None;
    for attempt in 1..=PORT_FORWARD_BIND_ATTEMPTS {
        // A new connection starts on a freshly reserved port. If another
        // process wins the narrow bind race before `oc`, retry on another one.
        // Reconnection deliberately retains its existing local port because
        // the already-running client must reconnect to that same address.
        let port = requested_port.unwrap_or_else(reserve_loopback_port);
        let target = format!("{port}:{GATEWAY_PORT}");
        let mut command = oc_command();
        command
            .args([
                "port-forward",
                "-n",
                namespace,
                &format!("pod/{pod}"),
                &target,
                "--address=127.0.0.1",
            ])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .kill_on_drop(true);
        let mut child = command.spawn().expect("start gateway pod port-forward");
        let ready_timeout = requested_port.map_or(SESSION_TIMEOUT, |_| PORT_FORWARD_REBIND_TIMEOUT);
        let result = match timeout(ready_timeout, async {
            loop {
                if tokio::net::TcpStream::connect(("127.0.0.1", port))
                    .await
                    .is_ok()
                {
                    return Ok(());
                }
                if let Some(status) = child
                    .try_wait()
                    .map_err(|error| format!("poll gateway pod port-forward: {error}"))?
                {
                    return Err(format!(
                        "gateway pod port-forward exited before becoming ready: {status}"
                    ));
                }
                sleep(POLL_INTERVAL).await;
            }
        })
        .await
        {
            Ok(result) => result,
            Err(_) => Err(format!(
                "gateway pod port-forward did not become reachable within {ready_timeout:?}"
            )),
        };
        match result {
            Ok(()) => {
                return PodPortForward {
                    // The port-forward is bound specifically to IPv4. Use the
                    // matching IPv4 address rather than `localhost`, which may
                    // resolve to ::1.
                    endpoint: format!("https://127.0.0.1:{port}"),
                    port,
                    child,
                };
            }
            Err(error) => {
                last_error = Some(error);
                let _ = child.kill().await;
                let _ = child.wait().await;
                if attempt < PORT_FORWARD_BIND_ATTEMPTS {
                    sleep(POLL_INTERVAL).await;
                }
            }
        }
    }
    panic!(
        "gateway pod port-forward to {pod} could not bind local port after {PORT_FORWARD_BIND_ATTEMPTS} attempt(s): {}",
        last_error.unwrap_or_else(|| "no startup result".to_string())
    );
} // bypasses the default load balancer and targets one gateway pod

async fn stop_port_forward(forward: &mut PodPortForward) {
    let _ = forward.child.kill().await;
    let _ = forward.child.wait().await;
}

async fn wait_for_created_sandbox(cli: &Cli, name: &str, endpoint: &str) -> Result<(), String> {
    timeout(CREATE_RECOVERY_TIMEOUT, async {
        loop {
            let output = direct_output(
                cli,
                endpoint,
                &["sandbox", "get", name, "--output", "json"],
                CLI_POLL_ATTEMPT_TIMEOUT,
            )
            .await?;
            if output.exit_code == 0 {
                let sandbox: Value = output.json().map_err(|error| error.to_string())?;
                match sandbox["phase"].as_str() {
                    Some("Ready") => return Ok(()),
                    Some("Error") => {
                        return Err(format!(
                            "sandbox {name} entered Error after the create connection dropped"
                        ));
                    }
                    _ => {}
                }
            }
            sleep(POLL_INTERVAL).await;
        }
    })
    .await
    .map_err(|_| {
        format!("sandbox {name} did not become Ready within {CREATE_RECOVERY_TIMEOUT:?}")
    })?
}

async fn create_on_initial_gateway(
    cli: &Cli,
    endpoint: &str,
    name: &str,
    script: &str,
) -> testkit::Result {
    let output = direct_output(
        cli,
        endpoint,
        &[
            "sandbox",
            "create",
            "--detach",
            "--name",
            name,
            "--from",
            WORKLOAD_IMAGE,
            "--",
            "sh",
            "-lc",
            script,
        ],
        CREATE_TIMEOUT,
    )
    .await
    .map_err(testkit::Error::msg)?;
    if output.exit_code != 0 && is_expected_transport_close_message(&output.stderr) {
        return wait_for_created_sandbox(cli, name, endpoint)
            .await
            .map_err(testkit::Error::msg);
    }
    output.success()?;
    Ok(())
}

async fn exec_on_gateway(
    cli: &Cli,
    endpoint: &str,
    sandbox_name: &str,
    argv: &[&str],
) -> Result<String, String> {
    let mut args = vec!["sandbox", "exec", "--name", sandbox_name, "--no-tty", "--"];
    args.extend_from_slice(argv);
    direct_output(cli, endpoint, &args, CLI_COMMAND_TIMEOUT)
        .await?
        .success()
        .map(|output| output.stdout)
        .map_err(|error| error.to_string())
}

fn session_marker(line: &str) -> Option<SessionMarker> {
    let (prefix_and_process_id, emitted_at) = line.rsplit_once(':')?;
    let process_id = prefix_and_process_id.strip_prefix(&format!("{OUTPUT_MARKER}:"))?;
    Some(SessionMarker {
        process_id: process_id.to_string(),
        emitted_at: emitted_at.parse().ok()?,
    })
}

async fn session_marker_after(
    session: &mut CliChild,
    strictly_after: Option<u64>,
) -> Result<SessionMarker, String> {
    timeout(SESSION_TIMEOUT, async {
        loop {
            let line = session
                .stdout_line(SESSION_TIMEOUT)
                .await
                .map_err(|error| error.to_string())?;
            if let Some(marker) = session_marker(&line)
                && strictly_after.is_none_or(|minimum| marker.emitted_at > minimum)
            {
                return Ok(marker);
            }
        }
    })
    .await
    .map_err(|_| format!("did not receive '{OUTPUT_MARKER}' within {SESSION_TIMEOUT:?}"))?
} // returns a heartbeat emitted after the requested time, excluding buffered output

async fn session_marker_after_elapsed(
    session: &mut CliChild,
    minimum_elapsed: Instant,
) -> Result<SessionMarker, String> {
    timeout(SESSION_TIMEOUT, async {
        loop {
            let line = session
                .stdout_line(SESSION_TIMEOUT)
                .await
                .map_err(|error| error.to_string())?;
            if let Some(marker) = session_marker(&line)
                && Instant::now() > minimum_elapsed
            {
                return Ok(marker);
            }
        }
    })
    .await
    .map_err(|_| format!("did not receive '{OUTPUT_MARKER}' within {SESSION_TIMEOUT:?}"))?
}

async fn start_initial_session(
    cli: &Cli,
    namespace: &str,
    initial_pod: &str,
    forward: &mut PodPortForward,
    sandbox_name: &str,
) -> (CliChild, SessionMarker) {
    let mut failures = Vec::new();
    for attempt in 1..=SESSION_START_ATTEMPTS {
        let mut session = direct_cli(
            cli,
            &forward.endpoint,
            &["sandbox", "connect", sandbox_name],
        )
        .expect("spawn sandbox connect");
        match session_marker_after(&mut session, None).await {
            Ok(_) => match session_marker_after_elapsed(
                &mut session,
                Instant::now() + SESSION_ESTABLISHED_DURATION,
            )
            .await
            {
                Ok(marker) => return (session, marker),
                Err(error) => {
                    failures.push(format!(
                        "attempt {attempt}: session did not remain attached for longer than {SESSION_ESTABLISHED_DURATION:?}: {error}"
                    ));
                    let _ = session.kill().await;
                    if attempt < SESSION_START_ATTEMPTS {
                        stop_port_forward(forward).await;
                        *forward =
                            port_forward_gateway_pod(namespace, initial_pod, Some(forward.port))
                                .await;
                    }
                }
            },
            Err(error) => {
                failures.push(format!("attempt {attempt}: {error}"));
                let _ = session.kill().await;
                if attempt < SESSION_START_ATTEMPTS {
                    // `oc port-forward` can accept TCP connections while its
                    // SSH stream is stalled. Recreate the tunnel before
                    // retrying so this remains a transport preflight, before
                    // the destructive failover action.
                    stop_port_forward(forward).await;
                    *forward =
                        port_forward_gateway_pod(namespace, initial_pod, Some(forward.port)).await;
                }
            }
        }
    }
    panic!(
        "initial session through pod port-forward could not produce a heartbeat after {SESSION_START_ATTEMPTS} attempts; failover was not exercised:\n{}",
        failures.join("\n")
    );
}

async fn assert_sandbox_workload_is_live(namespace: &str, sandbox_name: &str) -> String {
    let selector = sandbox_pod_selector(namespace, sandbox_name)
        .await
        .expect("sandbox CR should retain its workload selector after failover");
    let pods = oc_json(&[
        "get", "pods", "-n", namespace, "-l", &selector, "-o", "json",
    ])
    .await;
    let items = pods["items"]
        .as_array()
        .expect("sandbox pod list should contain items");
    assert!(
        !items.is_empty() && items.iter().all(pod_is_ready),
        "sandbox workload is orphaned or not ready after gateway failover: {:?}",
        items
            .iter()
            .map(|pod| (
                pod["metadata"]["name"].as_str().unwrap_or("<unnamed>"),
                pod_is_ready(pod),
            ))
            .collect::<Vec<_>>(),
    );
    selector
} // checks k8s to make sure the underlying container running the workload didn't crash or get orphaned during failover

async fn assert_sandbox_deleted(
    cli: &Cli,
    endpoint: &str,
    namespace: &str,
    name: &str,
    pod_selector: &str,
) {
    let cr_selector = format!("openshell.ai/sandbox-name={name}");
    let mut last_observation = None;
    let result = timeout(SANDBOX_DELETION_TIMEOUT, async {
        loop {
            let gateway_args = ["sandbox", "get", name, "--output", "json"];
            let gateway_query = direct_output(cli, endpoint, &gateway_args, CLI_POLL_ATTEMPT_TIMEOUT);
            let cr_args = [
                "get",
                "sandboxes.agents.x-k8s.io",
                "-n",
                namespace,
                "-l",
                &cr_selector,
                "-o",
                "json",
            ];
            let pod_args = [
                "get",
                "pods",
                "-n",
                namespace,
                "-l",
                pod_selector,
                "-o",
                "json",
            ];
            let cr_query = oc_get_json(&cr_args);
            let pod_query = oc_get_json(&pod_args);
            let (gateway_query, crs, pods) = tokio::join!(gateway_query, cr_query, pod_query);
            let output = match gateway_query {
                Ok(output) => output,
                Err(error) => {
                    last_observation = Some(error);
                    sleep(POLL_INTERVAL).await;
                    continue;
                }
            };
            let stderr = output.stderr;
            let still_registered = if output.exit_code == 0 {
                true
            } else if stderr.to_ascii_lowercase().contains("sandbox not found") {
                false
            } else {
                last_observation = Some(format!(
                    "sandbox get after cleanup failed ({}): {}",
                    output.exit_code,
                    stderr.trim()
                ));
                sleep(POLL_INTERVAL).await;
                continue;
            };
            let (crs, pods) = match (crs, pods) {
                (Ok(crs), Ok(pods)) => (crs, pods),
                (Err(cr_error), Err(pod_error)) => {
                    last_observation = Some(format!(
                        "Sandbox CR query failed: {cr_error}; workload Pod query failed: {pod_error}"
                    ));
                    sleep(POLL_INTERVAL).await;
                    continue;
                }
                (Err(error), _) => {
                    last_observation = Some(format!("Sandbox CR query failed: {error}"));
                    sleep(POLL_INTERVAL).await;
                    continue;
                }
                (_, Err(error)) => {
                    last_observation = Some(format!("workload Pod query failed: {error}"));
                    sleep(POLL_INTERVAL).await;
                    continue;
                }
            };
            let cr_count = crs["items"]
                .as_array()
                .expect("Sandbox CR list items")
                .len();
            let pod_count = pods["items"]
                .as_array()
                .expect("sandbox pod list items")
                .len();
            last_observation = Some(format!(
                "sandbox registered: {still_registered}, custom resources: {cr_count}, workload pods: {pod_count}"
            ));
            if !still_registered && cr_count == 0 && pod_count == 0 {
                return;
            }
            sleep(POLL_INTERVAL).await;
        }
    })
    .await;
    assert!(
        result.is_ok(),
        "could not verify deletion of sandbox {name}, its custom resource, and its pod within {SANDBOX_DELETION_TIMEOUT:?}; last observation: {}",
        last_observation.unwrap_or_else(|| "no deletion state observed".to_string())
    );
}

async fn wait_for_gateway_pod_deleted(namespace: &str, selector: &str, pod_name: &str) {
    let mut last_observation = "no pod query completed".to_string();
    let result = timeout(POD_READY_TIMEOUT, async {
        loop {
            match gateway_pods(namespace, selector).await {
                Ok(pods) if pods.iter().all(|pod| pod.name != pod_name) => return,
                Ok(pods) => {
                    last_observation = format!(
                        "gateway pod {pod_name} still exists; observed {} gateway pod(s)",
                        pods.len()
                    );
                }
                Err(error) => last_observation = error,
            }
            sleep(POLL_INTERVAL).await;
        }
    })
    .await;
    assert!(
        result.is_ok(),
        "gateway pod {pod_name} was not deleted within {POD_READY_TIMEOUT:?}; last observation: {last_observation}"
    );
}

async fn run_failover_scenario(
    cli: &Cli,
    gateway_namespace: &str,
    sandbox_namespace: &str,
    selector: &str,
    initial_pod: &str,
    surviving_pod: &str,
    initial_forward: &mut PodPortForward,
    sandbox_name: &str,
) -> String {
    let (mut initial_session, initial_marker) = start_initial_session(
        cli,
        gateway_namespace,
        initial_pod,
        initial_forward,
        sandbox_name,
    )
    .await;

    // Ensure the surviving replica and original tunnel are live before
    // submitting the pod deletion that must cause the transport loss.
    wait_for_gateway_pod_ready(gateway_namespace, selector, surviving_pod).await;
    assert!(
        initial_forward
            .child
            .try_wait()
            .expect("poll initial gateway pod port-forward before deletion")
            .is_none(),
        "initial gateway pod port-forward exited before pod deletion; failover was not exercised"
    );
    let deleted = oc_with_timeout(
        &[
            "delete",
            "pod",
            initial_pod,
            "-n",
            gateway_namespace,
            "--wait=false",
            "--timeout=150s",
        ],
        None,
        Duration::from_secs(180),
    )
    .await;
    assert!(
        deleted.success,
        "delete gateway pod {initial_pod} failed ({})",
        deleted.status_summary()
    );

    // Let pod termination close the original transport. Killing our own
    // forward here would allow a tunnel switch to masquerade as pod failover.
    // Bound the wait so a stalled forward fails rather than consuming the
    // client's entire reconnect window.
    timeout(PORT_FORWARD_EXIT_TIMEOUT, initial_forward.child.wait())
        .await
        .expect(
            "initial pod port-forward did not exit after pod deletion within the reconnect window",
        )
        .expect("wait for initial pod port-forward to exit after pod deletion");
    // Reuse the same endpoint only after the old forward exits naturally.
    let mut reconnect_forward =
        port_forward_gateway_pod(gateway_namespace, surviving_pod, Some(initial_forward.port))
            .await;
    // Read the baseline from the sandbox clock. Heartbeat timestamps use the
    // same clock, so buffered pre-failover lines cannot satisfy the filter.
    let reconnect_started_at: u64 = exec_on_gateway(
        cli,
        &reconnect_forward.endpoint,
        sandbox_name,
        &["date", "+%s"],
    )
    .await
    .expect("read sandbox clock after failover")
    .trim()
    .parse()
    .expect("sandbox date +%s should be an integer");
    let reconnected_marker = session_marker_after(&mut initial_session, Some(reconnect_started_at))
        .await
        .unwrap_or_else(|error| {
            panic!("session did not reconnect through the surviving gateway pod: {error}")
        });
    wait_for_gateway_pod_deleted(gateway_namespace, selector, initial_pod).await;
    assert!(
        reconnected_marker.process_id == initial_marker.process_id,
        "sandbox workload process changed while the original client reconnected after gateway failover"
    );
    let _ = initial_session.kill().await;

    let sentinel = exec_on_gateway(
        cli,
        &reconnect_forward.endpoint,
        sandbox_name,
        &["cat", "/sandbox/.odh-ha-sentinel"],
    )
    .await
    .expect("sandbox should remain executable after gateway failover");
    assert!(
        sentinel.contains(SENTINEL),
        "workspace sentinel was lost after gateway failover: {sentinel}"
    );
    stop_port_forward(&mut reconnect_forward).await;
    // This uses the registered gateway without a direct endpoint override, so
    // it verifies authenticated CLI traffic through the configured Route after
    // the failed replica has been replaced.
    assert_route_client_connected("after").await;
    assert_sandbox_workload_is_live(sandbox_namespace, sandbox_name).await
}

/// A gateway replica loss preserves the live CLI session and sandbox workspace.
#[testkit::test]
#[ignore = "destructive HA failover; run in the dedicated HA phase"]
async fn gateway_pod_failover_preserves_sandbox_session_and_workspace(
    cx: &mut Context,
) -> testkit::Result {
    // preflight checks
    if !is_openshift().await.unwrap_or_else(|error| {
        panic!("cannot determine whether the active cluster is OpenShift: {error}")
    }) {
        eprintln!("skipping HA failover test; the active cluster is not OpenShift");
        return Ok(());
    }

    let cli = cx.cli_handle();
    // replica discovery
    let gateway_namespace = std::env::var("NAMESPACE")
        .or_else(|_| std::env::var("OPENSHELL_E2E_KUBE_NAMESPACE"))
        .unwrap_or_else(|_| "openshell".into());
    let sandbox_namespace = std::env::var("SANDBOX_NAMESPACE")
        .or_else(|_| std::env::var("OPENSHELL_E2E_SANDBOX_NAMESPACE"))
        .unwrap_or_else(|_| gateway_namespace.clone());
    let release = std::env::var("RELEASE")
        .or_else(|_| std::env::var("OPENSHELL_E2E_KUBE_RELEASE"))
        .unwrap_or_else(|_| "openshell".into());
    let selector = gateway_selector(&release);
    assert_ha_deployment(&gateway_namespace, &selector).await;
    let pods = gateway_pods(&gateway_namespace, &selector)
        .await
        .unwrap_or_else(|error| panic!("list gateway pods before failover: {error}"));
    assert!(
        pods.len() >= 2 && pods.iter().filter(|pod| pod.ready).count() >= 2,
        "HA test requires two ready gateway pods selected by '{selector}', found: {:?}",
        pods.iter()
            .map(|pod| (&pod.name, pod.ready))
            .collect::<Vec<_>>(),
    ); // asserts at least 2 ready replicas exist
    // This is intentionally separate from the port-forward path below: it
    // checks the registered, authenticated CLI route before failover.
    assert_route_client_connected("before").await;
    let initial_pod = pods
        .iter()
        .find(|pod| pod.ready)
        .expect("one ready gateway pod")
        .name
        .clone(); // pick an initial_pod
    let surviving_pod = pods
        .iter()
        .find(|pod| pod.ready && pod.name != initial_pod)
        .expect("a second pre-existing ready gateway pod")
        .name
        .clone();
    let mut initial_forward =
        port_forward_gateway_pod(&gateway_namespace, &initial_pod, None).await;
    // Retain an independent connection to the replica that will survive the
    // failure. It is deliberately separate from the stable client endpoint so
    // cleanup and its verification never fall back to a Service or Route.
    let mut surviving_forward =
        port_forward_gateway_pod(&gateway_namespace, &surviving_pod, None).await;

    let script = format!(
        "printf '%s\\n' '{SENTINEL}' > /sandbox/.odh-ha-sentinel; session_id=$(cat /proc/sys/kernel/random/uuid); while :; do printf '%s:%s:%s\\n' '{OUTPUT_MARKER}' \"$session_id\" \"$(date +%s)\"; sleep 1; done"
    ); // persist a workspace sentinel and stream a process-specific heartbeat
    let name = cx.name("ha");
    cx.track(&name);
    create_on_initial_gateway(&cli, &initial_forward.endpoint, &name, &script).await?;

    // Attempt direct cleanup even when a failover assertion panics; testkit
    // also tracks the sandbox for cleanup through the configured gateway.
    let scenario = AssertUnwindSafe(run_failover_scenario(
        &cli,
        &gateway_namespace,
        &sandbox_namespace,
        &selector,
        &initial_pod,
        &surviving_pod,
        &mut initial_forward,
        &name,
    ))
    .catch_unwind()
    .await;

    // Do not reuse the tunnel that sat idle during failover: `oc port-forward`
    // can exit or stall without affecting the session path. Keep it alive
    // while creating a fresh tunnel on a separate local port, so it remains a
    // best-effort cleanup path if the replacement cannot be established.
    let refreshed = AssertUnwindSafe(port_forward_gateway_pod(
        &gateway_namespace,
        &surviving_pod,
        None,
    ))
    .catch_unwind()
    .await;
    let cleanup = match refreshed {
        Ok(forward) => {
            stop_port_forward(&mut surviving_forward).await;
            surviving_forward = forward;
            delete_sandbox(&cli, &surviving_forward.endpoint, &name).await
        }
        Err(_) => {
            eprintln!(
                "could not establish a fresh port-forward to {surviving_pod} for cleanup; \
                 attempting cleanup through the original tunnel"
            );
            match delete_sandbox(&cli, &surviving_forward.endpoint, &name).await {
                Ok(()) => {
                    eprintln!(
                        "could not establish a fresh port-forward to {surviving_pod} for cleanup; \
                         sandbox was deleted through the original tunnel"
                    );
                    Ok(())
                }
                Err(error) => Err(format!(
                    "could not establish a fresh port-forward to {surviving_pod} for cleanup; \
                     cleanup through the original tunnel also failed: {error}"
                )),
            }
        }
    };
    match scenario {
        Ok(pod_selector) => {
            cleanup.expect("delete sandbox through the surviving gateway pod");
            assert_sandbox_deleted(
                &cli,
                &surviving_forward.endpoint,
                &sandbox_namespace,
                &name,
                &pod_selector,
            )
            .await;
        }
        Err(failure) => {
            if let Err(cleanup_error) = cleanup {
                eprintln!("{cleanup_error}");
            }
            std::panic::resume_unwind(failure);
        }
    }
    stop_port_forward(&mut surviving_forward).await;
    Ok(())
}
