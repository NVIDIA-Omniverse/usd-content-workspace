// SPDX-FileCopyrightText: Copyright 2026 NVIDIA CORPORATION & AFFILIATES
// SPDX-License-Identifier: Apache-2.0
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

use crate::{
    Meta, MetadataConfig, MetadataStorage, PageResult, Policy, PolicyDbBatch, PolicyQueryBatch,
    PolicyStorage, PolicyUpsertResult, ResourceTypeMeta, ServiceMeta, StorageErr, StorageErrKind,
    MIN_POLICY_ORDER,
};
use async_trait::async_trait;
use permission_core::{process_policy, Action, Group, PolicyErr, PolicyId, Principal, Resource};
use serde::{Deserialize, Deserializer};
use std::borrow::Cow;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, OnceLock};
use tokio::fs;
use tokio::sync::RwLock;
use tracing::info;

const SYSTEM_CREATED_BY: &str = "SYSTEM";

#[derive(Clone, Debug, Deserialize)]
pub struct PolicyConfig {
    pub policies: Vec<PolicyEntry>,
}

#[derive(Clone, Debug, Deserialize)]
pub struct PolicyEntry {
    pub policy: String,
    #[serde(default, deserialize_with = "deserialize_policy_order")]
    pub order: Option<i32>,
    /// Optional free-form administrator note. Preserved verbatim and surfaced
    /// alongside the policy; never participates in Cedar evaluation.
    #[serde(default)]
    pub comment: Option<String>,
}

fn deserialize_policy_order<'de, D>(deserializer: D) -> Result<Option<i32>, D::Error>
where
    D: Deserializer<'de>,
{
    let order = Option::<i32>::deserialize(deserializer)?;
    match order {
        Some(order) if order < MIN_POLICY_ORDER => Err(serde::de::Error::custom(format!(
            "policy order must be at least {MIN_POLICY_ORDER}, got {order}"
        ))),
        _ => Ok(order),
    }
}

fn matches_filter<T>(
    policy_field: &Option<T>,
    filter: Option<&T>,
    same: impl Fn(&T, &T) -> bool,
) -> bool {
    match (policy_field, filter) {
        (None, _) => true,
        (Some(_), None) => false,
        (Some(val), Some(filter)) => same(val, filter),
    }
}

/// Mirrors the SQL `principal = $1` predicate: principals are matched by id
/// only, ignoring the request's `info` claims.
fn same_principal(a: &Principal, b: &Principal) -> bool {
    a.id == b.id
}

/// Mirrors the SQL `resource = $1` predicate: resources are matched by type
/// and id only, ignoring the request's `data` attributes.
fn same_resource(a: &Resource, b: &Resource) -> bool {
    a.kind == b.kind && a.id == b.id
}

/// Mirrors the SQL `principal_group IS NULL OR principal_group = ANY($groups)`
/// membership predicate: an unscoped policy matches any request; a
/// group-scoped policy matches only when the requesting principal belongs to
/// that group.
fn matches_group_membership(policy_group: &Option<Group>, groups: &[String]) -> bool {
    match policy_group {
        None => true,
        Some(group) => groups.iter().any(|g| g == &group.id),
    }
}

/// Mirrors the SQL `resource_prefix IS NULL OR resource_prefix = ANY($prefixes)`
/// predicate: a policy without a hierarchy scope matches any request; a
/// `resource in <Type>::"<url>/"` policy matches only when its prefix is one of
/// the request resource's folder-hierarchy ancestors.
fn matches_hierarchy(policy_prefix: &Option<Resource>, prefixes: &[Resource]) -> bool {
    match policy_prefix {
        None => true,
        Some(prefix) => prefixes.iter().any(|p| same_resource(p, prefix)),
    }
}

/// Rewrites the Cedar text of a policy read from the config file before its
/// scopes are inferred, for example to apply URL remapping.
pub type PolicyTextRewriter = Arc<dyn Fn(&str) -> Result<String, PolicyErr> + Send + Sync>;

/// Read-only policy storage backed by a YAML policy file. `initialize` reads
/// the file once; later changes to the file apply only to a new storage.
pub struct ConfigFilePolicyStorage {
    file_path: PathBuf,
    policies: OnceLock<Vec<Policy>>,
    rewriter: Option<PolicyTextRewriter>,
}

