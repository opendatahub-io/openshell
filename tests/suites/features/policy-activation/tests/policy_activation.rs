// SPDX-License-Identifier: Apache-2.0

//! A sandbox whose image policy is invalid once its providers are attached
//! never launches its main command until the policy is repaired.
//!
//! The policy the image embeds is valid on its own, but a provider with a
//! credentialed REST endpoint makes the same L4 endpoint unsafe. The
//! supervisor finds this only at startup, so the gateway reports
//! `ConfigurationInvalid` and waits for `policy set` to repair it.
//!
//! Everything is checked through the gateway. The main command appends a
//! line with its start time to a marker file, so after the repair the marker
//! shows how many times it launched and when. Before the repair, the
//! supervisor's logs show the rejection but no process start.
//!
//! The image is built with the gateway's container engine (see the
//! `container-engine-support` crate), so the suite runs on the Docker and
//! Podman rows.

use std::time::{Duration, SystemTime, UNIX_EPOCH};

use container_engine_support::Engine;
use testkit::{Context, Poll, Result, ResultExt as _, Sandbox, YamlFile};

fn main() -> std::process::ExitCode {
    testkit::main()
}

/// The file the main command appends `started <unix seconds>` to.
const MARKER: &str = "/sandbox/activation-count";
const WORKLOAD: &str =
    "echo \"started $(date +%s)\" >> /sandbox/activation-count; exec sleep infinity";
/// The endpoint the image policy allows: L4, with no protocol. Valid alone,
/// unsafe once a provider injects credentials for the same endpoint.
const L4_ENDPOINT: &str = "      - host: api.example.com
        port: 443
";
/// The repair: the same endpoint with L7 inspection.
const REST_ENDPOINT: &str = "      - host: api.example.com
        port: 443
        protocol: rest
        access: full
";

/// The provider credential's environment variable and value. The value must
/// never appear in the sandbox's details.
const TOKEN_ENV: &str = "ACTIVATION_TOKEN";
const TOKEN: &str = "activation-test-not-a-real-secret";
/// What the supervisor logs when it rejects the startup configuration.
const REJECTION: &str = "credentialed endpoint 'api.example.com:443'";
/// How long the supervisor may take to report the rejection, and the CLI to
/// finish the create once the policy is repaired.
const ADMISSION_TIMEOUT: Duration = Duration::from_secs(120);
/// How long the test watches the rejected sandbox before repairing it. The
/// supervisor logs an unchanged rejection once; a supervisor that crashed and
/// restarted in this window would log it again.
const QUARANTINE_OBSERVATION: Duration = Duration::from_secs(3);

/// A sandbox whose image policy conflicts with its provider is held in
/// Provisioning with `ConfigurationInvalid`, launches only after `policy set`
/// repairs the policy, keeps that policy when a later replacement is unsafe,
/// and revalidates before relaunching after stop and start.
#[testkit::test]
async fn invalid_image_provider_bundle_waits_for_repair_before_launch(
    cx: &mut Context,
) -> testkit::Result {
    let image = Engine::from_env()?
        .build_test_image(cx, "policy-activation", &containerfile()?)
        .await?;

    // Without a provider the image policy is valid and the command launches.
    let standalone = cx
        .cli_sandbox("al")
        .image(&image.tag)
        .command(["sh", "-c", WORKLOAD])
        .create_ready()
        .await
        .context("the image policy activates without a provider")?;
    let launches = launch_times(&standalone).await?;
    testkit::ensure!(
        launches.len() == 1,
        "the standalone sandbox launched {} times: {launches:?}",
        launches.len()
    );
    standalone.delete().await?;

    let provider = cx.name("ap");
    cx.install_provider(&provider, &profile(&provider), &[(TOKEN_ENV, TOKEN)])
        .await?;

    // The CLI waits for the sandbox to be Ready, so it blocks until repair.
    let name = cx.name("ac");
    cx.track(&name);
    let create = cx.cli_spawn([
        "sandbox",
        "create",
        "--name",
        &name,
        "--no-tty",
        "--detach",
        "--from",
        &image.tag,
        "--provider",
        &provider,
        "--",
        "sh",
        "-c",
        WORKLOAD,
    ])?;
    let sandbox = adopt_when_created(cx, &name).await?;
    expect_rejected(&sandbox).await?;
    sandbox
        .logs_until("the startup rejection", |logs| logs.contains(REJECTION))
        .await?;

    // A stable gate neither launches the command nor retries in a loop.
    tokio::time::sleep(QUARANTINE_OBSERVATION).await;
    expect_rejected(&sandbox).await?;
    let logs = sandbox.logs().await?.to_string();
    let rejections = logs.lines().filter(|line| line.contains(REJECTION)).count();
    testkit::ensure!(
        rejections == 1,
        "the unchanged startup rejection was logged {rejections} times:\n{logs}"
    );
    testkit::ensure!(
        !logs.contains("Process started"),
        "the main command started before the policy was repaired:\n{logs}"
    );

    let repaired = YamlFile::new(&policy(REST_ENDPOINT))?;
    let repaired_at = unix_seconds();
    cx.cli(["policy", "set", &name, "--policy", repaired.path()?])
        .await?
        .success()
        .context("repair the policy")?;
    create
        .output(ADMISSION_TIMEOUT)
        .await?
        .success()
        .context("the blocked create finishes after the repair")?;
    let launches = launch_times(&sandbox).await?;
    testkit::ensure!(
        launches.len() == 1 && launches[0] >= repaired_at,
        "the main command must launch once, after the repair at {repaired_at}: {launches:?}"
    );

    // An unsafe replacement must not displace the admitted policy.
    let unsafe_policy = YamlFile::new(&policy(L4_ENDPOINT))?;
    cx.cli(["policy", "set", &name, "--policy", unsafe_policy.path()?])
        .await?
        .failure()
        .context("the unsafe replacement is rejected")?;
    let after = launch_times(&sandbox).await?;
    testkit::ensure!(
        after == launches,
        "the rejected replacement relaunched the main command: {after:?}"
    );

    // Stop and start runs the admission gate again before the saved command
    // launches. Clear the marker to see that new launch.
    sandbox.exec(["rm", "-f", MARKER]).await?.success()?;
    sandbox.stop().await?;
    let restarted_at = unix_seconds();
    sandbox.start().await?;
    let launches = launch_times(&sandbox).await?;
    testkit::ensure!(
        launches.len() == 1 && launches[0] >= restarted_at,
        "the main command must launch once after the restart at {restarted_at}: {launches:?}"
    );
    Ok(())
}

