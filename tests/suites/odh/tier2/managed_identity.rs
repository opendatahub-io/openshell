// SPDX-License-Identifier: Apache-2.0

//! Qualification of allocator-assigned identities across managed workspaces.

use std::time::Duration;

use serde_json::Value;
use testkit::{Cli, CliOutput, Context, Error};

use crate::odh_harness::WORKLOAD_IMAGE;
use crate::odh_harness::oc::{
    is_openshift, oc_get_json, oc_with_timeout, paired_supervisor_pod, supervisor_selinux_label,
};
use crate::odh_harness::sandbox::SandboxSlot;
use crate::odh_harness::scc::{Allocation, annotation, categories, check_pod_identity};
use crate::odh_harness::selinux::SelinuxAudit;

const UID_RANGE: &str = "openshift.io/sa.scc.uid-range";
const GROUP_RANGE: &str = "openshift.io/sa.scc.supplemental-groups";
const MCS: &str = "openshift.io/sa.scc.mcs";

fn cli_stdout(output: CliOutput) -> Result<String, String> {
    if output.exit_code == 0 {
        Ok(output.stdout)
    } else {
        Err(format!(
            "{} failed (exit {}): {}",
            output.command, output.exit_code, output.stderr
        ))
    }
}

struct WorkspaceSandbox {
    workspace: String,
    sandbox: String,
    cli: Cli,
}

impl WorkspaceSandbox {
    async fn create(cx: &Context, slot: SandboxSlot) -> testkit::Result<Self> {
        let suffix = slot.suffix();
        let name = cx.name(suffix);
        // Hooks run in reverse registration order. Check namespace removal
        // after testkit has deleted the sandbox and logical workspace.
        let selector =
            format!("openshell.ai/managed-by=openshell,openshell.ai/sandbox-workspace={name}");
        cx.on_cleanup(format!("wait for managed namespace {name}"), move || {
            wait_for_namespace_removal(selector)
        });

        let workspace = cx.workspace(suffix).await?;
        workspace.track_sandbox(&name);
        let cli = cx.cli_handle().in_workspace(workspace.name());
        cli.run([
            "sandbox",
            "create",
            "--name",
            &name,
            "--from",
            WORKLOAD_IMAGE,
            "--detach",
        ])
        .await?
        .success()?;
        let created = Self {
            workspace: name.clone(),
            sandbox: name,
            cli,
        };
        created.exec("true").await.map_err(Error::msg)?;
        Ok(created)
    }

    async fn namespace_and_pod(&self) -> Result<(Value, Value), String> {
        // Names are unique across test processes. Follow the actual Sandbox
        // resource and controller selector instead of guessing namespace/pod names.
        let selector = format!("openshell.ai/sandbox-name={}", self.sandbox);
        let resources = oc_get_json(&[
            "get",
            "sandboxes.agents.x-k8s.io",
            "-A",
            "-l",
            &selector,
            "-o",
            "json",
        ])
        .await?;
        let sandbox = exactly_one(&resources)?;
        let ns = sandbox["metadata"]["namespace"]
            .as_str()
            .ok_or("Sandbox has no namespace")?;
        let pod_selector = sandbox["status"]["selector"]
            .as_str()
            .filter(|s| !s.is_empty())
            .ok_or("Sandbox has no pod selector")?;
        let namespace = oc_get_json(&["get", "namespace", ns, "-o", "json"]).await?;
        if namespace["metadata"]["labels"]["openshell.ai/sandbox-workspace"].as_str()
            != Some(&self.workspace)
            || namespace["metadata"]["labels"]["openshell.ai/managed-by"] != "openshell"
        {
            return Err(format!("{ns}: not this test's managed workspace namespace"));
        }
        let pods =
            oc_get_json(&["get", "pods", "-n", ns, "-l", pod_selector, "-o", "json"]).await?;
        Ok((namespace, exactly_one(&pods)?.clone()))
    }

    async fn exec(&self, script: &str) -> Result<String, String> {
        let output = self
            .cli
            .run([
                "sandbox",
                "exec",
                &self.sandbox,
                "--no-tty",
                "--",
                "sh",
                "-ec",
                script,
            ])
            .await
            .map_err(|error| error.to_string())?;
        cli_stdout(output)
    }
}

