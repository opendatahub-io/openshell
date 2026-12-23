// SPDX-License-Identifier: Apache-2.0

//! KEDA, Prometheus and Kubernetes' HPA controller are installed by the
//! k3s-autoscaling installer. Only sandbox API calls change the load here:
//! the test never patches replicas, injects metrics or upgrades Helm values.

use std::time::Duration;

use futures::future::try_join_all;
use kube_support::k8s_openapi::api::core::v1::Pod;
use kube_support::kube::api::{Patch, PatchParams};
use kube_support::{Cluster, KubeResultExt as _};
use serde_json::Value;
use shared_supervisor_support::{
    Generation, MainProcess, counts_past, create, expect_host_reachable, generation, main_process,
    owner_of, policy, start_host, supervisor_deployment, supervisor_pods,
};
use testkit::sdk::raw::proto;
use testkit::{Context, Error, Poll, Result, Sandbox, poll_until};
use tokio::time::Instant;

const CONVERGENCE: Duration = Duration::from_mins(5);
const INTERVAL: Duration = Duration::from_secs(3);
// More than two HPA sync periods, with the fixture's five-second scrape.
const HOLD: Duration = Duration::from_secs(45);

fn main() -> std::process::ExitCode {
    testkit::main()
}

struct Fleet {
    cluster: Cluster,
    gateway: String,
    supervisor: String,
}

impl Fleet {
    async fn new() -> Result<Self> {
        let cluster = Cluster::from_env().await?;
        let supervisor = supervisor_deployment(&cluster)
            .await?
            .metadata
            .name
            .ok_or_else(|| Error::msg("supervisor Deployment has no name"))?;
        Ok(Self {
            gateway: cluster.gateway_workload().await?.name,
            supervisor,
            cluster,
        })
    }

    async fn json(&self, path: &str) -> Result<Value> {
        let request = http::Request::get(path)
            .body(Vec::new())
            .map_err(|error| Error::from_error(&error))?;
        self.cluster
            .client()
            .request(request)
            .await
            .kube_context(format!("GET {path}"))
    }

    async fn resource(&self, group: &str, kind: &str, name: &str) -> Result<Value> {
        self.json(&format!(
            "/apis/{group}/namespaces/{}/{kind}/{name}",
            self.cluster.namespace()
        ))
        .await
    }

    async fn replicas(&self, name: &str) -> Result<(i64, i64)> {
        let deployment = self.resource("apps/v1", "deployments", name).await?;
        Ok((
            deployment["spec"]["replicas"].as_i64().unwrap_or(0),
            deployment["status"]["availableReplicas"]
                .as_i64()
                .unwrap_or(0),
        ))
    }

    async fn sizes(&self) -> Result<((i64, i64), (i64, i64))> {
        Ok((
            self.replicas(&self.gateway).await?,
            self.replicas(&self.supervisor).await?,
        ))
    }

