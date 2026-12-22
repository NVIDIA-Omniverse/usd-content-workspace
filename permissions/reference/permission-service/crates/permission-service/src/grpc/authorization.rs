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

use crate::access_log::AccessLog;
use crate::service::authorization::{
    access_detail_single, access_details_batch, access_params_single, authorize, authorize_batch,
    record_access_params_batch, AuthorizationBatch, AuthorizationBatchCondition,
    AuthorizationBatchRequest, AuthorizationDecision, AuthorizationPayload,
};
use crate::state::AppState;
use garde::Validate;
use permission_core::{Action, Principal, Resource};
use permission_service_proto::nvidia::omniverse::permission::v1beta::permission_service_server::PermissionService;
use permission_service_proto::nvidia::omniverse::permission::v1beta::{
    CheckPermissionBatchRequest, CheckPermissionBatchResponse, CheckPermissionBatchResponseSummary,
    CheckPermissionRequest, CheckPermissionResponse, Condition, Decision,
    Principal as ProtoPrincipal, Resource as ProtoResource, ResourceActionDecision,
    ResourceActionDecisionBatch,
};
use std::str::FromStr;
use std::sync::Arc;
use tonic::{metadata::MetadataValue, Code, Request, Response, Status};

pub struct PermissionServiceImpl {
    pub(crate) state: AppState,
}

#[tonic::async_trait]
impl PermissionService for PermissionServiceImpl {
    async fn check_permission(
        &self,
        request: Request<CheckPermissionRequest>,
    ) -> Result<Response<CheckPermissionResponse>, Status> {
        let requester: Arc<Principal> = request
            .extensions()
            .get::<Arc<Principal>>()
            .cloned()
            .expect("Principal extension is not added for gRPC.");
        let access: AccessLog = request
            .extensions()
            .get::<AccessLog>()
            .cloned()
            .expect("AccessLog extension is not added for gRPC.");

        let data = request.into_inner();
        let principal = data
            .principal
            .map(to_principal)
            .transpose()
            .map_err(|e| access.fail_grpc(e))?;

        let action = if let Some(action) = data.action {
            Action {
                service: action.service,
                name: action.name,
            }
        } else {
            return Err(access.fail_grpc(Status::new(
                Code::InvalidArgument,
                "\"action\" is required.",
            )));
        };

        let resource = data
            .resource
            .map(to_resource)
            .transpose()
            .map_err(|e| access.fail_grpc(e))?;
        let context = data
            .context
            .map(to_serde)
            .transpose()
            .map_err(|e| access.fail_grpc(e))?;

        let payload = AuthorizationPayload {
            principal,
            action,
            resource,
            context,
        };
        access.params(access_params_single(&payload));
        payload
            .validate()
            .map_err(|e| access.fail_grpc(Status::new(Code::InvalidArgument, e.to_string())))?;

        match authorize(payload, self.state.clone(), &requester).await {
            Ok(response) => {
                access.detail(access_detail_single(&response));

                let mut grpc_response = Response::new(CheckPermissionResponse {
                    decision: to_decision(&response.decision),
                    reason: response.reason,
                });

                // Add Cache-Control header if cache_control_max_age is configured
                if self.state.config.cache.cache_control_max_age > 0 {
                    let cache_control_value = format!(
                        "max-age={}, must-revalidate",
                        self.state.config.cache.cache_control_max_age
                    );
                    if let Ok(metadata_value) = MetadataValue::from_str(&cache_control_value) {
                        grpc_response
                            .metadata_mut()
                            .insert("cache-control", metadata_value);
                    }
                }

                Ok(grpc_response)
            }
            Err(err) => Err(access.fail_grpc(err.to_grpc())),
        }
    }

