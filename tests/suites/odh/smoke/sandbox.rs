// SPDX-License-Identifier: Apache-2.0

//! Basic sandbox create/exec/delete on an ODH/RHOAI OpenShift deployment.

use std::time::Duration;

use testkit::Context;

use crate::odh_harness::WORKLOAD_IMAGE;

/// Attached CLI create streams the main output, then CLI exec and delete work.
#[testkit::test]
async fn test_create_delete(cx: &mut Context) -> testkit::Result {
    let name = cx.name("smoke");
    cx.track(&name);
    // Keep the main command alive for the separate exec request.
    let mut create = cx.cli_handle().spawn([
        "sandbox",
        "create",
        "--name",
        &name,
        "--no-tty",
        "--from",
        WORKLOAD_IMAGE,
        "--",
        "sh",
        "-c",
        "echo odh-smoke-ok; exec sleep infinity",
    ])?;
    create
        .stdout_until(Duration::from_secs(180), |line| {
            line.trim() == "odh-smoke-ok"
        })
        .await?;

    cx.cli([
        "sandbox",
        "exec",
        "--name",
        &name,
        "--no-tty",
        "--",
        "printf",
        "odh-exec-ok",
    ])
    .await?
    .expect_stdout("odh-exec-ok")?;

    let sandbox = cx.adopt(&name).await?;
    cx.cli(["sandbox", "delete", &name]).await?.success()?;
    sandbox.wait_absent(Duration::from_secs(30)).await
}
