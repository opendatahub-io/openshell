// SPDX-License-Identifier: Apache-2.0

use k8s_openapi::api::core::v1::Pod;
use kube::ResourceExt;
use serde_json::{Value, json};

pub const OWNER: &str = "openshell-istio-ambient";
pub const MANAGED: &str = "istio-ambient.example.com/managed";
pub const DNS: &str = "ambient.istio.io/dns-capture";
pub const PAIR: &str = "openshell.ai/boundary-pair";
pub const ROLE: &str = "openshell.ai/boundary-role";
pub const GUARD: &str = "istio-ambient-control-guard";
pub const ALLOW: &str = "istio-ambient-control-allow";
pub const STRICT: &str = "istio-ambient-control-strict";

pub fn guards(ns: &str, principal: &str) -> Vec<Value> {
    let selector = json!({"matchLabels": {ROLE: "supervisor"}});
    [
        ("AuthorizationPolicy", GUARD, json!({"selector":selector,"action":"DENY","rules":[
            {"to":[{"operation":{"notPorts":["5500"]}}]},
            {"from":[{"source":{"notPrincipals":[principal]}}]}
        ]})),
        ("AuthorizationPolicy", ALLOW, json!({"selector":selector,"action":"ALLOW","rules":[{
            "from":[{"source":{"principals":[principal]}}],"to":[{"operation":{"ports":["5500"]}}]
        }]})),
        ("PeerAuthentication", STRICT, json!({"selector":selector,"mtls":{"mode":"STRICT"}})),
    ].into_iter().map(|(kind,name,spec)| json!({
        "apiVersion":"security.istio.io/v1","kind":kind,
        "metadata":{"name":name,"namespace":ns,"labels":{"app.kubernetes.io/managed-by":OWNER}},
        "spec":spec
    })).collect()
}

pub fn allowance(pod: &Pod, namespace: &str) -> anyhow::Result<Value> {
    let pair = pod
        .labels()
        .get(PAIR)
        .ok_or_else(|| anyhow::anyhow!("pair label absent"))?;
    let uid = pod.uid().ok_or_else(|| anyhow::anyhow!("Pod UID absent"))?;
    let peer = |role| json!({"podSelector":{"matchLabels":{PAIR:pair,ROLE:role}}});
    Ok(
        json!({"apiVersion":"networking.k8s.io/v1","kind":"NetworkPolicy",
        "metadata":{"name":format!("istio-ambient-{pair}"),"namespace":namespace,
            "labels":{"app.kubernetes.io/managed-by":OWNER},
            "ownerReferences":[{"apiVersion":"v1","kind":"Pod","name":pod.name_any(),"uid":uid,"controller":false,"blockOwnerDeletion":false}]},
        "spec":{"podSelector":{"matchLabels":{PAIR:pair}},"policyTypes":["Ingress","Egress"],
            "ingress":[{"from":[peer("workload")],"ports":[{"protocol":"TCP","port":15008}]}],
            "egress":[{"to":[peer("supervisor")],"ports":[{"protocol":"TCP","port":15008}]}]}}),
    )
}

pub fn guards_loaded(dump: &Value, namespace: &str, principal: &str, pods: [&Pod; 2]) -> bool {
    let Some(guards) = loaded_guard_references(dump, namespace, principal) else {
        return false;
    };
    let Some(workloads) = dump["workloads"].as_array() else {
        return false;
    };
    pods.into_iter().all(|pod| {
        let Some(ip) = pod.status.as_ref().and_then(|s| s.pod_ip.as_ref()) else {
            return false;
        };
        let Some(w) = workloads.iter().find(|w| {
            w["namespace"] == namespace
                && w["name"] == pod.name_any()
                && w["workloadIps"]
                    .as_array()
                    .is_some_and(|ips| ips.contains(&json!(ip)))
        }) else {
            return false;
        };
        if w["protocol"] != "HBONE" {
            return false;
        }
        pod.labels().get(ROLE).map(String::as_str) != Some("supervisor")
            || w["authorizationPolicies"]
                .as_array()
                .is_some_and(|attached| guards.iter().all(|guard| attached.contains(&json!(guard))))
    })
}

pub fn shared_guards_loaded(dump: &Value, namespace: &str, principal: &str) -> bool {
    loaded_guard_references(dump, namespace, principal).is_some()
}

fn loaded_guard_references(dump: &Value, namespace: &str, principal: &str) -> Option<[String; 3]> {
    let strict = json!([[[{"notPrincipals":[{"Presence":[]}]}]]]);
    let deny =
        json!([[[{"notDestinationPorts":[5500]}]],[[{"notPrincipals":[{"Exact":principal}]}]]]);
    let allow = json!([[[{"destinationPorts":[5500]}],[{"principals":[{"Exact":principal}]}]]]);
    let policies = dump["policies"].as_array()?;
    let matches = |ns: &str, name: &str, action: &str, rules: &Value| {
        policies.iter().any(|p| {
            p["namespace"] == ns
                && p["name"] == name
                && p["action"] == action
                && p["scope"] == "WorkloadSelector"
                && p["dryRun"] == false
                && &p["rules"] == rules
        })
    };
    if !matches(namespace, GUARD, "Deny", &deny) || !matches(namespace, ALLOW, "Allow", &allow) {
        return None;
    }
    let strict_policy = policies
        .iter()
        .find(|p| p["action"] == "Deny" && p["dryRun"] == false && p["rules"] == strict)?;
    let strict_ns = strict_policy["namespace"].as_str()?;
    let strict_name = strict_policy["name"].as_str()?;
    Some([
        format!("{namespace}/{GUARD}"),
        format!("{namespace}/{ALLOW}"),
        format!("{strict_ns}/{strict_name}"),
    ])
}
