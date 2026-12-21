// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

//! Durable creation intents for compute-driver warm pools. These are capacity
//! plans, not a second authority for Sandbox claims or supervisor placement.

use openshell_core::SandboxSessionId;
use openshell_core::jwt::{CredentialEpoch, SessionRotation, SessionVerificationKey};
use serde::{Deserialize, Serialize};

/// Public trust only; no logical Sandbox credentials are minted for a spare.
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WarmRuntimeTrust {
    pub gateway_id: String,
    pub verification_keys: Vec<SessionVerificationKey>,
    pub auth_epoch: CredentialEpoch,
    pub session_rotation: SessionRotation,
}

/// One physical identity selected before any provisioning request is sent.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WarmPoolEntry {
    pub session_id: SandboxSessionId,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub namespace: Option<String>,
    pub created_at_ms: i64,
    pub last_attempt_at_ms: Option<i64>,
    pub last_ready_at_ms: Option<i64>,
    /// First observed physical journal UID; never adopt a replacement CR.
    pub resource_uid: Option<String>,
    /// Persisted before retirement. Never changed back to false.
    pub retiring: bool,
    /// Epoch used by this preparation, retained after its physical CR is gone.
    #[serde(default)]
    pub auth_epoch: Option<CredentialEpoch>,
}

/// Bounded pool journal, written only by the reconciler lease holder.
///
/// Claims on every replica act on the same physical identities.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(from = "StoredWarmPoolState", into = "StoredWarmPoolState")]
pub struct WarmPoolState {
    /// Effective runtime preparation and public trust digest. A different
    /// digest retires every unclaimed entry.
    pub fingerprint: String,
    /// The template is gone. Never cleared; the journal is deleted once empty.
    pub draining: bool,
    pub entries: Vec<WarmPoolEntry>,
}

/// Stored shape that v0.1.12 and v0.1.13 gateways can still parse: they reject
/// unknown fields and require `revision`. Active pools store the highest
/// revision those gateways accept, without their `policy`, so they never adopt
/// the pool and only finish cleanup; draining pools store the drain marker and
/// zero-target policy those gateways require to delete the journal.
///
/// Remove this shim, storing `WarmPoolState` directly, once v0.1.13 is outside
/// the supported rollback window.
#[derive(Serialize, Deserialize)]
struct StoredWarmPoolState {
    revision: u64,
    fingerprint: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    policy: Option<StoredWarmPoolPolicy>,
    entries: Vec<WarmPoolEntry>,
}

#[derive(Serialize, Deserialize)]
struct StoredWarmPoolPolicy {
    target_size: u32,
    max_size: u32,
    max_age_secs: u64,
    preparation_timeout_secs: u64,
}

const STORED_ACTIVE_REVISION: u64 = u64::MAX - 1;
const STORED_DRAINING_REVISION: u64 = u64::MAX;
const STORED_DRAINING_POLICY: StoredWarmPoolPolicy = StoredWarmPoolPolicy {
    target_size: 0,
    max_size: 1,
    max_age_secs: 3600,
    preparation_timeout_secs: 300,
};

impl From<StoredWarmPoolState> for WarmPoolState {
    fn from(stored: StoredWarmPoolState) -> Self {
        Self {
            fingerprint: stored.fingerprint,
            draining: stored.revision == STORED_DRAINING_REVISION,
            entries: stored.entries,
        }
    }
}

impl From<WarmPoolState> for StoredWarmPoolState {
    fn from(state: WarmPoolState) -> Self {
        Self {
            revision: if state.draining {
                STORED_DRAINING_REVISION
            } else {
                STORED_ACTIVE_REVISION
            },
            fingerprint: state.fingerprint,
            policy: state.draining.then_some(STORED_DRAINING_POLICY),
            entries: state.entries,
        }
    }
}

