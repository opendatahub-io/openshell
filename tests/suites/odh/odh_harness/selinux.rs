// SPDX-License-Identifier: Apache-2.0

use std::process::Output;

use super::oc::{OC_COMMAND_TIMEOUT, is_openshift, oc_command, oc_debug_node};

const OPEN_SHELL_EXECUTABLES: &[&str] = &[
    "/opt/openshell/bin/openshell-sandbox",
    "/openshell-sandbox",
    "/openshell-supervisor",
    "/usr/local/bin/openshell-gateway",
];

struct NodeAudit {
    name: String,
    start_date: String,
    start_time: String,
}

#[derive(Clone, Copy)]
enum EnforcementPolicy {
    Required,
    Optional,
}

/// Collects node-local `SELinux` AVCs for one ODH test scenario.
pub struct SelinuxAudit {
    nodes: Vec<NodeAudit>,
}

impl SelinuxAudit {
    /// Verifies the OpenShift worker-node SELinux prerequisite without starting
    /// an audited scenario.
    pub async fn verify_enforcing() -> Result<Option<()>, String> {
        if !is_openshift().await? {
            return Ok(None);
        }
        let nodes = ready_worker_nodes().await?;
        verify_worker_enforcing(&nodes, EnforcementPolicy::Required).await?;
        Ok(Some(()))
    }

    /// Returns `None` outside `OpenShift`, so ordinary tier runs remain usable.
    /// An `OpenShift` cluster that cannot be audited fails the test because that
    /// indicates a missing qualification prerequisite rather than a skip case.
    pub async fn begin() -> Result<Option<Self>, String> {
        Self::begin_with_policy(EnforcementPolicy::Required).await
    }

    /// Skip outside `OpenShift` or when a worker reports Permissive/Disabled.
    /// Discovery, host-access, and unexpected-mode errors still fail.
    pub async fn begin_if_enforcing() -> Result<Option<Self>, String> {
        Self::begin_with_policy(EnforcementPolicy::Optional).await
    }

    async fn begin_with_policy(policy: EnforcementPolicy) -> Result<Option<Self>, String> {
        if !is_openshift().await? {
            return Ok(None);
        }

        let node_names = ready_worker_nodes().await?;
        if !verify_worker_enforcing(&node_names, policy).await? {
            return Ok(None);
        }

        let mut audits = Vec::with_capacity(node_names.len());
        for node in node_names {
            let cutoff = oc_debug_node(&node, &["env", "LC_ALL=C", "date", "+%x %X"]).await?;
            let (start_date, start_time) = parse_audit_cutoff(&cutoff)
                .ok_or_else(|| format!("invalid audit cutoff from node/{node}: {cutoff:?}"))?;
            audits.push(NodeAudit {
                name: node,
                start_date: start_date.to_string(),
                start_time: start_time.to_string(),
            });
        }
        Ok(Some(Self { nodes: audits }))
    }

    /// Register before scenario resources so their teardown runs first.
    pub fn audit_after_teardown(self, cx: &testkit::Context, scenario: &str) {
        for node in self.nodes.into_iter().rev() {
            cx.on_cleanup(
                format!("{scenario}: audit node/{}", node.name),
                || async move { node.finish().await.map_err(testkit::Error::msg) },
            );
        }
    }

    /// Finish the scenario and fail if any `OpenShell` executable emitted an AVC.
    pub async fn finish(self, scenario: &str) -> Result<(), String> {
        let mut failures = Vec::new();
        for node in self.nodes {
            if let Err(error) = node.finish().await {
                failures.push(error);
            }
        }
        if failures.is_empty() {
            Ok(())
        } else {
            Err(format!(
                "{scenario}: OpenShell SELinux audit failed:\n{}",
                failures.join("\n")
            ))
        }
    }
}

impl NodeAudit {
    async fn finish(self) -> Result<(), String> {
        let mut args = vec![
            "sh",
            "-c",
            "start_date=\"$1\"; start_time=\"$2\"; shift 2; for executable in \"$@\"; do output=\"$(LC_ALL=C ausearch -m AVC -ts \"$start_date\" \"$start_time\" -x \"$executable\" -i 2>&1)\"; status=$?; if [ \"$status\" -eq 1 ] && [ \"$output\" = \"<no matches>\" ]; then continue; fi; if [ \"$status\" -ne 0 ]; then echo \"QUERY ERROR for $executable: $output\"; exit \"$status\"; fi; [ -z \"$output\" ] || printf \"AVCs for %s:\\n%s\\n\" \"$executable\" \"$output\"; done",
            "sh",
            &self.start_date,
            &self.start_time,
        ];
        args.extend_from_slice(OPEN_SHELL_EXECUTABLES);
        let output = oc_debug_node(&self.name, &args).await;
        match output {
            Ok(output) if audit_output_is_clean(&output) => Ok(()),
            Ok(output) => Err(format!("node/{}: {output}", self.name)),
            Err(error) => Err(format!("node/{}: {error}", self.name)),
        }
    }
}