    /// Inspect KEDA ownership and live external metrics through the API.
    async fn controllers(&self) -> Result {
        for name in [&self.gateway, &self.supervisor] {
            let object = self
                .resource("keda.sh/v1alpha1", "scaledobjects", name)
                .await?;
            let hpa_name = object["status"]["hpaName"]
                .as_str()
                .ok_or_else(|| Error::msg(format!("ScaledObject {name} has no HPA: {object}")))?;
            let hpa = self
                .resource("autoscaling/v2", "horizontalpodautoscalers", hpa_name)
                .await?;
            testkit::ensure!(
                object["spec"]["triggers"]
                    .as_array()
                    .is_some_and(|triggers| {
                        triggers.len() == 2
                            && triggers[0]["type"] == "prometheus"
                            && triggers[0]["name"] == "capacity"
                            && triggers[0]["metricType"] == "AverageValue"
                            && triggers[0]["metadata"]["threshold"] == "0.75"
                            && triggers[1]["name"] == "membership-guard"
                            && triggers[1]["metricType"] == "Value"
                            && triggers[1]["metadata"]["threshold"] == "1"
                            && triggers.iter().all(|trigger| {
                                trigger["metadata"]["query"]
                                    .as_str()
                                    .is_some_and(|query| !query.contains("kube_deployment"))
                            })
                    }),
                "{name} must scale exclusively from real Prometheus capacity: {object}"
            );
            testkit::ensure!(
                hpa["metadata"]["ownerReferences"]
                    .as_array()
                    .is_some_and(|owners| {
                        owners.iter().any(|owner| {
                            owner["uid"] == object["metadata"]["uid"]
                                && owner["kind"] == "ScaledObject"
                                && owner["controller"] == true
                        })
                    }),
                "KEDA does not own HPA {hpa_name}: {hpa}"
            );
            for direction in ["scaleUp", "scaleDown"] {
                testkit::ensure!(
                    object["spec"]["advanced"]["horizontalPodAutoscalerConfig"]["behavior"]
                        [direction]["tolerance"]
                        .is_null(),
                    "{name} must use the cluster-wide HPA tolerance: {object}"
                );
            }
            testkit::ensure!(
                hpa["spec"]["behavior"]["scaleDown"]["stabilizationWindowSeconds"] == 60,
                "{hpa_name} did not retain scale-in stabilization: {hpa}"
            );
            testkit::ensure!(
                hpa["status"]["conditions"]
                    .as_array()
                    .is_some_and(|conditions| {
                        conditions
                            .iter()
                            .any(|c| c["type"] == "ScalingActive" && c["status"] == "True")
                    })
                    && hpa["status"]["currentMetrics"]
                        .as_array()
                        .is_some_and(|metrics| {
                            metrics.len() == 2
                                && metrics.iter().all(|metric| metric["type"] == "External")
                                && metrics.iter().any(|metric| {
                                    !metric["external"]["current"]["averageValue"].is_null()
                                })
                                && metrics
                                    .iter()
                                    .any(|metric| !metric["external"]["current"]["value"].is_null())
                        }),
                "{hpa_name} has no working external metric: {hpa}"
            );
        }
        Ok(())
    }

    async fn metric(&self, metric: &str) -> Result<f64> {
        let query = format!(
            "max({metric}{{namespace={:?},openshell_release={:?}}})",
            self.cluster.namespace(),
            self.cluster.release()
        );
        let query = url::form_urlencoded::Serializer::new(String::new())
            .append_pair("query", &query)
            .finish();
        let response = self.json(&format!(
            "/api/v1/namespaces/observability/services/openshell-prometheus-server:80/proxy/api/v1/query?{query}"
        )).await?;
        testkit::ensure!(response["status"] == "success", "Prometheus: {response}");
        response["data"]["result"][0]["value"][1]
            .as_str()
            .and_then(|value| value.parse().ok())
            .ok_or_else(|| Error::msg(format!("Prometheus has no {metric}: {response}")))
    }

    async fn allocations(&self, count: usize) -> Result {
        poll_until(
            "Prometheus to observe real sandbox allocations",
            CONVERGENCE,
            INTERVAL,
            async || {
                let allocated = self
                    .metric("openshell_server_supervisor_pool_allocated_slots")
                    .await?;
                Ok(if allocated == count as f64 {
                    Poll::Ready(())
                } else {
                    Poll::Pending(format!("allocated={allocated}, expected={count}"))
                })
            },
        )
        .await
    }

    async fn wait(&self, gateways: i64, supervisors: i64, survivor: &mut Survivor) -> Result {
        poll_until(
            &format!("KEDA to converge to {gateways} gateways and {supervisors} supervisors"),
            CONVERGENCE,
            INTERVAL,
            async || {
                survivor.probe(&self.cluster).await?;
                let sizes = self.sizes().await?;
                Ok(
                    if sizes == ((gateways, gateways), (supervisors, supervisors)) {
                        Poll::Ready(())
                    } else {
                        Poll::Pending(format!("(desired, available): {sizes:?}"))
                    },
                )
            },
        )
        .await?;
        // HPA availability is asynchronous with Deployment availability.
        poll_until(
            "KEDA HPAs to report external metrics",
            CONVERGENCE,
            INTERVAL,
            async || {
                Ok(match self.controllers().await {
                    Ok(()) => Poll::Ready(()),
                    Err(error) => Poll::Pending(error.to_string()),
                })
            },
        )
        .await
    }

