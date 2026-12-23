// SPDX-License-Identifier: Apache-2.0

use crate::{
    State,
    auth::{AUDIENCE, Auth},
    interceptor, policy,
};
use jsonwebtoken::{Algorithm, EncodingKey, Header};
use k8s_openapi::api::core::v1::Pod;
use openshell_core::proto::gateway_interceptor::v1::{
    InterceptorEvaluation, ModifyOperationEvaluation, PostCommitEvaluation, ValidateEvaluation,
    interceptor_evaluation,
};
use openshell_extension_core::{EXTENSION_JWT_TYP, ExtensionCallerKind, ExtensionJwtClaims};
use prost_types::value::Kind;
use serde_json::{Value, json};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

#[test]
fn deployment_projects_only_the_gateway_public_key() {
    let deployment: Value = include_str!("../deploy/controller.yaml")
        .split("\n---\n")
        .map(|document| serde_yml::from_str::<Value>(document).unwrap())
        .find(|document| document["kind"] == "Deployment")
        .unwrap();
    let public = deployment["spec"]["template"]["spec"]["volumes"]
        .as_array()
        .unwrap()
        .iter()
        .find(|volume| volume["name"] == "gateway-public")
        .unwrap();
    // The signing Secret also holds a private key. Never expose it to this Pod.
    assert_eq!(
        public["secret"]["items"],
        json!([{"key":"public.pem","path":"public.pem"}])
    );
}

#[test]
fn gateway_projects_only_the_interceptor_ca() {
    let values: Value = serde_yml::from_str(include_str!("../deploy/values.yaml")).unwrap();
    let ca = values["server"]["extraVolumes"]
        .as_array()
        .unwrap()
        .iter()
        .find(|volume| volume["name"] == "istio-ambient-ca")
        .unwrap();
    // Reusing a TLS Secret must not expose the interceptor's private key.
    assert_eq!(
        ca["secret"]["items"],
        json!([{"key":"ca.crt","path":"ca.crt"}])
    );
}

fn evaluation(method: &str, operation: Value, modify: bool) -> InterceptorEvaluation {
    let Kind::StructValue(operation) = interceptor::to_proto(operation).kind.unwrap() else {
        panic!()
    };
    InterceptorEvaluation {
        service: "openshell.v1.OpenShell".into(),
        method: method.into(),
        phase: Some(if modify {
            interceptor_evaluation::Phase::ModifyOperation(ModifyOperationEvaluation {
                proposed_operation: Some(operation),
            })
        } else {
            interceptor_evaluation::Phase::Validate(ValidateEvaluation {
                proposed_operation: Some(operation),
                current_state: None,
            })
        }),
        ..Default::default()
    }
}
fn ready() -> State {
    State {
        checked: Some(Instant::now()),
        names: ["governed".into()].into(),
    }
}

#[test]
fn creation_patches_enforce_dns_without_replacing_other_settings() {
    for spec in [
        json!({}),
        json!({"template":{}}),
        json!({"template":{"annotations":{policy::DNS:"true","team.example.com/name":"retained"}}}),
    ] {
        let mut operation =
            json!({"workspaceScope":{"workspace":"default"},"name":"new","spec":spec});
        operation["spec"]["command"] = json!(["sleep", "infinity"]);
        operation["spec"]["policy"] = json!({"version":1});
        let reply = interceptor::evaluate(
            &evaluation("CreateSandbox", operation.clone(), true),
            &ready(),
        );
        assert!(reply.allowed);
        let patches: Vec<_> = reply
            .patches
            .into_iter()
            .map(|p| {
                let value = match p.value.unwrap().kind.unwrap() {
                    Kind::StructValue(s) => interceptor::from_struct(Some(&s)),
                    Kind::StringValue(s) => json!(s),
                    _ => panic!(),
                };
                json!({"op":p.op,"path":p.path,"value":value})
            })
            .collect();
        let patch: json_patch::Patch = serde_json::from_value(json!(patches)).unwrap();
        json_patch::patch(&mut operation, &patch).unwrap();
        assert_eq!(
            operation["spec"]["template"]["annotations"][policy::DNS],
            "false"
        );
        assert_eq!(
            operation["spec"]["template"]["annotations"][policy::MANAGED],
            "true"
        );
        assert_eq!(operation["spec"]["command"], json!(["sleep", "infinity"]));
        assert_eq!(operation["spec"]["policy"], json!({"version":1}));
        assert!(
            interceptor::evaluate(&evaluation("CreateSandbox", operation, false), &ready()).allowed
        );
    }
}