impl ConfigFilePolicyStorage {
    pub fn new(file_path: PathBuf) -> Self {
        Self {
            file_path,
            policies: OnceLock::new(),
            rewriter: None,
        }
    }

    /// Applies `rewriter` to every policy when `initialize` loads the file.
    pub fn with_policy_rewriter(mut self, rewriter: PolicyTextRewriter) -> Self {
        self.rewriter = Some(rewriter);
        self
    }

    fn parse(&self, content: &str) -> Result<Vec<Policy>, StorageErr> {
        let config: PolicyConfig = serde_norway::from_str(content).map_err(|e| StorageErr {
            msg: format!("Failed to parse policy file {:?}: {}", self.file_path, e),
            kind: StorageErrKind::Internal,
        })?;

        let mut policies: Vec<Policy> = config
            .policies
            .into_iter()
            .enumerate()
            .map(|(idx, entry)| {
                let policy_text = match &self.rewriter {
                    Some(rewrite) => {
                        Cow::Owned(rewrite(&entry.policy).map_err(|e| StorageErr {
                            msg: format!(
                                "Failed to rewrite policy entry {:?} from file {:?}: {}",
                                entry, self.file_path, e
                            ),
                            kind: StorageErrKind::Internal,
                        })?)
                    }
                    None => Cow::Borrowed(entry.policy.as_str()),
                };
                let processed = process_policy(&policy_text, false).map_err(|e| StorageErr {
                    msg: format!(
                        "Failed to process policy entry {:?} from file {:?}: {}",
                        entry, self.file_path, e
                    ),
                    kind: StorageErrKind::Internal,
                })?;
                Ok(Policy {
                    id: (idx + 1) as PolicyId,
                    order: entry.order.unwrap_or(0),
                    text: processed.text,
                    policy_hash: processed.canonical_hash,
                    action: processed.scopes.action,
                    principal: processed.scopes.principal,
                    group: processed.scopes.group,
                    resource: processed.scopes.resource,
                    resource_prefix: processed.scopes.resource_prefix,
                    created_at: String::new(),
                    created_by: SYSTEM_CREATED_BY.to_string(),
                    comment: entry.comment,
                })
            })
            .collect::<Result<Vec<_>, StorageErr>>()?;

        policies.sort_by(|a, b| a.order.cmp(&b.order).then(a.id.cmp(&b.id)));
        Ok(policies)
    }

    /// Policies read by `initialize`; empty before it ran.
    fn loaded_policies(&self) -> &[Policy] {
        self.policies.get().map_or(&[], Vec::as_slice)
    }

    fn error_not_supported(operation: &str) -> StorageErr {
        StorageErr {
            msg: format!("Operation '{}' is not supported for config file policy storage. Config file policy storage is read-only.", operation),
            kind: StorageErrKind::NotSupported,
        }
    }
}

#[async_trait]
impl PolicyStorage for ConfigFilePolicyStorage {
    async fn initialize(&self) -> Result<(), StorageErr> {
        if self.policies.get().is_some() {
            return Err(already_loaded_error("Policy", &self.file_path));
        }
        let content = read_config_file(&self.file_path).await?;
        self.policies
            .set(self.parse(&content)?)
            .map_err(|_| already_loaded_error("Policy", &self.file_path))?;
        info!("Policy file loaded: {:?}", self.file_path);
        Ok(())
    }

    async fn destroy(&self) -> Result<(), StorageErr> {
        Ok(())
    }

    fn supports_writes(&self) -> bool {
        false
    }

    async fn set_system_policies(
        &self,
        _policies: Vec<PolicyDbBatch>,
    ) -> Result<Vec<Policy>, StorageErr> {
        Err(Self::error_not_supported("set_system_policies"))
    }

    async fn add_policy(
        &self,
        _policy: &str,
        _action: Option<&Action>,
        _principal: Option<&Principal>,
        _group: Option<&Group>,
        _resource: Option<&Resource>,
        _resource_prefix: Option<&Resource>,
        _order: i32,
        _expected_order: Option<i32>,
        _created_by: &str,
        _comment: Option<&str>,
    ) -> Result<PolicyUpsertResult, StorageErr> {
        Err(Self::error_not_supported("add_policy"))
    }

