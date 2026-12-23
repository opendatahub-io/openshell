// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use super::{
    ASSIGNMENT_OBJECT_TYPE, AssignmentPayload, AssignmentRecord, AtomicWrite, BTreeMap, BTreeSet,
    CLEANUP_PER_PASS, PersistenceError, RecordPhase, SandboxInstanceAssignment, SupervisorPool,
    TRANSITION_ATTEMPTS, assignment_object_id,
};
use openshell_supervisor_control::warm_pool::{
    Leadership, WarmPoolSnapshot, WarmPoolState, WarmPoolUpdate,
};

use crate::persistence::ObjectListQuery;
use openshell_core::ObjectWorkspace;
use openshell_core::proto::{Sandbox, SandboxWorkloadTemplate};
use openshell_supervisor_control::warm_pool::WarmPoolTarget;

pub(super) const OBJECT_TYPE: &str = "warm_pool_journal";
const MAX_JOURNAL_BYTES: usize = 128 * 1024;
const RETIREMENT_RETENTION_MS: i64 = 24 * 60 * 60 * 1000;

pub(super) fn identity(workspace: &str, pool: &str) -> Result<String, String> {
    if workspace.is_empty() || workspace.len() > 63 || pool.is_empty() || pool.len() > 63 {
        return Err("warm-pool journal requires bounded workspace and pool names".into());
    }
    serde_json::to_string(&(workspace, pool)).map_err(|e| e.to_string())
}

fn validate(state: &WarmPoolState) -> Result<(), String> {
    if state.fingerprint.len() != 64
        || state.entries.len() > 256
        || !state
            .fingerprint
            .bytes()
            .all(|byte| byte.is_ascii_hexdigit())
        || state.entries.iter().any(|entry| {
            entry.created_at_ms < 0
                || entry
                    .resource_uid
                    .as_ref()
                    .is_some_and(|uid| uid.is_empty() || uid.len() > 256)
        })
        || state
            .entries
            .iter()
            .map(|entry| entry.session_id)
            .collect::<BTreeSet<_>>()
            .len()
            != state.entries.len()
    {
        return Err("invalid warm-pool journal".into());
    }
    Ok(())
}

impl SupervisorPool {
    /// Admission and journal removal must contend in the same transaction.
    /// Otherwise a request paused after reading its entry could recreate a
    /// route whose retirement tombstone has already been collected.
    pub(super) async fn reserve_warm_assignment(
        &self,
        workspace: &str,
        pool_id: &str,
        epoch: u64,
        assignment: &SandboxInstanceAssignment,
        payload: &AssignmentPayload,
    ) -> crate::persistence::PersistenceResult<crate::persistence::WriteResult> {
        let invalid = PersistenceError::Config;
        let registration =
            openshell_supervisor_control::PreparedRuntimeRegistration::from_assignment(assignment)
                .map_err(|e| invalid(e.to_string()))?;
        let journal_id = identity(workspace, pool_id).map_err(invalid)?;
        for _ in 0..TRANSITION_ATTEMPTS {
            let journal = self
                .store
                .get(OBJECT_TYPE, &journal_id)
                .await?
                .ok_or_else(|| invalid("warm preparation has no pool journal".into()))?;
            let state = decode_journal(&journal)?;
            if journal.workspace != workspace
                || journal.name != pool_id
                || !state.entries.iter().any(|entry| {
                    entry.session_id == registration.runtime_descriptor.session_id
                        && !entry.retiring
                        && entry.auth_epoch.is_some_and(|auth| auth.get() == epoch)
                })
            {
                return Err(invalid(
                    "warm preparation has no live journal entry at its bootstrap epoch".into(),
                ));
            }
            let writes = [
                AtomicWrite::Create {
                    object_type: ASSIGNMENT_OBJECT_TYPE.into(),
                    id: assignment_object_id(&payload.route, &payload.writer),
                    name: payload.route.clone(),
                    workspace: String::new(),
                    payload: serde_json::to_vec(payload)
                        .map_err(|e| PersistenceError::Encode(e.to_string()))?,
                },
                AtomicWrite::Update {
                    object_type: OBJECT_TYPE.into(),
                    id: journal.id,
                    payload: journal.payload,
                    expected_version: journal.resource_version,
                },
            ];
            #[cfg(test)]
            {
                let gate = super::lock(&self.hooks.preparation_gate).take();
                if let Some((reached, resume)) = gate {
                    let _ = reached.send(());
                    let _ = resume.await;
                }
            }
            match self.store.write_atomically(&writes).await {
                Ok(mut results) => {
                    return results.remove(0).ok_or_else(|| {
                        invalid("warm reservation write returned no revision".into())
                    });
                }
                Err(error @ PersistenceError::Conflict { .. }) => {
                    // A competing preparation may have won. Let the caller
                    // validate it; only journal contention is retried here.
                    if self.assignment(&payload.route).await?.is_some() {
                        return Err(error);
                    }
                }
                Err(error) => return Err(error),
            }
        }
        Err(invalid(
            "warm-pool journal changed repeatedly during admission".into(),
        ))
    }

