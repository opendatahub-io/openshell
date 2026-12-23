// SPDX-License-Identifier: Apache-2.0

mod common;

use openshell_core::proto::{
    GetDraftPolicyRequest, GetDraftPolicyResponse, NetworkBinary, NetworkEndpoint,
    NetworkPolicyRule, PolicyChunk,
};
use openshell_server::test_support::grpc::open_shell_server::{OpenShell, OpenShellServer};
use tokio::net::TcpListener;
use tokio_stream::wrappers::TcpListenerStream;
use tonic::{Request, Response, Status, transport::Server};

struct RuleGateway;

#[tonic::async_trait]
impl OpenShell for RuleGateway {
    async fn get_draft_policy(
        &self,
        _: Request<GetDraftPolicyRequest>,
    ) -> Result<Response<GetDraftPolicyResponse>, Status> {
        Ok(Response::new(GetDraftPolicyResponse {
            draft_version: 1,
            chunks: vec![PolicyChunk {
                id: "chunk-1".into(),
                status: "pending".into(),
                rule_name: "docs\tlookup".into(),
                binary: "/bin/docs\rtool".into(),
                confidence: 0.75,
                rationale: "Fetch \"café\"\r\nfrom C:\\docs".into(),
                security_notes: "note\u{1b}".into(),
                validation_result: "first\u{85}second\u{2069}".into(),
                application_error: "item\u{2028}two".into(),
                candidate_effective_policy_hash: "0123456789abcdef".into(),
                proposed_rule: Some(NetworkPolicyRule {
                    endpoints: vec![NetworkEndpoint {
                        host: "docs\u{2029}.example.test".into(),
                        port: 443,
                        ..Default::default()
                    }],
                    binaries: vec![NetworkBinary {
                        path: "/bin/café\nlookup".into(),
                    }],
                    ..Default::default()
                }),
                ..Default::default()
            }],
            ..Default::default()
        }))
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn rule_get_keeps_review_fields_on_one_line() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let server = tokio::spawn(
        Server::builder()
            .add_service(OpenShellServer::new(RuleGateway))
            .serve_with_incoming(TcpListenerStream::new(listener)),
    );

    let output = common::run_isolated(&[
        "--gateway",
        "test",
        "--gateway-endpoint",
        &endpoint,
        "--color",
        "never",
        "rule",
        "get",
        "dev",
    ]);
    server.abort();
    assert_eq!(output.code, 0, "{:?}", output.combined);
    let lines: Vec<_> = output.stdout.lines().collect();
    for field in [
        "  Chunk: chunk-1",
        "  Status: pending",
        "  Rule: docs\\tlookup",
        "  Binary: /bin/docs\\rtool",
        "  Confidence: 75%",
        "  Rationale: Fetch \"café\"\\r\\nfrom C:\\docs",
        "  Security: note\\u{1b}",
        "  Prover: first\\u{85}second\\u{2069}",
        "  Application: item\\u{2028}two",
        "  Candidate: 0123456789ab",
        "  Binaries: /bin/café\\nlookup",
    ] {
        assert!(lines.contains(&field), "missing {field:?} in {lines:?}");
    }
    assert!(
        lines
            .iter()
            .any(|line| line.starts_with(r"  Endpoints: docs\u{2029}.example.test"))
    );
}