    async fn add_policy_batch(
        &self,
        _batches: Vec<PolicyDbBatch>,
        _expected_orders: &[Option<i32>],
    ) -> Result<Vec<PolicyUpsertResult>, StorageErr> {
        Err(Self::error_not_supported("add_policy_batch"))
    }

    async fn update_policy(
        &self,
        _policy_id: PolicyId,
        _policy: &str,
        _action: Option<&Action>,
        _principal: Option<&Principal>,
        _group: Option<&Group>,
        _resource: Option<&Resource>,
        _resource_prefix: Option<&Resource>,
        _order: i32,
        _created_by: &str,
        _comment: Option<&str>,
    ) -> Result<Policy, StorageErr> {
        Err(Self::error_not_supported("update_policy"))
    }

    async fn get_policies(
        &self,
        action: Option<&Action>,
        principal: Option<&Principal>,
        groups: &[String],
        resource: Option<&Resource>,
        resource_prefixes: &[Resource],
    ) -> Result<Vec<Policy>, StorageErr> {
        let policies = self.loaded_policies();

        let mut filtered: Vec<Policy> = policies
            .iter()
            .filter(|p| {
                matches_filter(&p.principal, principal, same_principal)
                    && matches_group_membership(&p.group, groups)
                    && matches_filter(&p.action, action, |a, b| a == b)
                    && matches_filter(&p.resource, resource, same_resource)
                    && matches_hierarchy(&p.resource_prefix, resource_prefixes)
            })
            .cloned()
            .collect();

        filtered.sort_by(|a, b| a.order.cmp(&b.order).then(a.id.cmp(&b.id)));
        Ok(filtered)
    }

    async fn get_policies_batched(
        &self,
        principal: Option<&Principal>,
        groups: &[String],
        batches: &[PolicyQueryBatch],
        resource_prefixes: &[Resource],
    ) -> Result<Vec<Policy>, StorageErr> {
        if batches.is_empty() {
            return Ok(vec![]);
        }

        let policies = self.loaded_policies();

        let actions: Vec<&Action> = batches.iter().map(|b| &b.action).collect();
        let resources: Vec<&Resource> =
            batches.iter().filter_map(|b| b.resource.as_ref()).collect();

        let mut filtered: Vec<Policy> = policies
            .iter()
            .filter(|p| {
                matches_filter(&p.principal, principal, same_principal)
                    && matches_group_membership(&p.group, groups)
                    && (p.action.is_none()
                        || p.action.as_ref().is_some_and(|a| actions.contains(&a)))
                    && (p.resource.is_none()
                        || p.resource
                            .as_ref()
                            .is_some_and(|r| resources.iter().any(|q| same_resource(r, q))))
                    && matches_hierarchy(&p.resource_prefix, resource_prefixes)
            })
            .cloned()
            .collect();

        filtered.sort_by(|a, b| a.order.cmp(&b.order).then(a.id.cmp(&b.id)));
        Ok(filtered)
    }