    pub(super) async fn collect_expired_retirements(&self, now: i64) {
        let cursor = super::lock(&self.retirement_cursor).clone();
        let rows = match self
            .store
            .expired_supervisor_retirements(
                now.saturating_sub(RETIREMENT_RETENTION_MS),
                cursor.as_ref(),
                u32::try_from(CLEANUP_PER_PASS).unwrap_or(u32::MAX),
            )
            .await
        {
            Ok(rows) => rows,
            Err(error) => {
                tracing::warn!(%error, "could not read expired warm runtime retirements");
                return;
            }
        };
        *super::lock(&self.retirement_cursor) = if rows.len() == CLEANUP_PER_PASS {
            rows.last().map(|row| (row.updated_at_ms, row.id.clone()))
        } else {
            None
        };
        let records = rows
            .iter()
            .filter_map(super::decode_assignment)
            .collect::<Vec<_>>();
        self.remove_retired_assignments(&records).await;
    }

    async fn journal_sessions(
        &self,
        scope: Option<(&str, &str)>,
    ) -> Result<BTreeSet<openshell_core::SandboxSessionId>, String> {
        if let Some((workspace, pool_id)) = scope {
            return Ok(self
                .warm_pool_state(workspace, pool_id)
                .await?
                .into_iter()
                .flat_map(|snapshot| snapshot.state.entries)
                .map(|entry| entry.session_id)
                .collect());
        }
        // An older fence that predated admission has no journal ID.
        let mut sessions = BTreeSet::new();
        for journal in self
            .list_all(OBJECT_TYPE)
            .await
            .map_err(|e| e.to_string())?
        {
            sessions.extend(
                decode_journal(&journal)
                    .map_err(|e| e.to_string())?
                    .entries
                    .into_iter()
                    .map(|entry| entry.session_id),
            );
        }
        Ok(sessions)
    }

    pub(super) async fn remove_retired_assignments(&self, records: &[AssignmentRecord]) {
        let mut journals = BTreeMap::new();
        for record in records
            .iter()
            .filter(|record| record.payload.phase == RecordPhase::Retired)
        {
            let Some(session) = retirement_session(record) else {
                continue;
            };
            let scope = record
                .payload
                .pool_id
                .as_deref()
                .map(|id| (record.payload.workspace.as_str(), id));
            let references = match journals.entry(scope) {
                std::collections::btree_map::Entry::Occupied(entry) => entry.into_mut(),
                std::collections::btree_map::Entry::Vacant(entry) => {
                    let sessions = self.journal_sessions(scope).await.inspect_err(|error| {
                        tracing::warn!(%error, "could not check warm-pool journals for retirement cleanup");
                    }).ok();
                    entry.insert(sessions)
                }
            };
            if references
                .as_ref()
                .is_none_or(|sessions| sessions.contains(&session))
            {
                continue;
            }
            match self
                .store
                .delete_if(
                    super::RETIREMENT_OBJECT_TYPE,
                    &assignment_object_id(&record.payload.route, &record.payload.writer),
                    record.resource_version,
                )
                .await
            {
                Ok(_) | Err(PersistenceError::Conflict { .. }) => {}
                Err(error) => {
                    tracing::warn!(route = %record.payload.route, %error, "could not collect retired warm runtime");
                }
            }
        }
    }

