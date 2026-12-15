// SPDX-License-Identifier: Apache-2.0

//! `SELinux` process-label coverage for downstream `OpenShift` runs.

use serial_test::serial;
use testkit::{Context, Error};

use crate::odh_harness::{WORKLOAD_IMAGE, sandbox_namespace};

use crate::odh_harness::oc::{paired_supervisor_pod, supervisor_selinux_label};
use crate::odh_harness::sandbox::{SandboxSlot, create_cli_sandbox};
use crate::odh_harness::selinux::SelinuxAudit;

/// OCP's container `SELinux` type. The complete label includes per-pod MLS/MCS
/// categories, which vary and must not be hard-coded.
const CONTAINER_TYPE: &str = ":container_t:";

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
    let Some(audit) = SelinuxAudit::begin().await.map_err(Error::msg)? else {
        eprintln!("skipping SELinux-only test outside OpenShift");
        return Ok(());
    };
    audit.audit_after_teardown(cx, "supervisor label");
    let sandbox = cx
        .sandbox(SandboxSlot::First.suffix())
        .image(WORKLOAD_IMAGE)
        .create_ready()
        .await?;
    let namespace = sandbox_namespace();
    let supervisor_pod = paired_supervisor_pod(&namespace, sandbox.name())
        .await
        .map_err(Error::msg)?;
    let label = supervisor_selinux_label(&namespace, &supervisor_pod).await;
    for line in label.map_err(Error::msg)?.lines() {
        testkit::ensure!(
            line.contains(CONTAINER_TYPE),
            "supervisor Pod {supervisor_pod} reported non-container_t label: {line:?}"
        );
    }
    Ok(())
}

/// A restrictive filesystem policy denies writes to /dev/shm without an AVC.
#[testkit::test]
#[serial(selinux)]
async fn restrictive_filesystem_policy_denies_dev_shm_write(cx: &mut Context) -> testkit::Result {
    let Some(audit) = SelinuxAudit::begin().await.map_err(Error::msg)? else {
        eprintln!("skipping SELinux-only test outside OpenShift");
        return Ok(());
    };
    audit.audit_after_teardown(cx, "filesystem denial");
    let sandbox = create_cli_sandbox(
        cx,
        SandboxSlot::First,
        Some(
            r"version: 1
filesystem_policy:
  include_workdir: true
  read_only: [/usr, /lib, /etc, /proc, /dev]
  read_write: [/sandbox, /tmp]
landlock:
  compatibility: hard_requirement
process:
  run_as_user: sandbox
  run_as_group: sandbox
",
        ),
    )
    .await?;
    let output = sandbox.exec([
        "sh",
        "-lc",
        "set -eu; test -d /dev/shm; if printf blocked >/dev/shm/openshell-landlock-denied 2>/dev/null; then exit 23; fi; test ! -e /dev/shm/openshell-landlock-denied; echo landlock-denied-ok",
    ]).await;
    output?.expect_stdout("landlock-denied-ok\n")?;
    Ok(())
}