    async fn get_policies_paginated(
        &self,
        action: Option<&Action>,
        principal: Option<&Principal>,
        group: Option<&Group>,
        resource: Option<&Resource>,
        resource_prefixes: &[Resource],
        order: Option<i32>,
        created_by: Option<&str>,
        page: i64,
        limit: i64,
    ) -> Result<PageResult<Policy>, StorageErr> {
        if page < 1 {
            return Err(StorageErr {
                msg: "`page` must be at least 1.".to_string(),
                kind: StorageErrKind::InvalidPagination,
            });
        }

        if limit <= 0 || limit > 50 {
            return Err(StorageErr {
                msg: "`limit` must be between 1 and 50.".to_string(),
                kind: StorageErrKind::InvalidPagination,
            });
        }

        let policies = self.loaded_policies();

        let filtered: Vec<Policy> = policies
            .iter()
            .filter(|p| {
                let principal_match = match principal {
                    Some(pr) if pr.id.is_empty() => p.principal.is_none(),
                    Some(pr) => p
                        .principal
                        .as_ref()
                        .is_some_and(|stored| same_principal(stored, pr)),
                    None => true,
                };

                let group_match = match group {
                    Some(g) if g.id.is_empty() => p.group.is_none(),
                    Some(g) => p.group.as_ref() == Some(g),
                    None => true,
                };

                let action_match = match action {
                    Some(a) if a.name == "*" => {
                        p.action.as_ref().is_some_and(|pa| pa.service == a.service)
                    }
                    Some(a) if a.name.is_empty() => p.action.is_none(),
                    Some(a) => p.action.as_ref() == Some(a),
                    None => true,
                };

                let resource_match = match resource {
                    Some(r) if r.id.ends_with('*') => {
                        let id_prefix = r.id.strip_suffix('*').unwrap_or_default();
                        let prefix = format!(r#"{}::"{}"#, r.kind, id_prefix);
                        p.resource
                            .as_ref()
                            .is_some_and(|pr| pr.to_string().starts_with(&prefix))
                            || p.resource_prefix
                                .as_ref()
                                .is_some_and(|pr| pr.to_string().starts_with(&prefix))
                    }
                    Some(r) if r.id.is_empty() => {
                        p.resource.is_none() && p.resource_prefix.is_none()
                    }
                    Some(r) if !resource_prefixes.is_empty() => {
                        p.resource.as_ref().is_some_and(|pr| same_resource(pr, r))
                            || matches_hierarchy(&p.resource_prefix, resource_prefixes)
                                && p.resource_prefix.is_some()
                    }
                    Some(r) => {
                        p.resource.as_ref().is_some_and(|pr| same_resource(pr, r))
                            || p.resource_prefix
                                .as_ref()
                                .is_some_and(|pr| same_resource(pr, r))
                    }
                    None => true,
                };

                let order_match = order.is_none_or(|o| p.order == o);

                let created_by_match = created_by.is_none_or(|c| p.created_by == c);

                principal_match
                    && group_match
                    && action_match
                    && resource_match
                    && order_match
                    && created_by_match
            })
            .cloned()
            .collect();

        let offset = ((page - 1) * limit) as usize;
        let end = (offset + limit as usize).min(filtered.len());

        let items: Vec<Policy> = if offset < filtered.len() {
            filtered[offset..end].to_vec()
        } else {
            Vec::new()
        };

        Ok(PageResult {
            page,
            page_size: items.len(),
            page_count: None,
            items,
        })
    }

    async fn get_policy_by_id(&self, policy_id: &PolicyId) -> Result<Policy, StorageErr> {
        let policies = self.loaded_policies();

        policies
            .iter()
            .find(|p| p.id == *policy_id)
            .cloned()
            .ok_or_else(|| StorageErr {
                msg: "Policy not found.".to_string(),
                kind: StorageErrKind::DoesNotExist,
            })
    }

    async fn get_policies_by_hashes(&self, hashes: &[String]) -> Result<Vec<Policy>, StorageErr> {
        let policies = self.loaded_policies();

        Ok(policies
            .iter()
            .filter(|p| hashes.contains(&p.policy_hash))
            .cloned()
            .collect())
    }

    async fn remove_policy(
        &self,
        _policy_id: &PolicyId,
        _expected_order: i32,
    ) -> Result<(), StorageErr> {
        Err(Self::error_not_supported("remove_policy"))
    }
}

fn already_loaded_error(file_kind: &str, file_path: &Path) -> StorageErr {
    StorageErr {
        msg: format!("{} file {:?} is already loaded", file_kind, file_path),
        kind: StorageErrKind::Internal,
    }
}

async fn read_config_file(file_path: &Path) -> Result<String, StorageErr> {
    fs::read_to_string(file_path).await.map_err(|e| StorageErr {
        msg: format!("Failed to read file {:?}: {}", file_path, e),
        kind: StorageErrKind::Internal,
    })
}

/// Read-only metadata storage backed by a YAML metadata file. `initialize`
/// reads the file once; later changes to the file apply only to a new storage.
pub struct ConfigFileMetadataStorage {
    file_path: PathBuf,
    metadata: RwLock<MetadataConfig>,
    loaded: AtomicBool,
    default_id_claim: String,
}

impl ConfigFileMetadataStorage {
    pub fn new(file_path: PathBuf, default_id_claim: String) -> Self {
        Self {
            file_path,
            metadata: RwLock::new(MetadataConfig { services: vec![] }),
            loaded: AtomicBool::new(false),
            default_id_claim,
        }
    }

