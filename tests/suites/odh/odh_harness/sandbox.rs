// SPDX-License-Identifier: Apache-2.0

//! Helpers for resolving `OpenShell` sandbox resources on an ODH cluster.

use std::process::Stdio;
use std::time::Duration;

use serde_json::Value;
use testkit::{Context, ResultExt, Sandbox, YamlFile};

use super::WORKLOAD_IMAGE;
use super::oc::oc_json;

pub const CLI_CREATE_TIMEOUT: Duration = Duration::from_mins(10);

/// Distinguish sandboxes within one test run. Testkit supplies the unique run
/// ID, leaving these one-character suffixes four characters below the limit.
#[derive(Clone, Copy)]
pub enum SandboxSlot {
    First,
    Second,
}

impl SandboxSlot {
    pub const fn suffix(self) -> &'static str {
        match self {
            Self::First => "a",
            Self::Second => "b",
        }
    }
}

/// Create a ready ODH sandbox through the CLI with the legacy provisioning budget.
pub async fn create_cli_sandbox(
    cx: &Context,
    slot: SandboxSlot,
    policy_yaml: Option<&str>,
) -> testkit::Result<Sandbox> {
    let name = cx.name(slot.suffix());
    cx.track(&name);
    let policy_file = policy_yaml.map(YamlFile::new).transpose()?;
    let mut args = vec![
        "sandbox",
        "create",
        "--name",
        &name,
        "--no-tty",
        "--from",
        WORKLOAD_IMAGE,
        "--detach",
    ];
    if let Some(file) = &policy_file {
        args.extend(["--policy", file.path()?]);
    }
    cx.cli_spawn_with_stdin(args, Stdio::null())?
        .output(CLI_CREATE_TIMEOUT)
        .await?
        .success()
        .context(format!("create sandbox {name}"))?;
    let sandbox = cx.adopt(&name).await?;
    sandbox.wait_ready().await?;
    Ok(sandbox)
}

/// Returns the pod selector reported by the Sandbox custom resource.
///
/// The sandbox-agent controller owns pod creation and does not propagate the
/// `OpenShell` sandbox-name label to its pod. The custom resource's status is
/// therefore the stable way for downstream tests to discover that pod.
pub async fn sandbox_pod_selector(namespace: &str, sandbox_name: &str) -> Option<String> {
    let selector = format!("openshell.ai/sandbox-name={sandbox_name}");
    let sandboxes: Value = oc_json(&[
        "get",
        "sandboxes.agents.x-k8s.io",
        "-n",
        namespace,
        "-l",
        &selector,
        "-o",
        "json",
    ])
    .await;
    sandboxes
        .get("items")
        .and_then(Value::as_array)
        .and_then(|items| items.first())
        .and_then(|sandbox| sandbox["status"]["selector"].as_str())
        .map(str::to_string)
}