    pub(super) async fn warm_pool_targets(
        &self,
        sandbox_id: Option<&str>,
    ) -> Result<Vec<WarmPoolTarget>, String> {
        if let Some(sandbox_id) = sandbox_id {
            let sandbox = self
                .store
                .get_message::<Sandbox>(sandbox_id)
                .await
                .map_err(|e| e.to_string())?
                .ok_or("sandbox disappeared during pool lookup")?;
            let Some(id) = sandbox.metadata.as_ref().and_then(|m| {
                m.annotations
                    .get(crate::compute::WORKLOAD_TEMPLATE_ID_ANNOTATION)
            }) else {
                return Ok(Vec::new());
            };
            let template = self
                .store
                .get_message::<SandboxWorkloadTemplate>(id)
                .await
                .map_err(|e| e.to_string())?;
            if self
                .workspace_terminating(sandbox.object_workspace())
                .await?
            {
                return Ok(Vec::new());
            }
            return template
                .as_ref()
                .filter(|template| {
                    template.metadata.as_ref().is_some_and(|m| {
                        sandbox
                            .metadata
                            .as_ref()
                            .is_some_and(|s| s.workspace == m.workspace)
                    })
                })
                .map(template_target)
                .transpose()
                .map(|target| target.flatten().into_iter().collect());
        }
        let templates = self
            .store
            .collect_messages::<SandboxWorkloadTemplate>(ObjectListQuery::AllWorkspaces)
            .await
            .map_err(|e| e.to_string())?;
        let mut targets = templates
            .iter()
            .map(template_target)
            .collect::<Result<Vec<_>, _>>()?
            .into_iter()
            .flatten()
            .collect::<Vec<_>>();
        // Journals outlive templates so deletion and gateway restarts still drain
        // old capacity. Confirm apparent absences with a direct lookup: listings
        // can race a new template and must not retire its pool accidentally.
        for journal in self
            .list_all(OBJECT_TYPE)
            .await
            .map_err(|e| e.to_string())?
        {
            let Some(id) = journal.name.strip_prefix("tpl-") else {
                continue;
            };
            if targets
                .iter()
                .any(|t| (&t.pool_id, &t.workspace) == (&journal.name, &journal.workspace))
            {
                continue;
            }
            let template = self
                .store
                .get_message::<SandboxWorkloadTemplate>(id)
                .await
                .map_err(|e| e.to_string())?;
            if let Some(target) = template
                .as_ref()
                .map(template_target)
                .transpose()?
                .flatten()
            {
                targets.push(target);
            } else {
                targets.push(WarmPoolTarget {
                    pool_id: journal.name,
                    workspace: journal.workspace,
                    target: 0,
                    spec: None,
                });
            }
        }
        let mut terminating = BTreeMap::new();
        for target in &mut targets {
            let stopped = if let Some(value) = terminating.get(&target.workspace) {
                *value
            } else {
                let stopped = self.workspace_terminating(&target.workspace).await?;
                terminating.insert(target.workspace.clone(), stopped);
                stopped
            };
            if stopped {
                target.spec = None;
                target.target = 0;
            }
        }
        Ok(targets)
    }

    async fn workspace_terminating(&self, name: &str) -> Result<bool, String> {
        Ok(self
            .store
            .get_message_by_name::<openshell_core::proto::Workspace>("", name)
            .await
            .map_err(|e| e.to_string())?
            .and_then(|workspace| workspace.metadata)
            .is_some_and(|metadata| metadata.deletion_time.is_some()))
    }