    fn parse(&self, content: &str) -> Result<MetadataConfig, StorageErr> {
        let config: MetadataConfig = serde_norway::from_str(content).map_err(|e| StorageErr {
            msg: format!("Failed to parse metadata file {:?}: {}", self.file_path, e),
            kind: StorageErrKind::Internal,
        })?;

        config.validate().map_err(|msg| StorageErr {
            msg: format!("Invalid metadata file {:?}: {}", self.file_path, msg),
            kind: StorageErrKind::Internal,
        })?;

        Ok(config)
    }

    fn error_not_supported(operation: &str) -> StorageErr {
        StorageErr {
            msg: format!("Operation '{}' is not supported for config file metadata storage. Config file metadata storage is read-only.", operation),
            kind: StorageErrKind::NotSupported,
        }
    }

    fn resolve_id_claim(&self, id_claim: &str) -> String {
        if id_claim.is_empty() {
            self.default_id_claim.clone()
        } else {
            id_claim.to_string()
        }
    }
}

#[async_trait]
impl MetadataStorage for ConfigFileMetadataStorage {
    async fn initialize(&self) -> Result<(), StorageErr> {
        if self.loaded.load(Ordering::Acquire) {
            return Err(already_loaded_error("Metadata", &self.file_path));
        }
        let content = read_config_file(&self.file_path).await?;
        let parsed = self.parse(&content)?;
        let mut metadata = self.metadata.write().await;
        if self.loaded.swap(true, Ordering::AcqRel) {
            return Err(already_loaded_error("Metadata", &self.file_path));
        }
        *metadata = parsed;
        info!("Metadata file loaded: {:?}", self.file_path);
        Ok(())
    }

    async fn destroy(&self) -> Result<(), StorageErr> {
        Ok(())
    }

    async fn set_system_metadata(&self, metadata: MetadataConfig) -> Result<(), StorageErr> {
        let mut merged = self.metadata.read().await.clone();
        merged.merge(&metadata);
        merged.validate().map_err(|msg| StorageErr {
            msg: format!("Invalid system metadata: {}", msg),
            kind: StorageErrKind::Internal,
        })?;

        *self.metadata.write().await = merged;
        Ok(())
    }

    async fn get_meta(
        &self,
        action: &Action,
        resource: Option<&Resource>,
    ) -> Result<Meta, StorageErr> {
        let config = self.metadata.read().await;

        let entry = config.find_service(&action.service);

        let service_meta = entry
            .map(|e| ServiceMeta {
                service: e.name.clone(),
                id_claim: self.resolve_id_claim(&e.principal.id_claim),
            })
            .unwrap_or_else(|| ServiceMeta {
                service: action.service.clone(),
                id_claim: self.default_id_claim.clone(),
            });

        let resource_meta = if let Some(resource) = resource {
            entry
                .and_then(|e| e.resource_types.iter().find(|rt| rt.kind == resource.kind))
                .map(|rt| ResourceTypeMeta {
                    service: action.service.clone(),
                    kind: rt.kind.clone(),
                    evaluation_priority: rt.evaluation_priority.clone(),
                    parent_type: rt.parent_type.clone(),
                })
                .unwrap_or_else(|| ResourceTypeMeta::new(&action.service, &resource.kind))
        } else {
            ResourceTypeMeta::new(&action.service, "")
        };

        Ok(Meta {
            service: service_meta,
            resource: resource_meta,
        })
    }

    async fn get_services(&self) -> Result<Vec<ServiceMeta>, StorageErr> {
        let config = self.metadata.read().await;
        Ok(config
            .services
            .iter()
            .map(|e| ServiceMeta {
                service: e.name.clone(),
                id_claim: self.resolve_id_claim(&e.principal.id_claim),
            })
            .collect())
    }

