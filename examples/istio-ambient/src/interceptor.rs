// SPDX-License-Identifier: Apache-2.0

use crate::{
    State,
    auth::{AUDIENCE, Auth},
    policy,
};
use openshell_core::{
    extension_protocol::{self, ExtensionFamily},
    proto::gateway_interceptor::v1::{
        DescribeRequest, GatewayInterceptorPhase as Phase, InterceptorBinding,
        InterceptorEvaluation, InterceptorManifest, InterceptorResult, InterceptorSelector,
        JsonPatch, ProviderProfileSnapshot, ProviderProfileSnapshotRequest,
        gateway_interceptor_server::GatewayInterceptor, interceptor_evaluation,
    },
};
use prost_types::{Struct, Value as ProtoValue, value::Kind};
use serde_json::{Value, json};
use std::{
    sync::{Arc, RwLock},
    time::Duration,
};
use tonic::{Request, Response, Status};

pub struct Interceptor {
    pub auth: Auth,
    pub state: Arc<RwLock<State>>,
    pub wake: Arc<tokio::sync::Notify>,
}

pub fn manifest() -> InterceptorManifest {
    let mut bindings = vec![];
    for (service, methods, phases, failure) in [
        (
            "openshell.v1.OpenShell",
            vec!["CreateSandbox"],
            vec![Phase::ModifyOperation, Phase::Validate],
            "fail_closed",
        ),
        (
            "openshell.v1.OpenShell",
            vec!["StartSandbox", "ResumeSandbox"],
            vec![Phase::Validate],
            "fail_closed",
        ),
        (
            "openshell.v1.SandboxUpdates",
            vec!["UpdateSandbox"],
            vec![Phase::Validate],
            "fail_closed",
        ),
        (
            "openshell.v1.OpenShell",
            vec!["StopSandbox", "SuspendSandbox", "DeleteSandbox"],
            vec![Phase::PostCommit],
            "fail_open",
        ),
    ] {
        for method in methods {
            bindings.push(InterceptorBinding {
                id: format!("ambient-{method}"),
                selector: Some(InterceptorSelector {
                    rpc: format!("{service}/{method}"),
                    ..Default::default()
                }),
                phases: phases.iter().map(|p| *p as i32).collect(),
                failure_policy: failure.into(),
            });
        }
    }
    InterceptorManifest {
        name: "istio-ambient".into(),
        bindings,
        expected_audience: AUDIENCE.into(),
        extension: Some(extension_protocol::extension_metadata(
            ExtensionFamily::GatewayInterceptor,
            "example/istio-ambient",
            env!("CARGO_PKG_VERSION"),
            [],
        )),
        ..Default::default()
    }
}

pub fn evaluate(e: &InterceptorEvaluation, state: &State) -> InterceptorResult {
    let result = |allowed, reason: &str, patches| InterceptorResult {
        allowed,
        reason: reason.into(),
        status_code: if allowed {
            String::new()
        } else {
            "FAILED_PRECONDITION".into()
        },
        patches,
        ..Default::default()
    };
    let (operation, modify) = match e.phase.as_ref() {
        Some(interceptor_evaluation::Phase::PostCommit(_)) => return result(true, "", vec![]),
        Some(interceptor_evaluation::Phase::ModifyOperation(p)) => {
            (from_struct(p.proposed_operation.as_ref()), true)
        }
        Some(interceptor_evaluation::Phase::Validate(p)) => {
            (from_struct(p.proposed_operation.as_ref()), false)
        }
        None => return result(false, "missing phase", vec![]),
    };
    if state
        .checked
        .is_none_or(|t| t.elapsed() >= Duration::from_secs(5))
    {
        return result(
            false,
            "ambient controller or mesh guards are not ready",
            vec![],
        );
    }
    if operation["workspaceScope"]["workspace"] != "default" {
        return result(false, "example supports only the default workspace", vec![]);
    }
    if e.method == "CreateSandbox" && e.service == "openshell.v1.OpenShell" {
        if operation["workloadTemplate"]
            .as_str()
            .is_some_and(|s| !s.is_empty())
        {
            return result(
                false,
                "example requires inline workload settings; named templates are not supported",
                vec![],
            );
        }
        if operation["spec"]["template"]["labels"]["istio.io/dataplane-mode"]
            .as_str()
            .is_some_and(|s| s != "ambient")
        {
            return result(false, "ambient enrollment cannot be overridden", vec![]);
        }
        if modify {
            return result(true, "", dns_patches(&operation));
        }
        let annotations = &operation["spec"]["template"]["annotations"];
        return result(
            annotations[policy::DNS] == "false" && annotations[policy::MANAGED] == "true",
            "ambient Pod settings required",
            vec![],
        );
    }
    if ["StartSandbox", "ResumeSandbox", "UpdateSandbox"].contains(&e.method.as_str()) {
        let name = operation["name"].as_str().unwrap_or("");
        return result(
            state.names.contains(name),
            "sandbox was not created under this example",
            vec![],
        );
    }
    result(false, "unexpected interceptor binding", vec![])
}

