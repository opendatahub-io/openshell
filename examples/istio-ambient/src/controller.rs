// SPDX-License-Identifier: Apache-2.0

use crate::{Config, State, policy};
use anyhow::{Context, Result, bail, ensure};
use k8s_openapi::api::{
    core::v1::{Namespace, Pod},
    networking::v1::NetworkPolicy,
};
use kube::{
    Api, Client, ResourceExt,
    api::{
        ApiResource, DeleteParams, DynamicObject, GroupVersionKind, ListParams, Patch, PatchParams,
    },
};
use serde_json::Value;
use std::{
    collections::{BTreeMap, HashSet},
    sync::{Arc, RwLock},
    time::{Duration, Instant},
};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

pub struct Controller {
    pub client: Client,
    pub config: Arc<Config>,
    pub state: Arc<RwLock<State>>,
    pub wake: Arc<tokio::sync::Notify>,
}

fn dynamic(
    client: Client,
    ns: &str,
    group: &str,
    version: &str,
    kind: &str,
    plural: &str,
) -> Api<DynamicObject> {
    let mut resource = ApiResource::from_gvk(&GroupVersionKind::gvk(group, version, kind));
    resource.plural = plural.to_owned();
    Api::namespaced_with(client, ns, &resource)
}

impl Controller {
    pub async fn run(self: Arc<Self>) {
        loop {
            match self.reconcile().await {
                Ok(names) => {
                    let mut state = self.state.write().unwrap();
                    if state.checked.is_none() {
                        eprintln!("ambient controller ready");
                    }
                    state.checked = Some(Instant::now());
                    state.names = names;
                }
                Err(error) => {
                    self.state.write().unwrap().checked = None;
                    eprintln!("ambient controller not ready: {error:#}");
                    if let Err(error) = self.revoke().await {
                        eprintln!("allowance revocation failed: {error}");
                    }
                }
            }
            tokio::select! {
                _ = tokio::time::sleep(Duration::from_secs(1)) => {},
                _ = self.wake.notified() => {},
            }
        }
    }

    pub async fn revoke(&self) -> Result<()> {
        let api: Api<NetworkPolicy> = Api::namespaced(self.client.clone(), &self.config.namespace);
        for p in api
            .list(
                &ListParams::default()
                    .labels(&format!("app.kubernetes.io/managed-by={}", policy::OWNER)),
            )
            .await?
        {
            match api.delete(&p.name_any(), &DeleteParams::default()).await {
                Ok(_) => {}
                Err(kube::Error::Api(e)) if e.code == 404 => {}
                Err(e) => return Err(e.into()),
            }
        }
        Ok(())
    }