    async fn hold(
        &self,
        gateways: i64,
        supervisors: i64,
        duration: Duration,
        survivor: &mut Survivor,
    ) -> Result {
        let until = Instant::now() + duration;
        while Instant::now() < until {
            testkit::ensure!(
                self.sizes().await? == ((gateways, gateways), (supervisors, supervisors)),
                "replicas changed during threshold/stabilization hold: {:?}",
                self.sizes().await?
            );
            survivor.probe(&self.cluster).await?;
            tokio::time::sleep(INTERVAL).await;
        }
        Ok(())
    }

    async fn diagnostics(&self) {
        for (group, kind) in [
            ("apps/v1", "deployments"),
            ("autoscaling/v2", "horizontalpodautoscalers"),
            ("keda.sh/v1alpha1", "scaledobjects"),
        ] {
            eprintln!("{kind}: {:?}", self.resource(group, kind, "").await);
        }
        for metric in [
            "allocated_slots",
            "members",
            "downscale_safe",
            "snapshot_timestamp_seconds",
        ] {
            eprintln!(
                "pool {metric}: {:?}",
                self.metric(&format!("openshell_server_supervisor_pool_{metric}"))
                    .await
            );
        }
        eprintln!(
            "events: {:?}",
            self.json(&format!(
                "/api/v1/namespaces/{}/events",
                self.cluster.namespace()
            ))
            .await
        );
    }
}

struct Survivor {
    sandbox: Sandbox,
    generation: Generation,
    process: MainProcess,
    port: u16,
}

impl Survivor {
    async fn probe(&mut self, cluster: &Cluster) -> Result {
        self.process = counts_past(&self.sandbox, &self.process).await?;
        testkit::ensure!(
            generation(cluster, self.sandbox.name()).await? == self.generation,
            "autoscaling replaced the survivor's workload Pod or runtime generation"
        );
        poll_until(
            "policy-mediated networking after autoscaling",
            Duration::from_secs(60),
            INTERVAL,
            async || {
                Ok(
                    match expect_host_reachable(&self.sandbox, self.port).await {
                        Ok(()) => Poll::Ready(()),
                        Err(error) => Poll::Pending(error.to_string()),
                    },
                )
            },
        )
        .await
    }

    /// Make Kubernetes remove a member that owns the retained workload. Only
    /// deletion preference changes: KEDA still chooses the replica counts.
    async fn prefer_owner_removal(&self, cluster: &Cluster) -> Result<String> {
        let owner = owner_of(cluster, &self.generation.route)
            .await?
            .ok_or_else(|| Error::msg("retained sandbox has no supervisor owner"))?;
        for pod in supervisor_pods(cluster).await? {
            let cost = if pod == owner { "-1000" } else { "1000" };
            cluster
                .api::<Pod>()
                .patch(
                    &pod,
                    &PatchParams::default(),
                    &Patch::Merge(serde_json::json!({
                        "metadata": {"annotations": {"controller.kubernetes.io/pod-deletion-cost": cost}}
                    })),
                )
                .await
                .kube_context(format!("set scale-in deletion preference for {pod}"))?;
        }
        Ok(owner)
    }

    async fn transferred_from(&mut self, cluster: &Cluster, previous: &str) -> Result {
        poll_until(
            "scale-in to transfer the retained sandbox from the removed supervisor",
            CONVERGENCE,
            INTERVAL,
            async || {
                let owner = owner_of(cluster, &self.generation.route).await?;
                let removed = !supervisor_pods(cluster)
                    .await?
                    .iter()
                    .any(|pod| pod == previous);
                if removed && owner.as_deref().is_some_and(|owner| owner != previous) {
                    self.probe(cluster).await?;
                    Ok(Poll::Ready(()))
                } else {
                    Ok(Poll::Pending(format!(
                        "previous={previous}, removed={removed}, owner={owner:?}"
                    )))
                }
            },
        )
        .await
    }