async fn wait_for_namespace_removal(selector: String) -> testkit::Result {
    let result = testkit::with_deadline(
        &format!("wait for managed namespace matching {selector} to disappear"),
        Duration::from_secs(100),
        async {
            loop {
                let namespaces = oc_get_json(&[
                    "get",
                    "namespaces",
                    "-l",
                    &selector,
                    "-o",
                    "json",
                    "--request-timeout=10s",
                ])
                .await
                .map_err(Error::msg)?;
                let items = namespaces["items"]
                    .as_array()
                    .ok_or_else(|| Error::msg("namespace query returned no items array"))?;
                if items.is_empty() {
                    return Ok(());
                }
                tokio::time::sleep(Duration::from_secs(1)).await;
            }
        },
    )
    .await;
    if result.is_err() {
        let output = oc_with_timeout(
            &[
                "delete",
                "namespace",
                "-l",
                &selector,
                "--ignore-not-found",
                "--wait=false",
            ],
            None,
            Duration::from_secs(10),
        )
        .await;
        if !output.success {
            eprintln!(
                "fallback cleanup for {selector} failed ({})",
                output.status_summary()
            );
        }
    }
    result
}

fn exactly_one(list: &Value) -> Result<&Value, String> {
    match list["items"].as_array() {
        Some(items) if items.len() == 1 => Ok(&items[0]),
        Some(items) => {
            let names: Vec<_> = items
                .iter()
                .filter_map(|item| item["metadata"]["name"].as_str())
                .collect();
            Err(format!(
                "expected exactly one matching resource; found {}: {names:?}",
                items.len()
            ))
        }
        None => Err("resource query returned no items array".to_string()),
    }
}

fn managed_phase() -> bool {
    if std::env::var("OPENSHELL_E2E_GATEWAY_MODE").as_deref() != Ok("managed") {
        eprintln!("skipping managed SCC qualification outside a managed phase");
        return false;
    }
    true
}

async fn eligible() -> Result<bool, String> {
    if !managed_phase() {
        return Ok(false);
    }
    if !is_openshift().await? {
        eprintln!("skipping managed SCC qualification outside OpenShift");
        return Ok(false);
    }
    Ok(true)
}

async fn run_scenario(cx: &Context, mcs: bool) -> testkit::Result {
    let a = WorkspaceSandbox::create(cx, SandboxSlot::First).await?;
    let b = WorkspaceSandbox::create(cx, SandboxSlot::Second).await?;
    if mcs {
        mcs_scenario(&a, &b).await
    } else {
        uid_gid_scenario(&a, &b).await
    }
    .map_err(Error::msg)
}

async fn uid_gid_scenario(a: &WorkspaceSandbox, b: &WorkspaceSandbox) -> Result<(), String> {
    let mut allocations = Vec::new();
    for sandbox in [a, b] {
        let (namespace, pod) = sandbox.namespace_and_pod().await?;
        let uid = Allocation::parse(annotation(&namespace, UID_RANGE)?)?;
        let gid = Allocation::parse(annotation(&namespace, GROUP_RANGE)?)?;
        eprintln!(
            "workspace {}: namespace={}, UID={uid:?}, GID={gid:?}",
            sandbox.workspace, namespace["metadata"]["name"]
        );
        check_pod_identity(&pod, &uid, &gid)?;
        // Read the workload identity through the public execution path, not
        // merely the desired Kubernetes security context.
        let output = sandbox
            .exec("printf 'SCC_UID='; id -u; printf 'SCC_GID='; id -g; printf 'SCC_GROUPS='; id -G")
            .await?;
        eprintln!("workspace {} runtime identity: {output}", sandbox.workspace);
        for (key, allocation) in [
            ("SCC_UID=", &uid),
            ("SCC_GID=", &gid),
            ("SCC_GROUPS=", &gid),
        ] {
            let values = output
                .lines()
                .find_map(|line| line.strip_prefix(key))
                .filter(|v| !v.trim().is_empty())
                .ok_or_else(|| format!("missing {key} in {output:?}"))?;
            for value in values.split_whitespace() {
                allocation.require(
                    value.parse().map_err(|_| format!("invalid {key}{value}"))?,
                    &sandbox.workspace,
                )?;
            }
        }
        allocations.push((uid, gid));
    }
    allocations[0].0.require_disjoint(&allocations[1].0)?;
    allocations[0].1.require_disjoint(&allocations[1].1)?;
    Ok(())
}

/// Each managed workspace receives disjoint UID and GID allocations.
#[testkit::test]
async fn managed_workspaces_use_distinct_uid_gid_allocations(cx: &mut Context) -> testkit::Result {
    if !eligible().await.map_err(Error::msg)? {
        return Ok(());
    }
    run_scenario(cx, false).await
}

