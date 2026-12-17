// SPDX-License-Identifier: Apache-2.0

//! Real discovery and dedicated or shared supervisors behind the Helm-deployed Envoy router.
//! The k3s-service-router-envoy installer provides a trusted discovery identity,
//! the application certificate, and a router image built from the candidate.

use std::collections::HashSet;
use std::time::Duration;

use app_listener::Listener;
use app_listener::fixture::{self, ExposedApp};
use kube_support::k8s_openapi::api::core::v1::Service;
use kube_support::{Cluster, KubeResultExt as _};
use serde_json::Value;
use testkit::{Context, Error, Poll, Result, poll_until};

fn main() -> std::process::ExitCode {
    testkit::main()
}

async fn host(cx: &Context, sandbox: &str, name: &str) -> Result<String> {
    let services: Value = cx
        .cli(["service", "list", sandbox, "--output", "json"])
        .await?
        .success()?
        .json()?;
    let service = services["services"]
        .as_array()
        .and_then(|items| items.iter().find(|item| item["service"] == name))
        .ok_or_else(|| Error::msg(format!("missing service {name:?} in {services}")))?;
    testkit::ensure!(
        service["gateway_url"] == "",
        "gateway URL must not be advertised: {service}"
    );
    testkit::ensure!(
        service["url"] == service["application_url"],
        "application URL must be authoritative: {service}"
    );
    let url = url::Url::parse(service["url"].as_str().unwrap_or_default())
        .map_err(|error| Error::msg(error.to_string()))?;
    testkit::ensure!(url.scheme() == "https", "expected HTTPS: {url}");
    url.host_str()
        .map(str::to_string)
        .ok_or_else(|| Error::msg("service URL has no hostname"))
}

async fn response(listener: &Listener, hostname: &str) -> Result<Value> {
    poll_until(
        "application routed by discovery",
        Duration::from_secs(60),
        Duration::from_millis(250),
        async || match listener.get(hostname).await {
            Ok(response) if response.status == 200 => Ok(Poll::Ready(response.json()?)),
            Ok(response) => Ok(Poll::Pending(format!("HTTP {}", response.status))),
            Err(error) => Ok(Poll::Pending(error.to_string())),
        },
    )
    .await
}

/// Discovery routes each service to its sandbox; withdrawing one service closes
/// its WebSocket while the other services keep serving the same processes.
#[testkit::test]
async fn discovered_services_route_and_withdraw_independently(cx: &mut Context) -> Result {
    let cluster = Cluster::from_env().await?;
    let service = cluster
        .api::<Service>()
        .get(&format!("{}-proxy", cluster.release()))
        .await
        .kube_context("get chart-owned router Service")?;
    let spec = service
        .spec
        .ok_or_else(|| Error::msg("router Service has no spec"))?;
    let ip = spec
        .cluster_ip
        .ok_or_else(|| Error::msg("router Service has no IP"))?
        .parse()
        .map_err(|error| Error::msg(format!("invalid router IP: {error}")))?;
    let listener = Listener::new(ip, 443, &fixture::ca()?)?;
    let first = ExposedApp::start(cx, "one").await?;
    let second = ExposedApp::start(cx, "two").await?;
    let third = ExposedApp::start(cx, "three").await?;
    cx.cli(["service", "expose", first.name(), "8080", "web"])
        .await?
        .success()?;
    let unnamed = host(cx, first.name(), "").await?;
    let named = host(cx, first.name(), "web").await?;
    let other = host(cx, second.name(), "").await?;
    let last = host(cx, third.name(), "").await?;
    testkit::ensure!(
        HashSet::from([&unnamed, &named, &other, &last]).len() == 4,
        "services need distinct URLs"
    );
    let a = response(&listener, &unnamed).await?;
    let b = response(&listener, &named).await?;
    let c = response(&listener, &other).await?;
    let d = response(&listener, &last).await?;
    testkit::ensure!(
        a["boot"].is_string() && a["boot"] == b["boot"] && a["boot"] != c["boot"],
        "requests reached incorrect sandboxes"
    );
    testkit::ensure!(
        d["boot"].is_string() && d["boot"] != a["boot"] && d["boot"] != c["boot"],
        "third sandbox did not receive its own traffic"
    );
    let mut stream = listener.websocket(&named).await?;
    stream.echo().await?;
    cx.cli(["service", "delete", first.name(), "web"])
        .await?
        .success()?;
    stream.expect_closed(Duration::from_secs(30)).await?;
    poll_until(
        "withdrawn service rejected",
        Duration::from_secs(30),
        Duration::from_millis(250),
        async || match listener.get(&named).await {
            Ok(response) if response.status == 200 => {
                Ok(Poll::Pending("withdrawal not observed".into()))
            }
            _ => Ok(Poll::Ready(())),
        },
    )
    .await?;
    testkit::ensure!(
        response(&listener, &unnamed).await?["boot"] == a["boot"],
        "unrelated service changed"
    );
    testkit::ensure!(
        response(&listener, &other).await?["boot"] == c["boot"],
        "unrelated sandbox changed"
    );
    testkit::ensure!(
        response(&listener, &last).await?["boot"] == d["boot"],
        "third sandbox changed"
    );
    Ok(())
}