/// A sandbox policy that allows `endpoint` for curl.
fn policy(endpoint: &str) -> String {
    format!(
        "version: 1
filesystem_policy:
  include_workdir: true
  read_only: [/usr, /lib, /lib64, /proc, /etc, /dev/urandom]
  read_write: [/sandbox, /tmp, /dev/null]
landlock:
  compatibility: best_effort
process:
  run_as_user: sandbox
  run_as_group: sandbox
network_policies:
  image_api:
    endpoints:
{endpoint}    binaries:
      - path: /usr/bin/curl
"
    )
}

/// An image that runs as `sandbox` and embeds the L4 policy at
/// `/etc/openshell/policy.yaml`, written with `printf`.
fn containerfile() -> Result<String> {
    let policy = policy(L4_ENDPOINT);
    testkit::ensure!(
        !policy.contains(['%', '\'', '\\']),
        "the image policy can't be written with printf: {policy}"
    );
    let policy = policy.replace('\n', "\\n");
    Ok(format!(
        "FROM {}
RUN groupadd sandbox && useradd -m -g sandbox sandbox \\
    && mkdir -p /sandbox /etc/openshell && chown sandbox:sandbox /sandbox \\
    && printf '{policy}' > /etc/openshell/policy.yaml
WORKDIR /sandbox
USER sandbox
",
        testkit::base_image()
    ))
}

/// A provider profile `id` with a credentialed REST endpoint on the host the
/// image policy allows at L4.
fn profile(id: &str) -> String {
    format!(
        "id: {id}
display_name: Activation test
category: other
credentials:
  - name: token
    env_vars: [{TOKEN_ENV}]
    required: true
    auth_style: bearer
    header_name: authorization
endpoints:
  - host: api.example.com
    port: 443
    protocol: rest
    access: full
binaries:
  - path: /usr/bin/curl
"
    )
}

/// The sandbox `name` once the spawned CLI has created it.
async fn adopt_when_created(cx: &Context, name: &str) -> Result<Sandbox> {
    testkit::poll_until(
        &format!("sandbox {name} to be created"),
        ADMISSION_TIMEOUT,
        Duration::from_millis(500),
        async || {
            Ok(match cx.adopt(name).await {
                Ok(sandbox) => Poll::Ready(sandbox),
                Err(error) => Poll::Pending(error.to_string()),
            })
        },
    )
    .await
}

/// Wait until the sandbox reports `ConfigurationInvalid`, then check it is
/// still Provisioning and its details don't hold the credential.
async fn expect_rejected(sandbox: &Sandbox) -> Result {
    let details = testkit::poll_until(
        &format!("sandbox {} to reject its configuration", sandbox.name()),
        ADMISSION_TIMEOUT,
        Duration::from_millis(500),
        async || {
            let details = sandbox.get_json().await?;
            Ok(if details.to_string().contains("ConfigurationInvalid") {
                Poll::Ready(details)
            } else {
                Poll::Pending(details.to_string())
            })
        },
    )
    .await?;
    testkit::ensure!(
        details["phase"] == "Provisioning",
        "a sandbox with a rejected configuration must stay Provisioning: {details}"
    );
    testkit::ensure!(
        !details.to_string().contains(TOKEN),
        "the sandbox details hold the provider credential"
    );
    Ok(())
}

/// The start times the main command recorded in [`MARKER`], once it has
/// recorded at least one.
async fn launch_times(sandbox: &Sandbox) -> Result<Vec<u64>> {
    let output = sandbox
        .poll_exec(
            &format!("the main command of {} to start", sandbox.name()),
            Duration::from_secs(30),
            ["cat", MARKER],
            |output| output.exit_code == 0 && output.stdout.contains("started "),
        )
        .await?;
    output
        .stdout
        .lines()
        .map(|line| {
            line.strip_prefix("started ")
                .and_then(|secs| secs.trim().parse().ok())
                .ok_or_else(|| testkit::Error::msg(format!("unexpected marker line {line:?}")))
        })
        .collect()
}

fn unix_seconds() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .expect("the clock is after the Unix epoch")
        .as_secs()
}