    pub(super) async fn warm_pool_state(
        &self,
        workspace: &str,
        pool_id: &str,
    ) -> Result<Option<WarmPoolSnapshot>, String> {
        let id = identity(workspace, pool_id)?;
        let row = self
            .store
            .get(OBJECT_TYPE, &id)
            .await
            .map_err(|e| e.to_string())?;
        row.map(|row| {
            if row.payload.len() > MAX_JOURNAL_BYTES {
                return Err("warm-pool journal exceeds its size limit".into());
            }
            let state: WarmPoolState = serde_json::from_slice(&row.payload)
                .map_err(|_| "invalid warm-pool journal".to_string())?;
            validate(&state)?;
            if row.workspace != workspace || row.name != pool_id {
                return Err("warm-pool journal scope changed".into());
            }
            Ok(WarmPoolSnapshot {
                resource_version: row.resource_version,
                state,
            })
        })
        .transpose()
    }

    /// Commits only while `leadership` still holds: a lease record that moved
    /// since rejects the write in the same transaction.
    pub(super) async fn update_warm_pool(
        &self,
        mut update: WarmPoolUpdate,
        leadership: Leadership,
    ) -> Result<bool, String> {
        let mut writes = match leadership {
            Leadership::Standby => return Ok(false),
            Leadership::Sole => Vec::new(),
            Leadership::Lease(version) => vec![crate::compute::lease::held_at(version)],
        };
        let id = identity(&update.workspace, &update.pool_id)?;
        validate(&update.state)?;
        if let Some(id) = update.pool_id.strip_prefix("tpl-") {
            let template = self
                .store
                .get_message::<SandboxWorkloadTemplate>(id)
                .await
                .map_err(|e| e.to_string())?;
            let target = template
                .as_ref()
                .map(template_target)
                .transpose()?
                .flatten();
            let active = target
                .as_ref()
                .is_some_and(|t| t.workspace == update.workspace)
                && !self.workspace_terminating(&update.workspace).await?;
            if active == update.state.draining {
                return Err("template changed during pool reconciliation".into());
            }
        }
        let current = self
            .warm_pool_state(&update.workspace, &update.pool_id)
            .await?;
        if current.as_ref().map(|snapshot| snapshot.resource_version) != update.expected_version {
            return Ok(false);
        }
        // Activation irreversibly transfers this physical session out of spare
        // capacity. Its CR may already be gone; retain pending reservations until
        // activation, and require the original scope and epoch before detaching.
        let mut claimed = BTreeSet::new();
        for entry in &update.state.entries {
            if let Some(record) = self
                .assignment(&format!("rt-{}", entry.session_id))
                .await
                .map_err(|e| e.to_string())?
                && !record.payload.prepared
                && !record.payload.sandbox_id.is_empty()
                && record.payload.workspace == update.workspace
                && record.payload.pool_id.as_deref() == Some(update.pool_id.as_str())
                && record.payload.generation == entry.session_id.to_string()
                && entry
                    .auth_epoch
                    .is_some_and(|epoch| epoch.get() == record.payload.prepared_epoch)
            {
                claimed.insert(entry.session_id);
            }
        }
        update
            .state
            .entries
            .retain(|entry| !claimed.contains(&entry.session_id));
        if update.finish_drain {
            let version = update
                .expected_version
                .ok_or("missing journal for drain completion")?;
            if !update.pool_id.starts_with("tpl-")
                || !update.state.draining
                || !update.state.entries.is_empty()
            {
                return Err("cannot remove a live warm-pool journal".into());
            }
            writes.push(AtomicWrite::Delete {
                object_type: OBJECT_TYPE.into(),
                id,
                expected_version: version,
            });
            return self.commit_journal(&writes).await;
        }
        if current.is_none() && update.state.draining {
            // A delayed target lookup cannot recreate a completed drain.
            return Ok(false);
        }
        if let Some(current) = current
            && ((current.state.draining && !update.state.draining)
                || current.state.entries.iter().any(|old| {
                    update.state.entries.iter().any(|new| {
                        new.session_id == old.session_id
                            && ((old.retiring && !new.retiring)
                                || (old.namespace.is_some() && old.namespace != new.namespace)
                                || (old.auth_epoch.is_some() && old.auth_epoch != new.auth_epoch))
                    })
                }))
        {
            return Err("warm-pool update would revive a drained pool or retired identity".into());
        }
        let payload = serde_json::to_vec(&update.state).map_err(|e| e.to_string())?;
        if payload.len() > MAX_JOURNAL_BYTES {
            return Err("warm-pool journal exceeds its size limit".into());
        }
        writes.push(match update.expected_version {
            None => AtomicWrite::Create {
                object_type: OBJECT_TYPE.into(),
                id,
                name: update.pool_id,
                workspace: update.workspace,
                payload,
            },
            Some(expected_version) => AtomicWrite::Update {
                object_type: OBJECT_TYPE.into(),
                id,
                payload,
                expected_version,
            },
        });
        self.commit_journal(&writes).await
    }