/// Warm-pool metric names. Compute drivers record them; the gateway describes
/// them. Labels are the bounded values below, never a pool or sandbox id.
pub mod metrics {
    pub const CLAIMS_TOTAL: &str = "openshell_warm_pool_claims_total";
    pub const CLAIM_DURATION_SECONDS: &str = "openshell_warm_pool_claim_duration_seconds";
    pub const OBSERVATION_INCOMPLETE: &str = "openshell_warm_pool_observation_incomplete";
    pub const SPARES: &str = "openshell_warm_pool_spares";
    pub const PAUSED_POOLS: &str = "openshell_warm_pool_paused_pools";
    pub const LABEL_OUTCOME: &str = "outcome";
    pub const LABEL_STATE: &str = "state";
    pub const OUTCOME_WARM: &str = "warm";
    pub const OUTCOME_COLD: &str = "cold";
    pub const OUTCOME_ERROR: &str = "error";
    pub const OUTCOMES: [&str; 3] = [OUTCOME_WARM, OUTCOME_COLD, OUTCOME_ERROR];
    pub const STATE_READY: &str = "ready";
    pub const STATE_PENDING: &str = "pending";
    pub const STATE_RETIRING: &str = "retiring";
    pub const STATES: [&str; 3] = [STATE_READY, STATE_PENDING, STATE_RETIRING];
}

#[derive(Clone, Debug)]
pub struct WarmPoolSnapshot {
    pub resource_version: u64,
    pub state: WarmPoolState,
}

#[derive(Clone, Debug)]
pub struct WarmPoolUpdate {
    pub workspace: String,
    pub pool_id: String,
    /// The deleted template has no remaining inventory, claims or retirement work.
    pub finish_drain: bool,
    /// None means create only, never overwrite an existing journal.
    pub expected_version: Option<u64>,
    pub state: WarmPoolState,
}

/// Current template intent, or a tombstone for a deleted template. The immutable
/// template ID is the pool identity; names can be deleted and recreated safely.
#[derive(Clone, Debug)]
pub struct WarmPoolTarget {
    pub pool_id: String,
    pub workspace: String,
    pub target: u32,
    pub spec: Option<openshell_core::proto::compute::v1::DriverSandboxSpec>,
}

/// This replica's hold on the gateway's reconciler lease.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Leadership {
    /// Another replica may hold the lease.
    #[default]
    Standby,
    /// A single-replica gateway always leads and keeps no lease record.
    Sole,
    /// The lease record is at this resource version.
    Lease(u64),
}

/// Leadership the gateway lease loop sets and warm-pool maintenance reads.
///
/// Passes run only while it is held, and the gateway commits a journal write
/// only if the lease record is still at the version it names.
#[derive(Clone, Debug, Default)]
pub struct ReconcilerLeadership(std::sync::Arc<std::sync::Mutex<Leadership>>);

impl ReconcilerLeadership {
    pub fn set(&self, leadership: Leadership) {
        *self
            .0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner) = leadership;
    }

    #[must_use]
    pub fn get(&self) -> Leadership {
        *self
            .0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }

    #[must_use]
    pub fn is_leader(&self) -> bool {
        self.get() != Leadership::Standby
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The journal shape v0.1.12 and v0.1.13 gateways deserialize.
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct V0113State {
        revision: u64,
        #[allow(dead_code)]
        fingerprint: String,
        #[serde(default)]
        policy: Option<serde_json::Value>,
        #[allow(dead_code)]
        entries: Vec<serde_json::Value>,
    }

    fn state(draining: bool) -> WarmPoolState {
        WarmPoolState {
            fingerprint: "a".repeat(64),
            draining,
            entries: Vec::new(),
        }
    }

    #[test]
    fn v0113_gateways_parse_new_journals_without_adopting_them() {
        for draining in [false, true] {
            let json = serde_json::to_string(&state(draining)).unwrap();
            let old: V0113State = serde_json::from_str(&json).unwrap();
            assert_eq!(old.revision == u64::MAX, draining);
            // v0.1.13 deletes a drained journal only with a zero-target policy.
            assert_eq!(
                old.policy.map(|policy| policy["target_size"].clone()),
                draining.then(|| serde_json::json!(0))
            );
            assert_eq!(
                serde_json::from_str::<WarmPoolState>(&json).unwrap(),
                state(draining)
            );
        }
    }

    #[test]
    fn v0113_journals_keep_their_drain_marker() {
        let policy = r#""policy":{"target_size":0,"max_size":2,"max_age_secs":3600,"preparation_timeout_secs":300}"#;
        let fingerprint = "a".repeat(64);
        for (revision, draining) in [(3, false), (u64::MAX, true)] {
            let json = format!(
                r#"{{"revision":{revision},"fingerprint":"{fingerprint}",{policy},"entries":[]}}"#
            );
            assert_eq!(
                serde_json::from_str::<WarmPoolState>(&json).unwrap(),
                state(draining)
            );
        }
    }
}