    async fn reconcile(&self) -> Result<HashSet<String>> {
        let ns = &self.config.namespace;
        self.verify_protection().await?;
        let namespace: Api<Namespace> = Api::all(self.client.clone());
        let namespace = namespace.get(ns).await?;
        ensure!(
            namespace
                .labels()
                .get("istio.io/dataplane-mode")
                .map(String::as_str)
                == Some("ambient"),
            "namespace is not ambient-enrolled"
        );
        let principal = self.config.principal();
        let guards = policy::guards(ns, &principal);
        for desired in &guards {
            let kind = desired["kind"].as_str().unwrap();
            let plural = if kind == "AuthorizationPolicy" {
                "authorizationpolicies"
            } else {
                "peerauthentications"
            };
            let api = dynamic(
                self.client.clone(),
                ns,
                "security.istio.io",
                "v1",
                kind,
                plural,
            );
            let name = desired["metadata"]["name"].as_str().unwrap();
            if let Some(current) = api.get_opt(name).await? {
                ensure!(
                    current
                        .labels()
                        .get("app.kubernetes.io/managed-by")
                        .map(String::as_str)
                        == Some(policy::OWNER),
                    "guard name collision: {name}"
                );
                if current.data["spec"] == desired["spec"] {
                    continue;
                }
            }
            // Close existing transport before repairing or creating a guard.
            self.state.write().unwrap().checked = None;
            self.revoke().await?;
            api.patch(
                name,
                &PatchParams::apply(policy::OWNER).force(),
                &Patch::Apply(desired),
            )
            .await?;
        }

        let sandboxes = dynamic(
            self.client.clone(),
            ns,
            "agents.x-k8s.io",
            "v1beta1",
            "Sandbox",
            "sandboxes",
        )
        .list(&ListParams::default().labels(&format!(
            "openshell.ai/gateway-id={}",
            self.config.gateway_id
        )))
        .await?;
        let mut identities = BTreeMap::new();
        let mut names = HashSet::new();
        for sandbox in sandboxes {
            let annotations = &sandbox.data["spec"]["podTemplate"]["metadata"]["annotations"];
            if sandbox.metadata.deletion_timestamp.is_some()
                || annotations[policy::MANAGED] != "true"
                || annotations[policy::DNS] != "false"
            {
                continue;
            }
            ensure!(
                sandbox
                    .labels()
                    .get("openshell.ai/sandbox-workspace")
                    .map(String::as_str)
                    == Some("default"),
                "only default workspace supported"
            );
            let pair = sandbox
                .labels()
                .get("openshell.ai/sandbox-id")
                .cloned()
                .context("sandbox id absent")?;
            let name = sandbox
                .labels()
                .get("openshell.ai/sandbox-name")
                .cloned()
                .context("sandbox name absent")?;
            identities.insert(pair, sandbox.uid().context("Sandbox UID absent")?);
            names.insert(name);
        }
        let pods: Api<Pod> = Api::namespaced(self.client.clone(), ns);
        let observed = pods
            .list(&ListParams::default().labels("openshell.ai/boundary-role"))
            .await?;
        let tunnels: Api<Pod> = Api::namespaced(self.client.clone(), &self.config.istio_namespace);
        let tunnel_pods = tunnels
            .list(&ListParams::default().labels("app=ztunnel"))
            .await?;
        ensure!(
            tunnel_pods.items.len() == 1,
            "example supports exactly one ztunnel/node"
        );
        let tunnel = &tunnel_pods.items[0];
        ensure!(
            tunnel
                .status
                .as_ref()
                .and_then(|s| s.conditions.as_ref())
                .is_some_and(|conditions| conditions
                    .iter()
                    .any(|c| c.type_ == "Ready" && c.status == "True")),
            "ztunnel is not ready"
        );
        let dump = tokio::time::timeout(
            Duration::from_secs(3),
            config_dump(&tunnels, &tunnel.name_any()),
        )
        .await??;
        let network: Api<NetworkPolicy> = Api::namespaced(self.client.clone(), ns);
        let mut desired_names = HashSet::new();
        for desired in
            desired_allowances(&self.config, &identities, &observed.items, tunnel, &dump)?
        {
            let name = desired["metadata"]["name"].as_str().unwrap().to_owned();
            if let Some(current) = network.get_opt(&name).await? {
                ensure!(
                    current
                        .labels()
                        .get("app.kubernetes.io/managed-by")
                        .map(String::as_str)
                        == Some(policy::OWNER),
                    "allowance name collision"
                );
            }
            network
                .patch(
                    &name,
                    &PatchParams::apply(policy::OWNER).force(),
                    &Patch::Apply(&desired),
                )
                .await?;
            desired_names.insert(name);
        }
        for p in network
            .list(
                &ListParams::default()
                    .labels(&format!("app.kubernetes.io/managed-by={}", policy::OWNER)),
            )
            .await?
        {
            if !desired_names.contains(&p.name_any()) {
                network
                    .delete(&p.name_any(), &DeleteParams::default())
                    .await?;
            }
        }
        Ok(names)
    }

    async fn verify_protection(&self) -> Result<()> {
        // Exact specs include namespace selection and Fail/Deny behavior. A
        // merely existing policy, or an unbound policy, is not protection.
        for document in include_str!("../deploy/protection.yaml").split("\n---\n") {
            let expected: Value = serde_yml::from_str(document)?;
            let kind = expected["kind"]
                .as_str()
                .context("protection kind absent")?;
            let mut resource = ApiResource::from_gvk(&GroupVersionKind::gvk(
                "admissionregistration.k8s.io",
                "v1",
                kind,
            ));
            resource.plural = if kind == "ValidatingAdmissionPolicy" {
                "validatingadmissionpolicies"
            } else {
                "validatingadmissionpolicybindings"
            }
            .into();
            let api: Api<DynamicObject> = Api::all_with(self.client.clone(), &resource);
            let current = api.get("openshell-istio-ambient-resources").await?;
            ensure!(
                current.data["spec"] == expected["spec"],
                "admission protection spec drift"
            );
            if kind == "ValidatingAdmissionPolicy" {
                let generation = current
                    .metadata
                    .generation
                    .context("protection generation absent")?;
                ensure!(
                    current.data["status"]["observedGeneration"].as_i64() == Some(generation),
                    "admission protection has not been observed"
                );
                ensure!(
                    current.data["status"]["typeChecking"]["expressionWarnings"]
                        .as_array()
                        .is_none_or(Vec::is_empty),
                    "admission protection type checking failed"
                );
            }
        }
        Ok(())
    }
}