    async fn commit_journal(&self, writes: &[AtomicWrite]) -> Result<bool, String> {
        match self.store.write_atomically(writes).await {
            Ok(_) => Ok(true),
            Err(PersistenceError::Conflict { .. } | PersistenceError::UniqueViolation { .. }) => {
                Ok(false)
            }
            Err(error) => Err(error.to_string()),
        }
    }
}

fn retirement_session(record: &AssignmentRecord) -> Option<openshell_core::SandboxSessionId> {
    record.payload.prepared_session.or_else(|| {
        record
            .payload
            .route
            .strip_prefix("rt-")
            .and_then(|session| session.parse().ok())
    })
}

fn decode_journal(
    row: &crate::persistence::ObjectRecord,
) -> Result<WarmPoolState, PersistenceError> {
    if row.payload.len() > MAX_JOURNAL_BYTES {
        return Err(PersistenceError::Decode(
            "warm-pool journal exceeds its size limit".into(),
        ));
    }
    let state = serde_json::from_slice(&row.payload)
        .map_err(|e| PersistenceError::Decode(format!("invalid warm-pool journal: {e}")))?;
    validate(&state).map_err(PersistenceError::Decode)?;
    Ok(state)
}

fn template_target(template: &SandboxWorkloadTemplate) -> Result<Option<WarmPoolTarget>, String> {
    let metadata = template
        .metadata
        .as_ref()
        .ok_or("template metadata missing")?;
    let startup = template
        .spec
        .as_ref()
        .and_then(|s| s.desired_service_level.as_ref())
        .and_then(|s| s.startup.as_ref());
    let Some(startup) = startup.filter(|s| s.ready_within.is_some() && s.max_burst > 0) else {
        return Ok(None);
    };
    if metadata.deletion_time.is_some() {
        return Ok(None);
    }
    let spec = crate::grpc::sandbox_spec_from_stored_workload_template(template)
        .map_err(|e| e.to_string())?;
    let spec = crate::compute::driver_sandbox_spec_from_public(&spec, "kubernetes")
        .map_err(|e| e.to_string())?;
    Ok(Some(WarmPoolTarget {
        pool_id: format!("tpl-{}", metadata.id),
        workspace: metadata.workspace.clone(),
        target: startup.max_burst,
        spec: Some(spec),
    }))
}

#[cfg(test)]
mod tests {
    use super::super::tests::Fixture;
    use super::*;
    use openshell_supervisor_control::warm_pool::WarmPoolEntry;

    fn update() -> WarmPoolUpdate {
        WarmPoolUpdate {
            finish_drain: false,
            workspace: "team".into(),
            pool_id: "agents".into(),
            expected_version: None,
            state: WarmPoolState {
                fingerprint: "a".repeat(64),
                draining: false,
                entries: vec![WarmPoolEntry {
                    namespace: None,
                    session_id: openshell_core::SandboxSessionId::new(),
                    created_at_ms: 1,
                    retiring: false,
                    last_attempt_at_ms: None,
                    last_ready_at_ms: None,
                    resource_uid: None,
                    auth_epoch: None,
                }],
            },
        }
    }