#[test]
fn activation_fails_closed_but_cleanup_remains_observable() {
    let op = json!({"workspaceScope":{"workspace":"default"},"name":"governed"});
    let e = evaluation("StartSandbox", op.clone(), false);
    assert!(interceptor::evaluate(&e, &ready()).allowed);
    assert!(!interceptor::evaluate(&e, &State::default()).allowed);
    let mut stale = ready();
    stale.checked = Some(Instant::now() - Duration::from_secs(6));
    assert!(!interceptor::evaluate(&e, &stale).allowed);
    assert!(
        !interceptor::evaluate(
            &evaluation(
                "StartSandbox",
                json!({"workspaceScope":{"workspace":"other"},"name":"governed"}),
                false
            ),
            &ready()
        )
        .allowed
    );
    assert!(
        !interceptor::evaluate(
            &evaluation(
                "StartSandbox",
                json!({"workspaceScope":{"workspace":"default"},"name":"unmanaged"}),
                false
            ),
            &ready()
        )
        .allowed
    );
    let cleanup = InterceptorEvaluation {
        method: "DeleteSandbox".into(),
        phase: Some(interceptor_evaluation::Phase::PostCommit(
            PostCommitEvaluation::default(),
        )),
        ..Default::default()
    };
    assert!(interceptor::evaluate(&cleanup, &State::default()).allowed);
    assert!(
        !interceptor::evaluate(
            &evaluation(
                "CreateSandbox",
                json!({"workspaceScope":{"workspace":"default"},"workloadTemplate":"named"}),
                true
            ),
            &ready()
        )
        .allowed
    );
}

#[test]
fn gateway_jwts_are_typed_scoped_expiring_and_reusable() {
    let pair = openshell_crypto::pki::generate_jwt_keypair().unwrap();
    let key = EncodingKey::from_ed_pem(pair.serialize_pem().unwrap().as_bytes()).unwrap();
    let verifier = Auth::new(pair.public_key_pem().as_bytes(), "test").unwrap();
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64;
    let claims = ExtensionJwtClaims {
        iss: "openshell-gateway:test".into(),
        sub: "openshell-gateway:test".into(),
        aud: AUDIENCE.into(),
        iat: now,
        exp: now + 60,
        jti: "reused".into(),
        caller_kind: ExtensionCallerKind::Gateway,
        sandbox_id: None,
    };
    let mut header = Header::new(Algorithm::EdDSA);
    header.typ = Some(EXTENSION_JWT_TYP.into());
    let check = |c: &ExtensionJwtClaims, h: &Header| {
        let token = openshell_crypto::jwt::encode(h, c, &key).unwrap();
        let mut request = tonic::Request::new(());
        request
            .metadata_mut()
            .insert("authorization", format!("Bearer {token}").parse().unwrap());
        verifier.check(&request).is_ok()
    };
    assert!(check(&claims, &header));
    assert!(check(&claims, &header));
    let mut bad = claims.clone();
    bad.aud = "other".into();
    assert!(!check(&bad, &header));
    bad = claims.clone();
    bad.iss = "openshell-gateway:other".into();
    assert!(!check(&bad, &header));
    bad = claims.clone();
    bad.caller_kind = ExtensionCallerKind::Supervisor;
    bad.sandbox_id = Some("id".into());
    assert!(!check(&bad, &header));
    bad = claims.clone();
    bad.exp = now - 1;
    bad.iat = now - 61;
    assert!(!check(&bad, &header));
    bad = claims.clone();
    bad.iat = now + 60;
    assert!(!check(&bad, &header));
    bad = claims.clone();
    bad.exp = now + 7200;
    assert!(!check(&bad, &header));
    header.typ = Some("JWT".into());
    assert!(!check(&claims, &header));
    assert!(verifier.check(&tonic::Request::new(())).is_err());
}

