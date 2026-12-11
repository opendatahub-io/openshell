// SPDX-License-Identifier: Apache-2.0

//! `SELinux` process-label coverage for downstream `OpenShift` runs.

use std::future::Future;

use serial_test::serial;
use testkit::{Context, Error};

use crate::odh_harness::WORKLOAD_IMAGE;

use crate::odh_harness::oc::{paired_supervisor_pod, supervisor_selinux_label};
use crate::odh_harness::selinux::SelinuxAudit;

/// OCP's container `SELinux` type. The complete label includes per-pod MLS/MCS
/// categories, which vary and must not be hard-coded.
const CONTAINER_TYPE: &str = ":container_t:";

async fn run_audited<F, Fut>(scenario: &str, test: F) -> Result<(), String>
where
    F: FnOnce() -> Fut,
    Fut: Future<Output = testkit::Result>,
{
    let Some(audit) = SelinuxAudit::begin().await? else {
        eprintln!("skipping SELinux-only test outside OpenShift");
        return Ok(());
    };

    let scenario_result = test().await.map_err(|error| error.to_string());
    let audit_result = audit.finish(scenario).await;
    combine_results(scenario_result, audit_result)
}

fn combine_results(
    scenario_result: Result<(), String>,
    audit_result: Result<(), String>,
) -> Result<(), String> {
    match (scenario_result, audit_result) {
        (Ok(()), Ok(())) => Ok(()),
        (Err(scenario), Ok(())) | (Ok(()), Err(scenario)) => Err(scenario),
        (Err(scenario), Err(audit)) => Err(format!("{scenario}; {audit}")),
    }
}

#[tokio::test]
async fn selinux_is_enforcing_on_all_worker_nodes() {
    let Some(()) = SelinuxAudit::verify_enforcing()
        .await
        .expect("verify SELinux enforcement on worker nodes")
    else {
        eprintln!("skipping SELinux-only test outside OpenShift");
        return;
    };
}

/// The sandbox's supervisor runs in the OpenShift container SELinux domain.
#[testkit::test]
#[serial(selinux)]
async fn supervisor_runs_in_container_selinux_domain(cx: &mut Context) -> testkit::Result {
    run_audited("supervisor label", || async {
        let sandbox = cx
            .sandbox("label")
            .image(WORKLOAD_IMAGE)
            .create_ready()
            .await?;
        let namespace = std::env::var("NAMESPACE").unwrap_or_else(|_| "openshell".to_string());
        let supervisor_pod = paired_supervisor_pod(&namespace, sandbox.name())
            .await
            .map_err(Error::msg)?;
        let label = supervisor_selinux_label(&namespace, &supervisor_pod).await;
        sandbox.delete().await?;
        for line in label.map_err(Error::msg)?.lines() {
            testkit::ensure!(
                line.contains(CONTAINER_TYPE),
                "supervisor Pod {supervisor_pod} reported non-container_t label: {line:?}"
            );
        }
        Ok(())
    })
    .await
    .map_err(Error::msg)
}

/// A restrictive filesystem policy denies writes to /dev/shm without an AVC.
#[testkit::test]
#[serial(selinux)]
async fn restrictive_filesystem_policy_denies_dev_shm_write(cx: &mut Context) -> testkit::Result {
    run_audited("filesystem denial", || async {
        let sandbox = cx
            .cli_sandbox("shm")
            .image(WORKLOAD_IMAGE)
            .policy_yaml(r"version: 1
filesystem_policy:
  include_workdir: true
  read_only: [/usr, /lib, /etc, /proc, /dev]
  read_write: [/sandbox, /tmp]
landlock:
  compatibility: hard_requirement
process:
  run_as_user: sandbox
  run_as_group: sandbox
")
            .create_ready()
            .await?;
        let output = sandbox.exec([
            "sh",
            "-lc",
            "set -eu; test -d /dev/shm; if printf blocked >/dev/shm/openshell-landlock-denied 2>/dev/null; then exit 23; fi; test ! -e /dev/shm/openshell-landlock-denied; echo landlock-denied-ok",
        ]).await;
        sandbox.delete().await?;
        output?.expect_stdout("landlock-denied-ok\n")?;
        Ok(())
    })
    .await
    .map_err(Error::msg)
}

#[test]
fn audited_scenario_keeps_both_failures() {
    let error = combine_results(
        Err("sandbox failed".to_string()),
        Err("AVC detected".to_string()),
    )
    .unwrap_err();
    assert_eq!(error, "sandbox failed; AVC detected");
}