    async fn check_permission_batch(
        &self,
        request: Request<CheckPermissionBatchRequest>,
    ) -> Result<Response<CheckPermissionBatchResponse>, Status> {
        let requester: Arc<Principal> = request
            .extensions()
            .get::<Arc<Principal>>()
            .cloned()
            .expect("Principal extension is not added for gRPC.");
        let access: AccessLog = request
            .extensions()
            .get::<AccessLog>()
            .cloned()
            .expect("AccessLog extension is not added for gRPC.");

        let data = request.into_inner();

        let condition = match data.condition() {
            Condition::Unspecified => AuthorizationBatchCondition::None,
            Condition::Or => AuthorizationBatchCondition::Or,
            Condition::And => AuthorizationBatchCondition::And,
        };

        let mut action_order: Vec<Vec<Action>> = Vec::with_capacity(data.batches.len());
        let mut batches: Vec<AuthorizationBatch> = Vec::with_capacity(data.batches.len());
        for batch in data.batches.into_iter() {
            let principal = batch
                .principal
                .map(to_principal)
                .transpose()
                .map_err(|e| access.fail_grpc(e))?;

            let actions: Vec<Action> = batch
                .actions
                .into_iter()
                .map(|a| Action {
                    service: a.service,
                    name: a.name,
                })
                .collect();

            let resource = batch
                .resource
                .map(to_resource)
                .transpose()
                .map_err(|e| access.fail_grpc(e))?;
            let context = batch
                .context
                .map(to_serde)
                .transpose()
                .map_err(|e| access.fail_grpc(e))?;

            action_order.push(actions.clone());
            batches.push(AuthorizationBatch {
                principal,
                actions,
                resource,
                context,
            });
        }

        let request = AuthorizationBatchRequest {
            condition: Some(condition),
            batches,
        };
        let logged_batches = record_access_params_batch(&access, &request);
        request
            .validate()
            .map_err(|e| access.fail_grpc(Status::new(Code::InvalidArgument, e.to_string())))?;

        match authorize_batch(request, self.state.clone(), &requester).await {
            Ok(response) => {
                if let Some(logged_batches) = &logged_batches {
                    access.zip_details(access_details_batch(logged_batches, &response.decisions));
                }

                let summary = response
                    .summary
                    .map(|s| CheckPermissionBatchResponseSummary {
                        decision: to_decision(&s.decision),
                        reason: s.reason,
                    });

                let mut decisions = vec![];
                for (batch_idx, decision_map) in response.decisions.iter().enumerate() {
                    let mut results = Vec::new();
                    let actions = &action_order[batch_idx];
                    for action in actions {
                        let key = action.entity_id();
                        let result = decision_map.get(&key).ok_or_else(|| {
                            access.fail_grpc(Status::new(
                                Code::Internal,
                                format!("Missing decision for action '{}'", key),
                            ))
                        })?;

                        results.push(ResourceActionDecision {
                            service: action.service.clone(),
                            action: action.name.clone(),
                            decision: to_decision(&result.decision),
                            reason: result.reason.clone(),
                        });
                    }

                    let batch_decision = ResourceActionDecisionBatch { results };
                    decisions.push(batch_decision);
                }

                let mut grpc_response =
                    Response::new(CheckPermissionBatchResponse { summary, decisions });

                // Add Cache-Control header if cache_control_max_age is configured
                if self.state.config.cache.cache_control_max_age > 0 {
                    let cache_control_value = format!(
                        "max-age={}, must-revalidate",
                        self.state.config.cache.cache_control_max_age
                    );
                    if let Ok(metadata_value) = MetadataValue::from_str(&cache_control_value) {
                        grpc_response
                            .metadata_mut()
                            .insert("cache-control", metadata_value);
                    }
                }

                Ok(grpc_response)
            }
            Err(err) => Err(access.fail_grpc(err.to_grpc())),
        }
    }
}

fn to_principal(principal: ProtoPrincipal) -> Result<Principal, Status> {
    Ok(Principal {
        id: principal.sub,
        info: principal.info.map(to_serde).transpose()?,
    })
}

fn to_serde(prost_struct: prost_types::Struct) -> Result<serde_json::Value, Status> {
    let mut map = serde_json::Map::new();
    for (key, value) in prost_struct.fields {
        map.insert(key, value_to_json(value)?);
    }
    Ok(serde_json::Value::Object(map))
}

fn value_to_json(value: prost_types::Value) -> Result<serde_json::Value, Status> {
    let json = match value.kind {
        Some(prost_types::value::Kind::NullValue(_)) => serde_json::Value::Null,
        Some(prost_types::value::Kind::NumberValue(n)) => number_to_json(n)?,
        Some(prost_types::value::Kind::StringValue(s)) => serde_json::Value::String(s),
        Some(prost_types::value::Kind::BoolValue(b)) => serde_json::Value::Bool(b),
        Some(prost_types::value::Kind::StructValue(s)) => to_serde(s)?,
        Some(prost_types::value::Kind::ListValue(l)) => serde_json::Value::Array(
            l.values
                .into_iter()
                .map(value_to_json)
                .collect::<Result<_, _>>()?,
        ),
        None => serde_json::Value::Null,
    };
    Ok(json)
}