    async fn logs(&self) -> Result {
        // main's legacy gateway buffers are replica-local. A read can land
        // on a gateway other than the supervisor's session owner; require a
        // bounded successful read with sandbox records, not historical HA
        // guarantees supplied by the separate logging refactor.
        let gateway = testkit::Gateway::from_env()?;
        poll_until(
            "sandbox logs through the scaled gateway",
            Duration::from_secs(60),
            INTERVAL,
            async || {
                // Use a fresh service connection to avoid pinning every retry
                // to a replica that never owned this sandbox's legacy buffer.
                let response = gateway
                    .connect()
                    .await?
                    .raw_grpc()
                    .get_sandbox_logs(proto::GetSandboxLogsRequest {
                        sandbox: self.sandbox.name().to_string(),
                        workspace_scope: Some(proto::workspace_selector(&gateway.workspace)),
                        lines: 500,
                        sources: vec!["sandbox".to_string()],
                        ..Default::default()
                    })
                    .await?
                    .into_inner();
                Ok(
                    if response
                        .logs
                        .iter()
                        .any(|line| line.source == "sandbox" && !line.message.is_empty())
                    {
                        Poll::Ready(())
                    } else {
                        Poll::Pending(format!("no sandbox records: {response:?}"))
                    },
                )
            },
        )
        .await
    }
}

async fn exercise(cx: &Context, fleet: &Fleet) -> Result {
    let host = start_host().await?;
    let sandbox = create(cx, "keep", policy(host.port)).await?;
    let mut survivor = Survivor {
        generation: generation(&fleet.cluster, sandbox.name()).await?,
        process: main_process(&sandbox).await?,
        sandbox,
        port: host.port,
    };
    fleet.wait(2, 2, &mut survivor).await?;
    let mut others = Vec::new();
    for count in 2..=10 {
        others.push(create(cx, &format!("s{count}"), policy(host.port)).await?);
        match count {
            6 | 9 => {
                fleet.allocations(count).await?;
                let supervisors = if count == 6 { 2 } else { 3 };
                fleet.wait(2, supervisors, &mut survivor).await?;
                fleet.hold(2, supervisors, HOLD, &mut survivor).await?;
            }
            7 => fleet.wait(2, 3, &mut survivor).await?,
            10 => fleet.wait(3, 4, &mut survivor).await?,
            _ => {}
        }
        survivor.probe(&fleet.cluster).await?;
    }
    fleet.allocations(10).await?;
    survivor.logs().await?;

    let previous_owner = survivor.prefer_owner_removal(&fleet.cluster).await?;
    // Seed a full stabilization window at peak load before dropping it.
    fleet
        .hold(3, 4, Duration::from_secs(65), &mut survivor)
        .await?;
    // Observe stabilization while deletions run: waiting for every workload
    // to finish deleting could consume the entire stabilization window.
    tokio::try_join!(
        async {
            try_join_all(others.iter().map(Sandbox::delete)).await?;
            Ok::<(), Error>(())
        },
        fleet.hold(3, 4, Duration::from_secs(15), &mut survivor)
    )?;
    fleet.allocations(1).await?;
    fleet.wait(2, 2, &mut survivor).await?;
    survivor
        .transferred_from(&fleet.cluster, &previous_owner)
        .await?;
    survivor.probe(&fleet.cluster).await?;
    survivor.logs().await?;
    Ok(())
}

/// Real sandbox allocation beyond the HPA deadband scales supervisors and
/// gateways; target occupancy holds, and stabilized scale-in keeps
/// the survivor's process, exec, policy-mediated network and log API working.
#[testkit::test]
async fn capacity_scaling_preserves_workloads(cx: &mut Context) -> Result {
    testkit::require_disposable_gateway()?;
    cx.expect_compute_driver("kubernetes").await?;
    let fleet = Fleet::new().await?;
    let result = exercise(cx, &fleet).await;
    if result.is_err() {
        fleet.diagnostics().await;
    }
    result
}