fn pod(name: &str, role: &str, ip: &str) -> Pod {
    serde_json::from_value(json!({"apiVersion":"v1","kind":"Pod","metadata":{"name":name,"namespace":"ns","uid":name,"labels":{policy::ROLE:role,policy::PAIR:"pair"}},"status":{"podIP":ip}})).unwrap()
}
fn dump() -> Value {
    json!({"policies":[
      {"namespace":"ns","name":policy::GUARD,"action":"Deny","scope":"WorkloadSelector","dryRun":false,"rules":[[[{"notDestinationPorts":[5500]}]],[[{"notPrincipals":[{"Exact":"principal"}]}]]]},
      {"namespace":"ns","name":policy::ALLOW,"action":"Allow","scope":"WorkloadSelector","dryRun":false,"rules":[[[{"destinationPorts":[5500]}],[{"principals":[{"Exact":"principal"}]}]]]},
      {"namespace":"istio-system","name":"strict","action":"Deny","dryRun":false,"rules":[[[{"notPrincipals":[{"Presence":[]}]}]]]}
    ],"workloads":[
      {"name":"workload","namespace":"ns","protocol":"HBONE","workloadIps":["10.0.0.1"]},
      {"name":"supervisor","namespace":"ns","protocol":"HBONE","workloadIps":["10.0.0.2"],"authorizationPolicies":["ns/istio-ambient-control-guard","ns/istio-ambient-control-allow","istio-system/strict"]}
    ]})
}
#[test]
fn loaded_policy_names_are_not_sufficient_to_open_a_tunnel() {
    let w = pod("workload", "workload", "10.0.0.1");
    let s = pod("supervisor", "supervisor", "10.0.0.2");
    let check = |d: &Value| policy::guards_loaded(d, "ns", "principal", [&w, &s]);
    assert!(check(&dump()));
    let mut d = dump();
    d["policies"][0]["dryRun"] = json!(true);
    assert!(!check(&d));
    d = dump();
    d["policies"][0]["rules"][0][0][0]["notDestinationPorts"] = json!([5500, 3128]);
    assert!(!check(&d));
    d = dump();
    d["workloads"][1]["authorizationPolicies"] = json!([]);
    assert!(!check(&d));
    d = dump();
    d["workloads"][0]["protocol"] = json!("TCP");
    assert!(!check(&d));
    d = dump();
    d["workloads"][1]["workloadIps"] = json!(["10.0.0.3"]);
    assert!(!check(&d));
    d = dump();
    d["policies"][2]["rules"] = json!([]);
    assert!(!check(&d));
}
#[test]
fn transport_is_pair_scoped_and_owned_by_the_concrete_workload_pod() {
    let p = policy::allowance(&pod("workload", "workload", "10.0.0.1"), "ns").unwrap();
    assert_eq!(
        p["spec"]["egress"][0]["to"][0]["podSelector"]["matchLabels"],
        json!({policy::PAIR:"pair",policy::ROLE:"supervisor"})
    );
    assert_eq!(
        p["spec"]["ingress"][0]["from"][0]["podSelector"]["matchLabels"],
        json!({policy::PAIR:"pair",policy::ROLE:"workload"})
    );
    assert_eq!(
        p["spec"]["egress"][0]["ports"],
        json!([{"protocol":"TCP","port":15008}])
    );
    assert_eq!(p["metadata"]["ownerReferences"][0]["uid"], "workload");
}

#[test]
fn pending_pair_does_not_revoke_healthy_pair_but_shared_guard_failure_does() {
    use clap::Parser;
    let config = crate::Config::parse_from(["test", "--namespace", "ns"]);
    let mut dump = dump();
    dump["policies"][0]["rules"][1][0][0]["notPrincipals"][0]["Exact"] = json!(config.principal());
    dump["policies"][1]["rules"][0][1][0]["principals"][0]["Exact"] = json!(config.principal());
    let mut pods = Vec::new();
    for (pair, prefix) in [("pair", ""), ("pending", "pending-")] {
        for (role, ip) in [("workload", "10.0.0.1"), ("supervisor", "10.0.0.2")] {
            let mut p = pod(&format!("{prefix}{role}"), role, ip);
            p.metadata
                .labels
                .as_mut()
                .unwrap()
                .insert(policy::PAIR.into(), pair.into());
            p.metadata.annotations = Some(
                [
                    (policy::MANAGED.into(), "true".into()),
                    (policy::DNS.into(), "false".into()),
                ]
                .into(),
            );
            p.metadata.owner_references = Some(vec![serde_json::from_value(json!({"apiVersion":"agents.x-k8s.io/v1beta1", "kind":"Sandbox", "name":pair, "uid":pair})).unwrap()]);
            p.spec = Some(serde_json::from_value(json!({"containers":[], "serviceAccountName":config.sandbox_account, "nodeName":"node"})).unwrap());
            pods.push(p);
        }
    }
    let tunnel: Pod =
        serde_json::from_value(json!({"spec":{"containers":[],"nodeName":"node"}})).unwrap();
    let identities = [
        ("pair".into(), "pair".into()),
        ("pending".into(), "pending".into()),
    ]
    .into();
    let plan =
        || crate::controller::desired_allowances(&config, &identities, &pods, &tunnel, &dump);
    let desired = plan().unwrap();
    assert_eq!(desired.len(), 1);
    assert_eq!(
        desired[0]["metadata"]["ownerReferences"][0]["uid"],
        "workload"
    );
    // Previously healthy pairs lose their allowance if their own attachment disappears.
    dump["workloads"][1]["authorizationPolicies"] = json!([]);
    assert!(
        crate::controller::desired_allowances(&config, &identities, &pods, &tunnel, &dump)
            .unwrap()
            .is_empty()
    );
    dump["policies"] = json!([]);
    assert!(
        crate::controller::desired_allowances(&config, &identities, &pods, &tunnel, &dump).is_err()
    );
}