fn number_to_json(n: f64) -> Result<serde_json::Value, Status> {
    serde_json::Number::from_f64(n)
        .map(serde_json::Value::Number)
        .ok_or_else(|| Status::invalid_argument("NaN and infinite numbers are not supported."))
}

fn to_resource(resource: ProtoResource) -> Result<Resource, Status> {
    Ok(Resource {
        id: resource.id,
        kind: resource.r#type,
        data: resource.data.map(to_serde).transpose()?,
    })
}

fn to_decision(decision: &AuthorizationDecision) -> i32 {
    let result = match decision {
        AuthorizationDecision::Deny => Decision::Deny,
        AuthorizationDecision::Allow => Decision::Allow,
        AuthorizationDecision::Skip => Decision::Skip,
    };
    result as i32
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cache::Caches;
    use crate::config::ServiceConfig;
    use crate::metrics::Metrics;
    use crate::state::load_url_remapper;
    use cedar_policy::{Authorizer, Decision as CedarDecision};
    use clap::Parser;
    use opentelemetry::metrics::MeterProvider;
    use opentelemetry_sdk::metrics::SdkMeterProvider;
    use permission_auth::AuthCache;
    use permission_core::evaluate_policy;
    use permission_db::config_file::{ConfigFileMetadataStorage, ConfigFilePolicyStorage};
    use permission_db::{MetadataStorage, PolicyStorage};
    use permission_service_proto::nvidia::omniverse::permission::v1beta::{
        Action as ProtoAction, CheckPermissionBatch,
    };
    use prost_types::value::Kind;
    use serde_json::json;
    use tempfile::TempDir;

    #[test]
    fn finite_numbers_are_converted() {
        assert_eq!(number_to_json(54.0).unwrap(), json!(54.0));
        assert_eq!(number_to_json(54.32).unwrap(), json!(54.32));
        assert_eq!(number_to_json(1e19).unwrap(), json!(1e19));
    }

    #[test]
    fn non_finite_numbers_are_rejected() {
        for n in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            let status = number_to_json(n).unwrap_err();
            assert_eq!(status.code(), Code::InvalidArgument, "number {n}");
        }
    }

    #[test]
    fn non_finite_numbers_are_rejected_in_nested_values() {
        let list = prost_types::Value {
            kind: Some(Kind::ListValue(prost_types::ListValue {
                values: vec![number_value(1.0), number_value(f64::NAN)],
            })),
        };

        let context = to_serde(struct_of([(
            "location",
            struct_value(location(54.0, 33.0)),
        )]))
        .unwrap();
        assert_eq!(context, json!({"location": {"lat": 54.0, "lon": 33.0}}));

        let status = to_serde(struct_of([("values", list)])).unwrap_err();
        assert_eq!(status.code(), Code::InvalidArgument);

        let status = to_resource(ProtoResource {
            id: "/Projects/Scene.usd".to_string(),
            r#type: "File".to_string(),
            data: Some(location(f64::INFINITY, 33.0)),
        })
        .unwrap_err();
        assert_eq!(status.code(), Code::InvalidArgument);
    }

    #[test]
    fn whole_number_context_is_evaluated() {
        let policy = r#"
            permit(principal, action == Action::"storage:read", resource)
            when { context.location.lat == 54 && context.location.lon == 33 };
        "#;
        let context = to_serde(struct_of([(
            "location",
            struct_value(location(54.0, 33.0)),
        )]))
        .unwrap();

        let response = evaluate_policy(
            policy,
            &Authorizer::new(),
            &Action {
                service: "storage".to_string(),
                name: "read".to_string(),
            },
            &Principal {
                id: "test-user".to_string(),
                info: None,
            },
            None,
            Some(context),
            "groups",
        )
        .unwrap();
        assert_eq!(response.decision(), CedarDecision::Allow);
    }

    #[test]
    fn whole_number_attributes_are_evaluated() {
        let policy = r#"
            forbid(principal, action == Action::"storage:write", resource)
            when { resource.metadata.size > 1073741824 };
            forbid(principal, action == Action::"storage:write", resource)
            when { principal.quota > 1073741824 };
            permit(principal, action == Action::"storage:write", resource);
        "#;

        for (quota, size, expected) in [
            (1024.0, 1024.0, CedarDecision::Allow),
            (1024.0, 2147483648.0, CedarDecision::Deny),
            (2147483648.0, 1024.0, CedarDecision::Deny),
        ] {
            let principal = to_principal(ProtoPrincipal {
                sub: "alice".to_string(),
                info: Some(struct_of([("quota", number_value(quota))])),
            })
            .unwrap();
            let resource = to_resource(ProtoResource {
                id: "/Projects/big.usd".to_string(),
                r#type: "File".to_string(),
                data: Some(struct_of([(
                    "metadata",
                    struct_value(struct_of([("size", number_value(size))])),
                )])),
            })
            .unwrap();

            let response = evaluate_policy(
                policy,
                &Authorizer::new(),
                &Action {
                    service: "storage".to_string(),
                    name: "write".to_string(),
                },
                &principal,
                Some(&resource),
                None,
                "groups",
            )
            .unwrap();
            assert_eq!(response.decision(), expected, "quota {quota}, size {size}");
            assert_eq!(
                response.diagnostics().errors().count(),
                0,
                "quota {quota}, size {size}"
            );
        }
    }

    #[tokio::test]
    async fn check_permission_enforces_whole_number_attributes() {
        let (service, _files) = config_file_service().await;

        for (quota, size, expected) in WHOLE_NUMBER_ATTRIBUTE_CASES {
            let request = CheckPermissionRequest {
                principal: Some(alice(quota)),
                action: Some(write_action()),
                resource: Some(big_usd(size)),
                context: None,
            };
            let response = service
                .check_permission(intercepted(request))
                .await
                .unwrap()
                .into_inner();
            assert_eq!(
                response.decision, expected as i32,
                "quota {quota}, size {size}"
            );
        }
    }

    #[tokio::test]
    async fn check_permission_rejects_invalid_requests() {
        let (service, _files) = config_file_service().await;

        for (request, fragment) in [
            (
                CheckPermissionRequest {
                    principal: Some(alice(1024.0)),
                    action: None,
                    resource: Some(big_usd(1024.0)),
                    context: None,
                },
                "\"action\" is required.",
            ),
            (
                CheckPermissionRequest {
                    principal: Some(alice(1024.0)),
                    action: Some(write_action()),
                    resource: Some(invalid_type_usd()),
                    context: None,
                },
                "resource",
            ),
        ] {
            let status = service
                .check_permission(intercepted(request))
                .await
                .unwrap_err();
            assert_eq!(status.code(), Code::InvalidArgument, "{fragment}");
            assert!(status.message().contains(fragment), "{}", status.message());
        }
    }

    #[tokio::test]
    async fn check_permission_batch_duplicate_actions_keep_real_decision() {
        let (service, _files) = config_file_service().await;

        for (condition, actions, summary, expected) in [
            (
                Condition::Unspecified,
                ["write", "read", "write", "read", "delete"],
                None,
                [
                    Decision::Allow,
                    Decision::Deny,
                    Decision::Allow,
                    Decision::Deny,
                    Decision::Deny,
                ],
            ),
            (
                Condition::And,
                ["write", "read", "read", "write", "delete"],
                Some(Decision::Deny),
                [
                    Decision::Allow,
                    Decision::Deny,
                    Decision::Deny,
                    Decision::Allow,
                    Decision::Skip,
                ],
            ),
            (
                Condition::Or,
                ["read", "write", "write", "read", "delete"],
                Some(Decision::Allow),
                [
                    Decision::Deny,
                    Decision::Allow,
                    Decision::Allow,
                    Decision::Deny,
                    Decision::Skip,
                ],
            ),
        ] {
            let request = CheckPermissionBatchRequest {
                condition: Some(condition as i32),
                batches: vec![CheckPermissionBatch {
                    principal: Some(alice(1024.0)),
                    actions: actions
                        .iter()
                        .map(|name| ProtoAction {
                            name: name.to_string(),
                            service: "storage-service".to_string(),
                        })
                        .collect(),
                    resource: Some(big_usd(1024.0)),
                    context: None,
                }],
            };
            let response = service
                .check_permission_batch(intercepted(request))
                .await
                .unwrap()
                .into_inner();

            assert_eq!(
                response.summary.map(|s| s.decision),
                summary.map(|d| d as i32),
                "{condition:?}"
            );
            let results = &response.decisions[0].results;
            let reported: Vec<(&str, i32)> = results
                .iter()
                .map(|r| (r.action.as_str(), r.decision))
                .collect();
            let requested: Vec<(&str, i32)> = actions
                .iter()
                .copied()
                .zip(expected.iter().map(|d| *d as i32))
                .collect();
            assert_eq!(reported, requested, "{condition:?}");
        }
    }

    #[tokio::test]
    async fn check_permission_batch_rejects_invalid_requests() {
        let (service, _files) = config_file_service().await;

        let request = CheckPermissionBatchRequest {
            condition: None,
            batches: vec![CheckPermissionBatch {
                principal: Some(alice(1024.0)),
                actions: vec![write_action()],
                resource: Some(invalid_type_usd()),
                context: None,
            }],
        };
        let status = service
            .check_permission_batch(intercepted(request))
            .await
            .unwrap_err();
        assert_eq!(status.code(), Code::InvalidArgument);
        assert!(
            status.message().contains("batches[0].resource"),
            "{}",
            status.message()
        );
    }

    #[tokio::test]
    async fn check_permission_batch_enforces_whole_number_attributes() {
        let (service, _files) = config_file_service().await;

        for (quota, size, expected) in WHOLE_NUMBER_ATTRIBUTE_CASES {
            let request = CheckPermissionBatchRequest {
                condition: None,
                batches: vec![CheckPermissionBatch {
                    principal: Some(alice(quota)),
                    actions: vec![write_action()],
                    resource: Some(big_usd(size)),
                    context: None,
                }],
            };
            let response = service
                .check_permission_batch(intercepted(request))
                .await
                .unwrap()
                .into_inner();
            assert_eq!(
                response.decisions[0].results[0].decision, expected as i32,
                "quota {quota}, size {size}"
            );
        }
    }

    #[tokio::test]
    async fn check_permission_rejects_resource_types_outside_cedar_grammar() {
        let (service, _files) = config_file_service().await;

        for kind in ["my-type", "a.b", "a:b", "Ns::", "if", "__cedar"] {
            let resource = ProtoResource {
                id: "https://main/a.usd".to_string(),
                r#type: kind.to_string(),
                data: None,
            };
            let codes = check_permission_codes(&service, write_action(), resource).await;
            assert_eq!(
                codes,
                [Code::InvalidArgument, Code::InvalidArgument],
                "resource type {kind:?}"
            );
        }
    }

    /// Returns the status codes of the single and batch checks for the same request.
    async fn check_permission_codes(
        service: &PermissionServiceImpl,
        action: ProtoAction,
        resource: ProtoResource,
    ) -> [Code; 2] {
        let single = service
            .check_permission(intercepted(CheckPermissionRequest {
                principal: Some(alice(0.0)),
                action: Some(action.clone()),
                resource: Some(resource.clone()),
                context: None,
            }))
            .await;
        let batch = service
            .check_permission_batch(intercepted(CheckPermissionBatchRequest {
                condition: None,
                batches: vec![CheckPermissionBatch {
                    principal: Some(alice(0.0)),
                    actions: vec![action],
                    resource: Some(resource),
                    context: None,
                }],
            }))
            .await;
        [
            single.err().map_or(Code::Ok, |status| status.code()),
            batch.err().map_or(Code::Ok, |status| status.code()),
        ]
    }

    #[tokio::test]
    async fn check_permission_accepts_namespaced_resource_type() {
        let (service, _files) = config_file_service().await;

        let resource = ProtoResource {
            id: "https://main/a.usd".to_string(),
            r#type: "Ns::T".to_string(),
            data: None,
        };
        let codes = check_permission_codes(&service, write_action(), resource).await;
        assert_eq!(codes, [Code::Ok, Code::Ok]);
    }

    #[tokio::test]
    async fn check_permission_rejects_colons_in_action_service() {
        let (service, _files) = config_file_service().await;

        for action_service in ["storage-service:v1", ":storage-service", "storage-service:"] {
            let action = ProtoAction {
                name: "write".to_string(),
                service: action_service.to_string(),
            };
            let codes = check_permission_codes(&service, action, object_resource()).await;
            assert_eq!(
                codes,
                [Code::InvalidArgument, Code::InvalidArgument],
                "action service {action_service:?}"
            );
        }
    }

    fn object_resource() -> ProtoResource {
        ProtoResource {
            id: "https://main/a.usd".to_string(),
            r#type: "object".to_string(),
            data: None,
        }
    }

    fn number_value(n: f64) -> prost_types::Value {
        prost_types::Value {
            kind: Some(Kind::NumberValue(n)),
        }
    }

    fn struct_of<const N: usize>(fields: [(&str, prost_types::Value); N]) -> prost_types::Struct {
        prost_types::Struct {
            fields: fields
                .into_iter()
                .map(|(key, value)| (key.to_string(), value))
                .collect(),
        }
    }

    fn struct_value(value: prost_types::Struct) -> prost_types::Value {
        prost_types::Value {
            kind: Some(Kind::StructValue(value)),
        }
    }

    fn location(lat: f64, lon: f64) -> prost_types::Struct {
        struct_of([("lat", number_value(lat)), ("lon", number_value(lon))])
    }

    async fn config_file_service() -> (PermissionServiceImpl, TempDir) {
        let files = tempfile::tempdir().unwrap();
        let policies_path = files.path().join("policies.yaml");
        let metadata_path = files.path().join("metadata.yaml");
        std::fs::write(&policies_path, POLICIES_YAML).unwrap();
        std::fs::write(&metadata_path, METADATA_YAML).unwrap();

        let config = ServiceConfig::parse_from(["permission-service", "--enable-auth=false"]);
        let policies = ConfigFilePolicyStorage::new(policies_path);
        policies.initialize().await.unwrap();
        let metadata =
            ConfigFileMetadataStorage::new(metadata_path, config.auth.principal_id_claim.clone());
        metadata.initialize().await.unwrap();

        let auth_cache = Arc::new(AuthCache::new(
            config.auth.token_cache_size,
            config.auth.token_ttl,
            config.auth.invalid_token_cache_size,
            config.auth.invalid_token_cache_ttl,
        ));
        let caches = Caches::new(&config.cache, auth_cache);
        let meter_provider = SdkMeterProvider::default();
        let meter = meter_provider.meter("test");
        let metrics = Metrics::new(meter_provider, meter, &caches);
        let access_log = config.access_log.config(config.tracing.structured).unwrap();
        let url_remapper = load_url_remapper(&config).unwrap();
        let state = AppState::new(
            caches,
            config,
            access_log,
            url_remapper,
            Arc::new(policies),
            Arc::new(metadata),
            metrics,
            Arc::new(reqwest::Client::new()),
        )
        .await;
        (PermissionServiceImpl { state }, files)
    }

    const POLICIES_YAML: &str = r#"