fn dns_patches(operation: &Value) -> Vec<JsonPatch> {
    let annotations = json!({policy::DNS:"false",policy::MANAGED:"true"});
    let mut patches = vec![];
    let add = |path: &str, value| JsonPatch {
        op: "add".into(),
        path: path.into(),
        value: Some(to_proto(value)),
        ..Default::default()
    };
    if operation.get("spec").is_none() {
        return vec![add(
            "/spec",
            json!({"template":{"annotations":annotations}}),
        )];
    }
    if operation["spec"].get("template").is_none() {
        return vec![add("/spec/template", json!({"annotations":annotations}))];
    }
    if operation["spec"]["template"].get("annotations").is_none() {
        return vec![add("/spec/template/annotations", annotations)];
    }
    for (key, value) in annotations.as_object().unwrap() {
        let path = format!(
            "/spec/template/annotations/{}",
            key.replace('~', "~0").replace('/', "~1")
        );
        patches.push(add(&path, value.clone()));
    }
    patches
}

#[tonic::async_trait]
impl GatewayInterceptor for Interceptor {
    async fn describe(
        &self,
        request: Request<DescribeRequest>,
    ) -> Result<Response<InterceptorManifest>, Status> {
        self.auth.check(&request)?;
        let manifest = manifest();
        extension_protocol::validate_gateway_metadata(
            ExtensionFamily::GatewayInterceptor,
            "istio-ambient",
            manifest.extension.as_ref(),
            request.into_inner().gateway,
        )
        .map_err(|e| Status::failed_precondition(e.to_string()))?;
        Ok(Response::new(manifest))
    }
    async fn evaluate(
        &self,
        request: Request<InterceptorEvaluation>,
    ) -> Result<Response<InterceptorResult>, Status> {
        self.auth.check(&request)?;
        let e = request.into_inner();
        let result = evaluate(&e, &self.state.read().unwrap());
        self.wake.notify_one();
        eprintln!(
            "intercept {} {} allowed={}",
            e.service, e.method, result.allowed
        );
        Ok(Response::new(result))
    }
    async fn snapshot_provider_profiles(
        &self,
        request: Request<ProviderProfileSnapshotRequest>,
    ) -> Result<Response<ProviderProfileSnapshot>, Status> {
        self.auth.check(&request)?;
        Err(Status::unimplemented(
            "example does not vend provider profiles",
        ))
    }
}

pub(crate) fn from_struct(value: Option<&Struct>) -> Value {
    fn field(v: &ProtoValue) -> Value {
        match &v.kind {
            Some(Kind::StructValue(s)) => from_struct(Some(s)),
            Some(Kind::ListValue(l)) => Value::Array(l.values.iter().map(field).collect()),
            Some(Kind::StringValue(s)) => json!(s),
            Some(Kind::BoolValue(b)) => json!(b),
            Some(Kind::NumberValue(n)) => json!(n),
            _ => Value::Null,
        }
    }
    value.map_or(json!({}), |s| {
        Value::Object(
            s.fields
                .iter()
                .map(|(k, v)| (k.clone(), field(v)))
                .collect(),
        )
    })
}
pub(crate) fn to_proto(value: Value) -> ProtoValue {
    ProtoValue {
        kind: Some(match value {
            Value::Null => Kind::NullValue(0),
            Value::Bool(b) => Kind::BoolValue(b),
            Value::Number(n) => Kind::NumberValue(n.as_f64().unwrap()),
            Value::String(s) => Kind::StringValue(s),
            Value::Array(a) => Kind::ListValue(prost_types::ListValue {
                values: a.into_iter().map(to_proto).collect(),
            }),
            Value::Object(o) => Kind::StructValue(Struct {
                fields: o.into_iter().map(|(k, v)| (k, to_proto(v))).collect(),
            }),
        }),
    }
}