async fn ready_worker_nodes() -> Result<Vec<String>, String> {
    let mut command = oc_command();
    command.args([
        "get",
        "nodes",
        "-l",
        "node-role.kubernetes.io/worker",
        "--no-headers",
        "-o",
        "custom-columns=NAME:.metadata.name,READY:.status.conditions[?(@.type==\"Ready\")].status",
    ]);
    let nodes = tokio::time::timeout(OC_COMMAND_TIMEOUT, command.output())
        .await
        .map_err(|_| {
            format!(
                "oc get worker nodes timed out after {} seconds",
                OC_COMMAND_TIMEOUT.as_secs()
            )
        })?
        .map_err(|error| format!("failed to discover worker nodes: {error}"))?;
    if !nodes.status.success() {
        return Err(format!("oc get worker nodes failed: {}", stderr(&nodes)));
    }
    let node_names = parse_ready_nodes(&String::from_utf8_lossy(&nodes.stdout))
        .into_iter()
        .map(str::to_string)
        .collect::<Vec<_>>();
    if node_names.is_empty() {
        return Err("no Ready worker nodes were returned".to_string());
    }
    Ok(node_names)
}

async fn verify_worker_enforcing(
    nodes: &[String],
    policy: EnforcementPolicy,
) -> Result<bool, String> {
    let mut enforcing = true;
    for node in nodes {
        let mode = oc_debug_node(node, &["getenforce"]).await?;
        // Check every worker even after a permissive result: later discovery
        // or access failures must not be hidden behind an environment skip.
        enforcing &=
            parse_selinux_mode(&mode, policy).map_err(|error| format!("node/{node} {error}"))?;
    }
    Ok(enforcing)
}

fn stderr(output: &Output) -> String {
    String::from_utf8_lossy(&output.stderr).trim().to_string()
}

fn parse_ready_nodes(output: &str) -> Vec<&str> {
    output
        .lines()
        .filter_map(|line| {
            let mut fields = line.split_whitespace();
            match (fields.next(), fields.next()) {
                (Some(name), Some("True")) => Some(name),
                _ => None,
            }
        })
        .collect()
}

fn parse_selinux_mode(output: &str, policy: EnforcementPolicy) -> Result<bool, String> {
    match output.trim() {
        "Enforcing" => Ok(true),
        "Permissive" | "Disabled" if matches!(policy, EnforcementPolicy::Optional) => Ok(false),
        _ => Err(format!(
            "SELinux mode was not exactly Enforcing: {output:?}"
        )),
    }
}

fn parse_audit_cutoff(output: &str) -> Option<(&str, &str)> {
    let (date, time) = output.trim().split_once(' ')?;
    (date.len() == 8 && time.len() == 8).then_some((date, time))
}

fn audit_output_is_clean(output: &str) -> bool {
    output.trim().is_empty()
}

#[cfg(test)]
mod tests {
    use super::{
        EnforcementPolicy, Output, audit_output_is_clean, parse_audit_cutoff, parse_ready_nodes,
        parse_selinux_mode,
    };
    use crate::odh_harness::oc::command_output;
    use std::process::ExitStatus;

    #[test]
    fn parses_ready_nodes_from_oc_custom_columns() {
        assert_eq!(
            parse_ready_nodes("worker-a True\nworker-b False\nworker-c True\n"),
            vec!["worker-a", "worker-c"]
        );
    }

    #[test]
    fn accepts_only_an_enforcing_selinux_mode() {
        assert!(parse_selinux_mode("Enforcing\n", EnforcementPolicy::Required).unwrap());
        for mode in ["Permissive\n", "Disabled\n", "Enforcing\nextra\n", ""] {
            assert!(parse_selinux_mode(mode, EnforcementPolicy::Required).is_err());
        }
    }

    #[test]
    fn optional_enforcement_skips_only_known_non_enforcing_modes() {
        assert!(parse_selinux_mode("Enforcing\n", EnforcementPolicy::Optional).unwrap());
        for mode in ["Permissive\n", "Disabled\n"] {
            assert!(!parse_selinux_mode(mode, EnforcementPolicy::Optional).unwrap());
        }
        for mode in ["Enforcing\nextra\n", "permission denied", ""] {
            assert!(parse_selinux_mode(mode, EnforcementPolicy::Optional).is_err());
        }
    }

    #[test]
    fn parses_locale_independent_audit_cutoff() {
        assert_eq!(
            parse_audit_cutoff("09/16/26 18:03:04\n"),
            Some(("09/16/26", "18:03:04"))
        );
        assert_eq!(parse_audit_cutoff("09/16/2026 18:03:04"), None);
        assert_eq!(parse_audit_cutoff("09/16/26"), None);
    }

    #[test]
    fn treats_empty_ausearch_output_as_clean_but_reports_avcs() {
        assert!(audit_output_is_clean("\n"));
        assert!(!audit_output_is_clean(
            "type=AVC msg=audit(...): avc: denied"
        ));
    }

    #[test]
    fn preserves_both_streams_for_debug_failures() {
        let output = Output {
            status: ExitStatus::default(),
            stdout: b"QUERY ERROR for /openshell-sandbox: ausearch failed".to_vec(),
            stderr: b"error: non-zero exit code from debug container".to_vec(),
        };
        assert_eq!(
            command_output(&output),
            "stdout: QUERY ERROR for /openshell-sandbox: ausearch failed; stderr: error: non-zero exit code from debug container"
        );
    }
}