policies:
  - policy: 'forbid(principal, action in [Action::"storage-service:write"], resource) when { resource.metadata.size > 1073741824 };'
    order: 0
  - policy: 'forbid(principal, action in [Action::"storage-service:write"], resource) when { principal.quota > 1073741824 };'
    order: 0
  - policy: 'permit(principal, action in [Action::"storage-service:write"], resource in folder::"https://main/");'
    order: 10
"#;

    const METADATA_YAML: &str = r#"
services:
  - name: storage-service
    actions: [write]
    resourceTypes:
      - {type: object, evaluationPriority: permit, parentType: folder}
      - {type: folder, evaluationPriority: permit}
"#;

    const WHOLE_NUMBER_ATTRIBUTE_CASES: [(f64, f64, Decision); 3] = [
        (1024.0, 1024.0, Decision::Allow),
        (1024.0, 2147483648.0, Decision::Deny),
        (2147483648.0, 1024.0, Decision::Deny),
    ];

    fn alice(quota: f64) -> ProtoPrincipal {
        ProtoPrincipal {
            sub: "alice".to_string(),
            info: Some(struct_of([("quota", number_value(quota))])),
        }
    }

    fn write_action() -> ProtoAction {
        ProtoAction {
            name: "write".to_string(),
            service: "storage-service".to_string(),
        }
    }

    fn big_usd(size: f64) -> ProtoResource {
        ProtoResource {
            id: "https://main/big.usd".to_string(),
            r#type: "object".to_string(),
            data: Some(struct_of([(
                "metadata",
                struct_value(struct_of([("size", number_value(size))])),
            )])),
        }
    }

    fn invalid_type_usd() -> ProtoResource {
        ProtoResource {
            id: "https://main/big.usd".to_string(),
            r#type: "object type".to_string(),
            data: None,
        }
    }

    fn intercepted<T>(message: T) -> Request<T> {
        let mut request = Request::new(message);
        request.extensions_mut().insert(Arc::new(Principal {
            id: String::new(),
            info: None,
        }));
        request.extensions_mut().insert(AccessLog);
        request
    }
}