    fn template() -> SandboxWorkloadTemplate {
        SandboxWorkloadTemplate {
            metadata: Some(openshell_core::proto::datamodel::v1::ObjectMeta {
                id: "original-template".into(),
                name: "agents".into(),
                workspace: "team".into(),
                ..Default::default()
            }),
            spec: Some(openshell_core::proto::SandboxWorkloadTemplateSpec {
                workload: Some(openshell_core::proto::SandboxWorkloadConfig {
                    image: "test:1".into(),
                    environment: [("LANG".into(), "C".into())].into(),
                    resources: Some(openshell_core::proto::SandboxResources {
                        cpu: "2".into(),
                        memory: "1Gi".into(),
                        ..Default::default()
                    }),
                }),
                desired_service_level: Some(openshell_core::proto::SandboxServiceLevel {
                    startup: Some(openshell_core::proto::SandboxStartup {
                        ready_within: Some(prost_types::Duration {
                            seconds: 5,
                            nanos: 0,
                        }),
                        max_burst: 2,
                    }),
                }),
                ..Default::default()
            }),
        }
    }

    #[test]
    fn only_tuned_templates_request_capacity_and_preserve_workload() {
        let mut template = template();
        let target = template_target(&template).unwrap().unwrap();
        assert_eq!(target.pool_id, "tpl-original-template");
        assert_eq!(target.target, 2);
        let spec = target.spec.unwrap();
        assert_eq!(spec.environment["LANG"], "C");
        assert_eq!(spec.template.unwrap().resources.unwrap().cpu_limit, "2");
        template
            .spec
            .as_mut()
            .unwrap()
            .desired_service_level
            .as_mut()
            .unwrap()
            .startup
            .as_mut()
            .unwrap()
            .max_burst = 0;
        assert!(template_target(&template).unwrap().is_none());
        template
            .spec
            .as_mut()
            .unwrap()
            .desired_service_level
            .as_mut()
            .unwrap()
            .startup
            .as_mut()
            .unwrap()
            .max_burst = 2;
        template
            .spec
            .as_mut()
            .unwrap()
            .desired_service_level
            .as_mut()
            .unwrap()
            .startup
            .as_mut()
            .unwrap()
            .ready_within = None;
        assert!(template_target(&template).unwrap().is_none());
    }

    #[tokio::test]
    async fn journal_writes_commit_only_while_the_lease_is_held() {
        use crate::compute::lease::{LEASE_TTL, ReconcilerLease};
        let fixture = Fixture::new().await;
        let pool = fixture.replica("a");
        let held = ReconcilerLease::new(pool.store.clone(), "a".into(), LEASE_TTL)
            .try_acquire()
            .await
            .unwrap()
            .resource_version();
        let mut journal = update();
        assert!(
            !pool
                .update_warm_pool(journal.clone(), Leadership::Standby)
                .await
                .unwrap()
        );
        assert!(
            pool.update_warm_pool(journal.clone(), Leadership::Lease(held))
                .await
                .unwrap()
        );
        let current =
            ReconcilerLease::new(pool.store.clone(), "b".into(), std::time::Duration::ZERO)
                .acquire_or_steal()
                .await
                .unwrap()
                .resource_version();
        let snapshot = pool
            .warm_pool_state("team", "agents")
            .await
            .unwrap()
            .unwrap();
        journal.expected_version = Some(snapshot.resource_version);
        journal.state.entries[0].retiring = true;
        assert!(
            !pool
                .update_warm_pool(journal.clone(), Leadership::Lease(held))
                .await
                .unwrap()
        );
        assert_eq!(
            pool.warm_pool_state("team", "agents")
                .await
                .unwrap()
                .unwrap()
                .resource_version,
            snapshot.resource_version
        );
        assert!(
            pool.update_warm_pool(journal, Leadership::Lease(current))
                .await
                .unwrap()
        );
    }

