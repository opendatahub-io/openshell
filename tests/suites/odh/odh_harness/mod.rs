// SPDX-License-Identifier: Apache-2.0

//! OpenShift helpers and the downstream workload image.

pub mod oc;
pub mod sandbox;
pub mod scc;
pub mod selinux;

pub const WORKLOAD_IMAGE: &str = "ghcr.io/astral-sh/uv:0.12.17-python3.12-trixie-slim@sha256:9a59bb7206905ccaae4f7dab222fbac47c125a21e5fc16f43f427cd6c940ade3";

/// Resolve the namespace where sandbox pods are deployed.
pub fn sandbox_namespace() -> String {
    std::env::var("SANDBOX_NAMESPACE")
        .or_else(|_| std::env::var("NAMESPACE"))
        .unwrap_or_else(|_| "openshell".to_string())
}