    async fn get_service_meta(&self, service: &str) -> Result<ServiceMeta, StorageErr> {
        let config = self.metadata.read().await;

        Ok(config
            .find_service(service)
            .map(|e| ServiceMeta {
                service: e.name.clone(),
                id_claim: self.resolve_id_claim(&e.principal.id_claim),
            })
            .unwrap_or_else(|| ServiceMeta {
                service: service.to_string(),
                id_claim: self.default_id_claim.clone(),
            }))
    }

    async fn set_service_meta(&self, _principal: &ServiceMeta) -> Result<(), StorageErr> {
        Err(Self::error_not_supported("set_service_meta"))
    }

    async fn delete_service_meta(&self, _service: &str) -> Result<(), StorageErr> {
        Err(Self::error_not_supported("delete_service_meta"))
    }

    async fn get_service_actions(&self, service: &str) -> Result<Vec<Action>, StorageErr> {
        let config = self.metadata.read().await;

        Ok(config
            .find_service(service)
            .map(|e| {
                e.actions
                    .iter()
                    .map(|a| Action {
                        name: a.clone(),
                        service: service.to_string(),
                    })
                    .collect()
            })
            .unwrap_or_default())
    }

    async fn replace_service_actions(
        &self,
        _service: &str,
        _actions: Vec<Action>,
    ) -> Result<(), StorageErr> {
        Err(Self::error_not_supported("replace_service_actions"))
    }

    async fn set_service_action(
        &self,
        _service: &str,
        _action: &str,
    ) -> Result<Action, StorageErr> {
        Err(Self::error_not_supported("set_service_action"))
    }

    async fn delete_service_action(&self, _service: &str, _action: &str) -> Result<(), StorageErr> {
        Err(Self::error_not_supported("delete_service_action"))
    }

    async fn get_service_resource_types(
        &self,
        service: &str,
    ) -> Result<Vec<ResourceTypeMeta>, StorageErr> {
        let config = self.metadata.read().await;

        Ok(config
            .find_service(service)
            .map(|e| {
                e.resource_types
                    .iter()
                    .map(|rt| ResourceTypeMeta {
                        service: service.to_string(),
                        kind: rt.kind.clone(),
                        evaluation_priority: rt.evaluation_priority.clone(),
                        parent_type: rt.parent_type.clone(),
                    })
                    .collect()
            })
            .unwrap_or_default())
    }

    async fn get_resource_type(
        &self,
        service: &str,
        kind: &str,
    ) -> Result<ResourceTypeMeta, StorageErr> {
        let config = self.metadata.read().await;

        Ok(config
            .find_service(service)
            .and_then(|e| e.resource_types.iter().find(|rt| rt.kind == kind))
            .map(|rt| ResourceTypeMeta {
                service: service.to_string(),
                kind: rt.kind.clone(),
                evaluation_priority: rt.evaluation_priority.clone(),
                parent_type: rt.parent_type.clone(),
            })
            .unwrap_or_else(|| ResourceTypeMeta::new(service, kind)))
    }

    async fn get_resource_type_by_kind(
        &self,
        kind: &str,
    ) -> Result<Option<ResourceTypeMeta>, StorageErr> {
        let config = self.metadata.read().await;

        Ok(config.services.iter().find_map(|service| {
            service
                .resource_types
                .iter()
                .find(|rt| rt.kind == kind)
                .map(|rt| ResourceTypeMeta {
                    service: service.name.clone(),
                    kind: rt.kind.clone(),
                    evaluation_priority: rt.evaluation_priority.clone(),
                    parent_type: rt.parent_type.clone(),
                })
        }))
    }

    async fn replace_resource_types(
        &self,
        _service: &str,
        _resource_types: Vec<ResourceTypeMeta>,
    ) -> Result<(), StorageErr> {
        Err(Self::error_not_supported("replace_resource_types"))
    }

    async fn set_resource_type_meta(&self, _resource: &ResourceTypeMeta) -> Result<(), StorageErr> {
        Err(Self::error_not_supported("set_resource_type_meta"))
    }

    async fn delete_resource_type_meta(
        &self,
        _service: &str,
        _kind: &str,
    ) -> Result<(), StorageErr> {
        Err(Self::error_not_supported("delete_resource_type_meta"))
    }
}