    #[tokio::test]
    async fn workspace_termination_drains() {
        use openshell_core::proto::{Workspace, datamodel::v1::ObjectMeta};
        let fixture = Fixture::new().await;
        let pool = fixture.replica("a");
        pool.store.put_message(&template()).await.unwrap();
        let mut journal = update();
        journal.pool_id = "tpl-original-template".into();
        assert!(
            pool.update_warm_pool(journal.clone(), Leadership::Sole)
                .await
                .unwrap()
        );
        journal.expected_version = Some(
            pool.warm_pool_state("team", &journal.pool_id)
                .await
                .unwrap()
                .unwrap()
                .resource_version,
        );
        let workspace = Workspace {
            metadata: Some(ObjectMeta {
                id: "workspace-id".into(),
                name: "team".into(),
                deletion_time: Some(prost_types::Timestamp::default()),
                ..Default::default()
            }),
            ..Default::default()
        };
        pool.store.put_message(&workspace).await.unwrap();
        let targets = pool.warm_pool_targets(None).await.unwrap();
        assert_eq!(targets.len(), 1);
        assert_eq!(targets[0].target, 0);
        assert!(targets[0].spec.is_none());
        assert!(
            pool.update_warm_pool(journal.clone(), Leadership::Sole)
                .await
                .is_err()
        );
        journal.state.draining = true;
        journal.state.entries[0].retiring = true;
        assert!(
            pool.update_warm_pool(journal, Leadership::Sole)
                .await
                .unwrap()
        );
    }

    #[tokio::test]
    async fn template_deletion_drains_after_restart_and_recreation_cannot_steal_claims() {
        use crate::persistence::ObjectType;
        let fixture = Fixture::new().await;
        let pool = fixture.replica("a");
        let mut template = template();
        pool.store.put_message(&template).await.unwrap();
        let targets = pool.warm_pool_targets(None).await.unwrap();
        assert_eq!(targets.len(), 1);
        let mut journal = update();
        journal.pool_id = targets[0].pool_id.clone();
        assert!(
            pool.update_warm_pool(journal.clone(), Leadership::Sole)
                .await
                .unwrap()
        );
        let mut sandbox = Sandbox {
            metadata: Some(openshell_core::proto::datamodel::v1::ObjectMeta {
                id: "sandbox".into(),
                name: "sandbox".into(),
                workspace: "team".into(),
                ..Default::default()
            }),
            ..Default::default()
        };
        pool.store.put_message(&sandbox).await.unwrap();
        assert!(
            pool.warm_pool_targets(Some("sandbox"))
                .await
                .unwrap()
                .is_empty()
        );
        sandbox.metadata.as_mut().unwrap().annotations.insert(
            crate::compute::WORKLOAD_TEMPLATE_ID_ANNOTATION.into(),
            "original-template".into(),
        );
        pool.store.put_message(&sandbox).await.unwrap();
        assert_eq!(
            pool.warm_pool_targets(Some("sandbox")).await.unwrap().len(),
            1
        );
        let mut other = sandbox.clone();
        other.metadata.as_mut().unwrap().workspace = "other".into();
        other.metadata.as_mut().unwrap().id = "other-sandbox".into();
        pool.store.put_message(&other).await.unwrap();
        assert!(
            pool.warm_pool_targets(Some("other-sandbox"))
                .await
                .unwrap()
                .is_empty()
        );
        pool.store
            .delete(SandboxWorkloadTemplate::object_type(), "original-template")
            .await
            .unwrap();
        assert!(
            pool.update_warm_pool(journal, Leadership::Sole)
                .await
                .is_err()
        );
        template.metadata.as_mut().unwrap().id = "replacement-template".into();
        pool.store.put_message(&template).await.unwrap();
        let restarted = fixture.replica("restarted");
        let targets = restarted.warm_pool_targets(None).await.unwrap();
        assert_eq!(targets.len(), 2);
        assert!(
            targets
                .iter()
                .any(|t| t.pool_id == "tpl-original-template" && t.spec.is_none() && t.target == 0)
        );
        assert!(
            targets
                .iter()
                .any(|t| t.pool_id == "tpl-replacement-template" && t.target == 2)
        );
        assert!(
            restarted
                .warm_pool_targets(Some("sandbox"))
                .await
                .unwrap()
                .is_empty()
        );
        let original = "tpl-original-template";
        let snapshot = restarted
            .warm_pool_state("team", original)
            .await
            .unwrap()
            .unwrap();
        let mut drain = WarmPoolUpdate {
            expected_version: Some(snapshot.resource_version),
            pool_id: original.into(),
            state: snapshot.state,
            ..update()
        };
        drain.state.draining = true;
        drain.finish_drain = true;
        assert!(
            restarted
                .update_warm_pool(drain.clone(), Leadership::Sole)
                .await
                .is_err()
        );
        drain.state.entries.clear();
        assert!(
            restarted
                .update_warm_pool(drain.clone(), Leadership::Sole)
                .await
                .unwrap()
        );
        assert!(
            restarted
                .warm_pool_state("team", original)
                .await
                .unwrap()
                .is_none()
        );
        drain.finish_drain = false;
        drain.expected_version = None;
        assert!(
            !restarted
                .update_warm_pool(drain, Leadership::Sole)
                .await
                .unwrap()
        );
        let targets = restarted.warm_pool_targets(None).await.unwrap();
        assert_eq!(targets.len(), 1);
        assert_eq!(targets[0].pool_id, "tpl-replacement-template");
    }