// Plan the full set before changing transport permissions. Shared guard failures
// remain global; a pair awaiting ztunnel enrollment receives no allowance.
pub(crate) fn desired_allowances(
    config: &Config,
    identities: &BTreeMap<String, String>,
    pods: &[Pod],
    tunnel: &Pod,
    dump: &Value,
) -> Result<Vec<Value>> {
    let ns = &config.namespace;
    let principal = config.principal();
    ensure!(
        policy::shared_guards_loaded(dump, ns, &principal),
        "ztunnel has not loaded exact shared guards"
    );
    let mut desired = Vec::new();
    for workload in pods.iter().filter(|p| {
        p.labels().get(policy::ROLE).map(String::as_str) == Some("workload")
            && p.metadata.deletion_timestamp.is_none()
    }) {
        let Some(pair) = workload.labels().get(policy::PAIR) else {
            continue;
        };
        let Some(owner_uid) = identities.get(pair) else {
            continue;
        };
        if workload
            .annotations()
            .get(policy::MANAGED)
            .map(String::as_str)
            != Some("true")
        {
            continue;
        }
        let supervisors: Vec<_> = pods
            .iter()
            .filter(|p| {
                p.labels().get(policy::PAIR) == Some(pair)
                    && p.labels().get(policy::ROLE).map(String::as_str) == Some("supervisor")
                    && p.metadata.deletion_timestamp.is_none()
            })
            .collect();
        if supervisors.is_empty() {
            continue;
        }
        ensure!(
            supervisors.len() == 1,
            "ambiguous dedicated supervisor pair"
        );
        let supervisor = supervisors[0];
        if workload
            .status
            .as_ref()
            .and_then(|s| s.pod_ip.as_ref())
            .is_none()
            || supervisor
                .status
                .as_ref()
                .and_then(|s| s.pod_ip.as_ref())
                .is_none()
        {
            continue;
        }
        for p in [workload, supervisor] {
            ensure!(
                p.owner_references()
                    .iter()
                    .any(|o| &o.uid == owner_uid && o.kind == "Sandbox"),
                "pair owner mismatch"
            );
            ensure!(
                p.spec
                    .as_ref()
                    .and_then(|s| s.service_account_name.as_deref())
                    == Some(&config.sandbox_account),
                "unexpected sandbox ServiceAccount"
            );
            ensure!(
                p.spec.as_ref().and_then(|s| s.node_name.as_ref())
                    == tunnel.spec.as_ref().and_then(|s| s.node_name.as_ref()),
                "pair is not on the observed ztunnel node"
            );
        }
        ensure!(
            workload.annotations().get(policy::DNS).map(String::as_str) == Some("false"),
            "workload DNS capture is enabled"
        );
        // Pending enrollment affects only this pair. Stale allowances for
        // this pair are removed by reconciliation's desired-name cleanup.
        if !policy::guards_loaded(dump, ns, &principal, [workload, supervisor]) {
            continue;
        }
        desired.push(policy::allowance(workload, ns)?);
    }
    Ok(desired)
}

struct AbortForward(kube::api::Portforwarder);
impl Drop for AbortForward {
    fn drop(&mut self) {
        self.0.abort();
    }
}

async fn config_dump(pods: &Api<Pod>, name: &str) -> Result<Value> {
    let mut forward = AbortForward(pods.portforward(name, &[15000]).await?);
    let mut stream = forward
        .0
        .take_stream(15000)
        .context("ztunnel admin stream absent")?;
    stream
        .write_all(b"GET /config_dump HTTP/1.0\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        .await?;
    let mut response = Vec::new();
    stream
        .take(16 * 1024 * 1024 + 1)
        .read_to_end(&mut response)
        .await?;
    ensure!(
        response.len() <= 16 * 1024 * 1024,
        "ztunnel dump exceeds size limit"
    );
    let split = response
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .context("invalid admin response")?;
    let header = std::str::from_utf8(&response[..split])?;
    ensure!(
        header.lines().next().is_some_and(|s| s.ends_with("200 OK")),
        "ztunnel admin request failed"
    );
    if header
        .to_ascii_lowercase()
        .contains("transfer-encoding: chunked")
    {
        bail!("unsupported chunked admin response");
    }
    Ok(serde_json::from_slice(&response[split + 4..])?)
}