async fn mcs_scenario(a: &WorkspaceSandbox, b: &WorkspaceSandbox) -> Result<(), String> {
    let mut levels = Vec::new();
    for sandbox in [a, b] {
        let (namespace, _) = sandbox.namespace_and_pod().await?;
        let expected = categories(annotation(&namespace, MCS)?)?;
        let output = sandbox
            .exec("printf 'SCC_LABEL='; tr -d '\\000' < /proc/self/attr/current; printf '\\n'")
            .await?;
        let label = output
            .lines()
            .find_map(|line| line.strip_prefix("SCC_LABEL="))
            .ok_or_else(|| format!("missing workload label in {output:?}"))?;
        if categories(label)? != expected {
            return Err(format!(
                "{}: workload label {label:?} differs from namespace MCS {expected:?}",
                sandbox.workspace
            ));
        }
        let ns = namespace["metadata"]["name"]
            .as_str()
            .ok_or("namespace has no name")?;
        let supervisor = paired_supervisor_pod(ns, &sandbox.sandbox).await?;
        let labels = supervisor_selinux_label(ns, &supervisor).await?;
        let label = labels
            .strip_prefix("/openshell-supervisor ")
            .ok_or_else(|| format!("invalid supervisor label {labels:?}"))?;
        eprintln!(
            "workspace {}: namespace={}, MCS={expected:?}, supervisor label={label:?}",
            sandbox.workspace, namespace["metadata"]["name"]
        );
        if categories(label)? != expected {
            return Err(format!(
                "{ns}/{supervisor}: process label {label:?} differs from namespace MCS {expected:?}"
            ));
        }
        levels.push(expected);
    }
    if levels[0] == levels[1] {
        return Err(format!(
            "managed workspaces share MCS categories {:?}",
            levels[0]
        ));
    }
    Ok(())
}

/// Managed workspaces receive distinct process MCS categories with no SELinux AVCs.
#[testkit::test]
async fn managed_workspaces_use_distinct_process_mcs_categories(
    cx: &mut Context,
) -> testkit::Result {
    if !managed_phase() {
        return Ok(());
    }
    let Some(audit) = SelinuxAudit::begin_if_enforcing()
        .await
        .map_err(Error::msg)?
    else {
        eprintln!("skipping MCS qualification outside enforcing OpenShift");
        return Ok(());
    };
    audit.audit_after_teardown(cx, "managed workspace MCS isolation");
    run_scenario(cx, true).await
}

#[cfg(test)]
mod tests {
    use super::{CliOutput, cli_stdout, exactly_one};
    use serde_json::json;

    #[test]
    fn successful_cli_output_keeps_warnings_out_of_the_label() {
        let text = cli_stdout(CliOutput {
            command: "sandbox exec".into(),
            exit_code: 0,
            stdout: "SCC_LABEL=system_u:system_r:container_t:s0:c12,c5\0".into(),
            stderr: "warning".into(),
        })
        .unwrap();
        let label = text.strip_prefix("SCC_LABEL=").unwrap();
        assert_eq!(
            crate::odh_harness::scc::categories(label).unwrap(),
            vec![(5, 5), (12, 12)]
        );
        assert!(!text.contains("warning"));
    }

    #[test]
    fn failed_cli_output_reports_stderr_without_dumping_stdout() {
        let error = cli_stdout(CliOutput {
            command: "workspace delete".into(),
            exit_code: 1,
            stdout: "private response".into(),
            stderr: "request failed".into(),
        })
        .unwrap_err();
        assert!(error.contains("request failed"));
        assert!(!error.contains("private response"));
    }

    #[test]
    fn resource_count_errors_only_report_names() {
        let resource = json!({
            "metadata": {"name": "one", "annotations": {"credential": "private value"}},
            "spec": {"environment": "private value"}
        });
        assert_eq!(
            exactly_one(&json!({"items": [resource.clone()]})).unwrap(),
            &resource
        );
        let error = exactly_one(&json!({
            "items": [resource, {"metadata": {"name": "two"}}]
        }))
        .unwrap_err();
        assert!(error.contains("found 2"));
        assert!(error.contains("one") && error.contains("two"));
        assert!(!error.contains("private value"));
        assert!(exactly_one(&json!({"items": []})).is_err());
        assert!(exactly_one(&json!({"unexpected": "private value"})).is_err());
    }
}