    #[tokio::test]
    async fn replicas_share_creation_intents_and_never_revive_retirements() {
        let fixture = Fixture::new().await;
        let a = fixture.replica("a");
        let b = fixture.replica("b");
        let first = update();
        let (left, right) = tokio::join!(
            a.update_warm_pool(first.clone(), Leadership::Sole),
            b.update_warm_pool(update(), Leadership::Sole)
        );
        assert_ne!(left.unwrap(), right.unwrap());
        let stored = b.warm_pool_state("team", "agents").await.unwrap().unwrap();
        let mut next = first.clone();
        next.expected_version = Some(stored.resource_version);
        next.state = stored.state;
        next.state.fingerprint = "b".repeat(64);
        next.state.entries[0].retiring = true;
        assert!(
            a.update_warm_pool(next.clone(), Leadership::Sole)
                .await
                .unwrap()
        );
        assert!(
            !b.update_warm_pool(next.clone(), Leadership::Sole)
                .await
                .unwrap()
        );
        let restarted = fixture.replica("restarted");
        let stored = restarted
            .warm_pool_state("team", "agents")
            .await
            .unwrap()
            .unwrap();
        next.expected_version = Some(stored.resource_version);
        next.state.entries[0].retiring = false;
        assert!(
            restarted
                .update_warm_pool(next, Leadership::Sole)
                .await
                .is_err()
        );
        assert!(
            restarted
                .warm_pool_state("another", "agents")
                .await
                .unwrap()
                .is_none()
        );
    }

    #[tokio::test]
    async fn legacy_journals_load_and_draining_is_never_cleared() {
        let fixture = Fixture::new().await;
        let pool = fixture.replica("a");
        let mut legacy = serde_json::to_value(&update().state).unwrap();
        legacy["revision"] = 7.into();
        legacy["policy"] = serde_json::json!({
            "target_size": 2,
            "max_size": 3,
            "max_age_secs": 600,
            "preparation_timeout_secs": 120,
        });
        pool.store
            .put(
                OBJECT_TYPE,
                &identity("team", "agents").unwrap(),
                "agents",
                "team",
                &serde_json::to_vec(&legacy).unwrap(),
                None,
            )
            .await
            .unwrap();
        let stored = pool
            .warm_pool_state("team", "agents")
            .await
            .unwrap()
            .unwrap();
        assert!(!stored.state.draining);
        let mut next = update();
        next.expected_version = Some(stored.resource_version);
        next.state = stored.state;
        next.state.draining = true;
        next.state.entries[0].retiring = true;
        assert!(
            pool.update_warm_pool(next.clone(), Leadership::Sole)
                .await
                .unwrap()
        );
        let stored = pool
            .warm_pool_state("team", "agents")
            .await
            .unwrap()
            .unwrap();
        next.expected_version = Some(stored.resource_version);
        next.state.draining = false;
        assert!(pool.update_warm_pool(next, Leadership::Sole).await.is_err());
    }
}
