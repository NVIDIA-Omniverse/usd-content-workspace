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

use crate::config_file::{ConfigFileMetadataStorage, ConfigFilePolicyStorage, PolicyConfig};
use crate::pool::{ConnectionPool, DirectPool};
use crate::postgres::{PostgresDatabaseOptions, PostgresMetadataStorage, PostgresPolicyStorage};
use crate::{
    combine_policies, EvaluationPriority, Meta, MetadataStorage, Policy, PolicyDbBatch,
    PolicyQueryBatch, PolicyStorage, ResourceTypeMeta, ServiceMeta, StorageErr, StorageErrKind,
};
use deadpool_postgres::{ManagerConfig, PoolConfig, RecyclingMethod, Runtime as PgRuntime};
use once_cell::sync::Lazy;
use permission_core::{
    canonicalize_policy, md5_hex, process_policy, Action, Group, PolicyErr, PolicyErrKind,
    PolicyId, Principal, Resource,
};
use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::runtime::Runtime;
use tokio_postgres::NoTls;

static POSTGRES_RUNTIME: Lazy<Arc<Runtime>> = Lazy::new(|| {
    Arc::new(
        tokio::runtime::Builder::new_multi_thread()
            .thread_name("postgres-test")
            .worker_threads(4)
            .enable_all()
            .build()
            .expect("Failed to create tokio runtime for tests"),
    )
});

const DEFAULT_ID_CLAIM: &str = "sub";
const DEFAULT_CREATED_BY: &str = "test-creator";
const SYSTEM_CREATED_BY: &str = "SYSTEM";

/// Tests construct `PolicyDbBatch` directly; this mirrors what the HTTP layer
/// computes via `permission_core::process_policy` so the dedup logic in
/// `add_policy_batch` sees real hashes.
fn test_canonical_hash(policy: &str) -> String {
    md5_hex(&canonicalize_policy(policy).expect("test policy must canonicalize"))
}

async fn connect_database() -> (PostgresPolicyStorage, PostgresMetadataStorage) {
    let (policies, metadata, _) = connect_database_with_pool().await;
    (policies, metadata)
}

/// Like [`connect_database`], but also returns the pool so tests can run raw
/// SQL against the same session-scoped temporary tables.
async fn connect_database_with_pool() -> (
    PostgresPolicyStorage,
    PostgresMetadataStorage,
    Arc<dyn ConnectionPool>,
) {
    let pg_config = test_pg_config();
    let dbname = pg_config.dbname.clone().unwrap();

    let pool: Arc<dyn ConnectionPool> = Arc::new(DirectPool::new(Arc::new(
        pg_config
            .create_pool(Some(PgRuntime::Tokio1), NoTls)
            .unwrap(),
    )));

    let options = PostgresDatabaseOptions { temporary: true };
    let policies = PostgresPolicyStorage::new(
        pool.clone(),
        POSTGRES_RUNTIME.clone(),
        dbname.as_str(),
        options.clone(),
    );
    policies.initialize().await.unwrap();

    let metadata = PostgresMetadataStorage::new(
        pool.clone(),
        POSTGRES_RUNTIME.clone(),
        dbname.as_str(),
        options.clone(),
        DEFAULT_ID_CLAIM.to_string(),
    );
    metadata.initialize().await.unwrap();

    (policies, metadata, pool)
}

fn test_pg_config() -> deadpool_postgres::Config {
    let host = std::env::var("POSTGRES_HOST").expect("POSTGRES_HOST should be specified.");
    let user = std::env::var("POSTGRES_USER").expect("POSTGRES_USER should be specified.");
    let password =
        std::env::var("POSTGRES_PASSWORD").expect("POSTGRES_PASSWORD should be specified.");
    let dbname = std::env::var("POSTGRES_DBNAME").expect("POSTGRES_DBNAME should be specified.");

    let mut pg_config = deadpool_postgres::Config::new();
    pg_config.dbname = Some(dbname);
    pg_config.host = Some(host);
    pg_config.user = Some(user);
    pg_config.password = Some(password);
    pg_config.manager = Some(ManagerConfig {
        recycling_method: RecyclingMethod::Fast,
    });
    pg_config.pool = Some(PoolConfig::new(32));
    pg_config
}

fn new_action() -> Action {
    Action {
        name: "read".to_string(),
        service: "storage".to_string(),
    }
}

fn new_principal() -> Principal {
    Principal {
        id: "test-user".to_string(),
        info: None,
    }
}

fn new_resource() -> Resource {
    Resource {
        id: "/test.data".to_string(),
        kind: "File".to_string(),
        data: None,
    }
}

fn new_resource_meta(service: &str, resource: &Resource) -> ResourceTypeMeta {
    ResourceTypeMeta::new(service, &resource.kind)
}

fn new_service_meta(service: &str) -> ServiceMeta {
    ServiceMeta {
        service: service.to_string(),
        id_claim: "email".to_string(),
    }
}

fn default_service_meta(service: &str) -> ServiceMeta {
    ServiceMeta {
        service: service.to_string(),
        id_claim: DEFAULT_ID_CLAIM.to_string(),
    }
}

#[tokio::test]
async fn test_get_policy() {
    let (policies, _) = connect_database().await;

    let policy = r#"
        permit(
            principal == Principal::"test-user",
            action == Action::"storage:read",
            resource == File::"/test.data"
        );
    "#;

    let action = new_action();
    let principal = new_principal();
    let resource = new_resource();

    let policy_id = policies
        .add_policy(
            policy,
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await;
    assert!(policy_id.is_ok());
    let policy_id = policy_id.unwrap();
    assert!(policy_id.created);
    let policy_id = policy_id.policy;
    assert_eq!(policy_id.id, 1);
    assert_eq!(policy_id.text, policy.trim().to_string());
    assert_eq!(policy_id.resource, Some(resource.clone()));
    assert_eq!(policy_id.action, Some(action.clone()));
    assert_eq!(policy_id.principal, Some(principal.clone()));
    assert_eq!(policy_id.created_by, DEFAULT_CREATED_BY.to_string());
    assert!(!policy_id.created_at.is_empty());

    let result = policies
        .get_policies(Some(&action), Some(&principal), &[], Some(&resource), &[])
        .await;
    assert!(result.is_ok());

    let policies = result.unwrap();
    assert_eq!(combine_policies(&policies), policy.trim());
}

#[tokio::test]
async fn test_get_policy_by_id() {
    let (policies, _) = connect_database().await;

    let text = r#"
        permit(
            principal == Principal::"test-user",
            action == Action::"storage:read",
            resource == File::"/test.data"
        );
    "#;

    let action = new_action();
    let principal = new_principal();
    let resource = new_resource();

    let policy = policies
        .add_policy(
            text,
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap()
        .policy;

    let result = policies.get_policy_by_id(&policy.id).await;
    assert!(result.is_ok());

    let db_policy = result.unwrap();
    assert_eq!(db_policy, policy);
}

#[tokio::test]
async fn test_add_policy_rejects_principal_above_stored_length() {
    let (policies, _) = connect_database().await;
    let principal = Principal {
        id: "p".repeat(300),
        info: None,
    };
    let text = format!(
        r#"permit(principal == Principal::"{}", action, resource);"#,
        principal.id
    );

    let result = policies
        .add_policy(
            &text,
            None,
            Some(&principal),
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await;
    match result {
        Err(StorageErr {
            kind: StorageErrKind::Constraint,
            msg,
        }) => {
            assert!(msg.contains("`principal`"), "{msg}");
            assert!(msg.contains("255"), "{msg}");
        }
        result => panic!("{:?}", result),
    }
}

#[tokio::test]
async fn test_add_policy_batch_rejects_group_above_stored_length_with_index() {
    let (policies, _) = connect_database().await;
    let group_id = "g".repeat(300);
    let valid = "permit(principal, action, resource);";
    let too_long = format!(r#"permit(principal in Group::"{group_id}", action, resource);"#);
    let batch = |policy: &str, group: Option<Group>| PolicyDbBatch {
        policy: policy.to_string(),
        action: None,
        principal: None,
        group,
        resource: None,
        resource_prefix: None,
        order: 0,
        system: false,
        created_by: DEFAULT_CREATED_BY.to_string(),
        comment: None,
        canonical_hash: test_canonical_hash(policy),
    };

    let result = policies
        .add_policy_batch(
            vec![
                batch(valid, None),
                batch(&too_long, Some(Group { id: group_id })),
            ],
            &[None, None],
        )
        .await;
    match result {
        Err(StorageErr {
            kind: StorageErrKind::Constraint,
            msg,
        }) => {
            assert!(msg.starts_with("batches.1: "), "{msg}");
            assert!(msg.contains("`group`"), "{msg}");
            assert!(msg.contains("255"), "{msg}");
        }
        result => panic!("{:?}", result),
    }

    let page = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 50)
        .await
        .unwrap();
    assert!(page.items.is_empty(), "{:?}", page.items);
}

#[test]
fn test_check_column_lengths() {
    let base = || new_policy_batch("permit(principal, action, resource);", 0);
    let with_principal = |id: String| PolicyDbBatch {
        principal: Some(Principal { id, info: None }),
        ..base()
    };
    let with_group = |id: String| PolicyDbBatch {
        group: Some(Group { id }),
        ..base()
    };
    let with_action = |name_length: usize| PolicyDbBatch {
        action: Some(Action {
            service: "s".repeat(127),
            name: "n".repeat(name_length),
        }),
        ..base()
    };
    let resource = |id_length: usize| Resource {
        id: "r".repeat(id_length),
        kind: "object".to_string(),
        data: None,
    };
    let with_resource = |id_length: usize| PolicyDbBatch {
        resource: Some(resource(id_length)),
        ..base()
    };
    let with_resource_prefix = |id_length: usize| PolicyDbBatch {
        resource_prefix: Some(resource(id_length)),
        ..base()
    };
    let with_created_by = |created_by: String| PolicyDbBatch {
        created_by,
        ..base()
    };

    for accepted in [
        with_principal("é".repeat(255)),
        with_principal(format!("{}   ", "p".repeat(255))),
        with_group("g".repeat(255)),
        with_action(127),
        with_resource(4086),
        with_resource_prefix(4086),
        with_created_by("c".repeat(255)),
    ] {
        PostgresPolicyStorage::check_column_lengths(&accepted).unwrap();
    }

    for (rejected, field, limit) in [
        (with_principal("p".repeat(256)), "principal", 255),
        (with_group("g".repeat(256)), "group", 255),
        (with_action(128), "action", 255),
        (with_resource(4087), "resource", 4096),
        (with_resource_prefix(4087), "resource_prefix", 4096),
        (with_created_by("c".repeat(256)), "created_by", 255),
    ] {
        let err = PostgresPolicyStorage::check_column_lengths(&rejected).unwrap_err();
        assert_eq!(err.kind, StorageErrKind::Constraint, "{field}");
        assert!(
            err.msg.contains(&format!("`{field}`")) && err.msg.contains(&limit.to_string()),
            "{field}: {}",
            err.msg
        );
    }
}

#[tokio::test]
async fn test_add_policy_batch_checks_stored_lengths_before_orders() {
    let (policies, _) = connect_database().await;
    let stored = "permit(principal, action, resource);";
    add_unscoped_policy(&policies, stored, 0).await;
    let group_id = "g".repeat(300);
    let too_long = PolicyDbBatch {
        group: Some(Group {
            id: group_id.clone(),
        }),
        ..new_policy_batch(
            &format!(r#"permit(principal in Group::"{group_id}", action, resource);"#),
            0,
        )
    };

    let err = policies
        .add_policy_batch(
            vec![new_policy_batch(stored, 0), too_long],
            &[Some(5), None],
        )
        .await
        .unwrap_err();
    assert_eq!(err.kind, StorageErrKind::Constraint, "{}", err.msg);
    assert!(err.msg.starts_with("batches.1: "), "{}", err.msg);
}

#[tokio::test]
async fn test_set_system_policies_rejects_scope_above_stored_length() {
    let (policies, _) = connect_database().await;
    let seeded = "permit(principal, action, resource);";
    policies
        .set_system_policies(vec![new_policy_batch(seeded, 0)])
        .await
        .unwrap();
    let group_id = "g".repeat(300);
    let too_long = PolicyDbBatch {
        group: Some(Group {
            id: group_id.clone(),
        }),
        ..new_policy_batch(
            &format!(r#"permit(principal in Group::"{group_id}", action, resource);"#),
            0,
        )
    };

    let err = policies
        .set_system_policies(vec![
            new_policy_batch("forbid(principal, action, resource);", 0),
            too_long,
        ])
        .await
        .unwrap_err();
    assert_eq!(err.kind, StorageErrKind::Constraint, "{}", err.msg);
    assert!(err.msg.starts_with("batches.1: "), "{}", err.msg);
    assert!(err.msg.contains("`group`"), "{}", err.msg);

    let page = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 50)
        .await
        .unwrap();
    let texts: Vec<&str> = page
        .items
        .iter()
        .map(|policy| policy.text.as_str())
        .collect();
    assert_eq!(texts, [seeded]);
}

#[tokio::test]
async fn test_update_policy_rejects_principal_above_stored_length() {
    let (policies, _) = connect_database().await;
    let original = "permit(principal, action, resource);";
    let stored = add_unscoped_policy(&policies, original, 0).await;
    let principal = Principal {
        id: "p".repeat(300),
        info: None,
    };

    let err = policies
        .update_policy(
            stored.id,
            &format!(
                r#"permit(principal == Principal::"{}", action, resource);"#,
                principal.id
            ),
            None,
            Some(&principal),
            None,
            None,
            None,
            0,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap_err();
    assert_eq!(err.kind, StorageErrKind::Constraint, "{}", err.msg);
    assert!(err.msg.contains("`principal`"), "{}", err.msg);
    assert_eq!(
        policies.get_policy_by_id(&stored.id).await.unwrap().text,
        original
    );
}

#[tokio::test]
async fn test_map_policy_write_error_maps_value_too_long_to_constraint() {
    use crate::postgres::map_policy_write_error;

    let client = connect_client().await;
    client
        .batch_execute("CREATE TEMP TABLE value_too_long (value VARCHAR(3))")
        .await
        .unwrap();
    let err = client
        .execute("INSERT INTO value_too_long VALUES ($1)", &[&"abcd"])
        .await
        .unwrap_err();

    let mapped = map_policy_write_error(err, "Failed to insert");
    assert_eq!(mapped.kind, StorageErrKind::Constraint, "{}", mapped.msg);
}

async fn connect_client() -> tokio_postgres::Client {
    let mut config = tokio_postgres::Config::new();
    config
        .host(std::env::var("POSTGRES_HOST").expect("POSTGRES_HOST should be specified."))
        .user(std::env::var("POSTGRES_USER").expect("POSTGRES_USER should be specified."))
        .password(
            std::env::var("POSTGRES_PASSWORD").expect("POSTGRES_PASSWORD should be specified."),
        )
        .dbname(std::env::var("POSTGRES_DBNAME").expect("POSTGRES_DBNAME should be specified."));
    if let Ok(port) = std::env::var("POSTGRES_PORT") {
        config.port(
            port.parse()
                .expect("POSTGRES_PORT should be a port number."),
        );
    }
    let (client, connection) = config.connect(NoTls).await.unwrap();
    tokio::spawn(connection);
    client
}

#[tokio::test]
async fn test_get_policy_by_id_keeps_namespaced_resource_type() {
    let (policies, _) = connect_database().await;

    let text = r#"permit(principal, action, resource == Ns::T::"x");"#;
    let resource = Resource {
        id: "x".to_string(),
        kind: "Ns::T".to_string(),
        data: None,
    };

    let policy = policies
        .add_policy(
            text,
            None,
            None,
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap()
        .policy;
    assert_eq!(policy.resource, Some(resource.clone()));

    let db_policy = policies.get_policy_by_id(&policy.id).await.unwrap();
    assert_eq!(db_policy.resource, Some(resource.clone()));

    let evaluated = policies
        .get_policies(None, None, &[], Some(&resource), &[])
        .await
        .unwrap();
    assert_eq!(evaluated.len(), 1);
    assert_eq!(evaluated[0].resource, Some(resource));
}

#[tokio::test]
async fn test_get_policy_by_id_missing_returns_does_not_exist() {
    let (policies, _) = connect_database().await;

    let result = policies.get_policy_by_id(&i64::MAX).await;
    assert!(
        matches!(
            result,
            Err(StorageErr {
                kind: StorageErrKind::DoesNotExist,
                ..
            })
        ),
        "{result:?}"
    );
}

#[tokio::test]
async fn test_get_policy_for_principal() {
    let (policies, _) = connect_database().await;

    let principal_policy = r#"
        permit(
            principal == Principal::"test-user",
            action == Action::"storage:read",
            resource == File::"/test.data"
        );
    "#;

    let action = new_action();
    let principal = new_principal();
    let resource = new_resource();

    let policy_id = policies
        .add_policy(
            principal_policy,
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await;
    assert!(policy_id.is_ok());
    let policy_id = policy_id.unwrap().policy;
    assert_eq!(policy_id.id, 1);
    assert_eq!(policy_id.text, principal_policy.trim().to_string());
    assert_eq!(policy_id.resource, Some(resource.clone()));
    assert_eq!(policy_id.action, Some(action.clone()));
    assert_eq!(policy_id.principal, Some(principal.clone()));
    assert_eq!(policy_id.created_by, DEFAULT_CREATED_BY.to_string());
    assert!(!policy_id.created_at.is_empty());

    let other_policy = r#"
        permit(
            principal == Principal::"other-user",
            action == Action::"storage:read",
            resource == File::"/test.data"
        );
    "#;
    let policy_id = policies
        .add_policy(
            other_policy,
            Some(&action),
            Some(&Principal {
                id: "other-user".to_string(),
                info: None,
            }),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await;
    assert!(policy_id.is_ok());
    let policy_id = policy_id.unwrap().policy;
    assert_eq!(policy_id.id, 2);
    assert_eq!(policy_id.text, other_policy.trim().to_string());
    assert_eq!(policy_id.resource, Some(resource.clone()));
    assert_eq!(policy_id.action, Some(action.clone()));
    assert_eq!(
        policy_id.principal,
        Some(Principal {
            id: "other-user".to_string(),
            info: None,
        })
    );
    assert_eq!(policy_id.created_by, DEFAULT_CREATED_BY.to_string());
    assert!(!policy_id.created_at.is_empty());

    let result = policies
        .get_policies(Some(&action), Some(&principal), &[], Some(&resource), &[])
        .await;
    assert!(result.is_ok());

    let policies = result.unwrap();
    assert_eq!(combine_policies(&policies), principal_policy.trim());
}

#[tokio::test]
async fn test_get_policy_without_resource() {
    let (policies, _) = connect_database().await;

    let policy = r#"
        permit(
            principal == Principal::"test-user",
            action == Action::"storage:read",
            resource
        ) when {
            resource is File
        };
    "#;

    let action = new_action();
    let principal = new_principal();

    policies
        .add_policy(
            policy,
            Some(&action),
            Some(&principal),
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let resource = new_resource();
    let result = policies
        .get_policies(Some(&action), Some(&principal), &[], Some(&resource), &[])
        .await;
    assert!(result.is_ok());

    let policies = result.unwrap();
    assert_eq!(combine_policies(&policies), policy.trim());
}

#[tokio::test]
async fn test_get_policy_without_principal() {
    let (policies, _) = connect_database().await;

    let policy = r#"
        permit(
            principal,
            action == Action::"storage:read",
            resource
        ) when {
            resource is File &&
            resource.id == "/test.data"
        };
    "#;

    let action = new_action();
    policies
        .add_policy(
            policy,
            Some(&action),
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let resource = new_resource();
    let principal = new_principal();
    let result = policies
        .get_policies(Some(&action), Some(&principal), &[], Some(&resource), &[])
        .await;
    assert!(result.is_ok());

    let policies = result.unwrap();
    assert_eq!(combine_policies(&policies), policy.trim());
}

#[tokio::test]
async fn test_get_policy_without_action() {
    let (policies, _) = connect_database().await;
    let policy = r#"
        permit(
            principal,
            action,
            resource
        ) when {
            principal.groups.contains("admin")
        };
    "#;

    policies
        .add_policy(
            policy,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let action = new_action();
    let resource = new_resource();
    let principal = new_principal();
    let result = policies
        .get_policies(Some(&action), Some(&principal), &[], Some(&resource), &[])
        .await;
    assert!(result.is_ok());

    let policies = result.unwrap();
    assert_eq!(combine_policies(&policies), policy.trim());
}

#[tokio::test]
async fn test_get_policies_paginated() {
    let (policies, _) = connect_database().await;

    let mut batches = vec![];
    for i in 1..=5 {
        let text = format!(
            "permit(\
                principal == Principal::\"test-{i}\", \
                action == Action::\"storage:read\", \
                resource == File::\"/test.data\" \
            );",
        );
        let mut principal = new_principal();
        principal.id = format!("test-{i}");
        let action = new_action();
        let resource = new_resource();
        let canonical_hash = test_canonical_hash(&text);
        batches.push(PolicyDbBatch {
            policy: text,
            action: Some(action),
            principal: Some(principal),
            resource: Some(resource),
            group: None,
            order: 0,
            system: false,
            created_by: DEFAULT_CREATED_BY.to_string(),
            comment: None,
            canonical_hash,
            resource_prefix: None,
        });
    }

    let expected_orders = vec![None; batches.len()];
    policies
        .add_policy_batch(batches, &expected_orders)
        .await
        .unwrap();

    let page = 1;
    let limit = 10;
    let page_result = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, page, limit)
        .await
        .unwrap();
    assert_eq!(page_result.items.len(), 5);

    for policy in page_result.items.iter() {
        let text = format!(
            "permit(\
                principal == Principal::\"test-{}\", \
                action == Action::\"storage:read\", \
                resource == File::\"/test.data\" \
            );",
            policy.id
        );
        assert_eq!(text, policy.text);
    }
}

#[tokio::test]
async fn test_resource_prefix_persistence_and_matching() {
    let (policies, _) = connect_database().await;

    let prefix = Resource {
        id: "https://main/docs/".to_string(),
        kind: "folder".to_string(),
        data: None,
    };
    let text = format!(
        "permit(principal, action, resource in {}::\"{}\");",
        prefix.kind, prefix.id
    );
    let canonical_hash = test_canonical_hash(&text);

    let batches = vec![PolicyDbBatch {
        policy: text,
        action: None,
        principal: None,
        resource: None,
        group: None,
        order: 0,
        system: false,
        created_by: DEFAULT_CREATED_BY.to_string(),
        comment: None,
        canonical_hash,
        resource_prefix: Some(prefix.clone()),
    }];
    policies.add_policy_batch(batches, &[None]).await.unwrap();

    let exact = policies
        .get_policies(None, None, &[], None, std::slice::from_ref(&prefix))
        .await
        .unwrap();
    assert_eq!(exact.len(), 1, "querying the exact prefix must return it");
    assert_eq!(exact[0].resource_prefix, Some(prefix.clone()));

    let ancestors = [
        Resource {
            id: "https://main/".to_string(),
            kind: "folder".to_string(),
            data: None,
        },
        prefix.clone(),
        Resource {
            id: "https://main/docs/reports/".to_string(),
            kind: "folder".to_string(),
            data: None,
        },
    ];
    let descendant = policies
        .get_policies(None, None, &[], None, &ancestors)
        .await
        .unwrap();
    assert_eq!(
        descendant.len(),
        1,
        "a descendant's ancestor set containing the prefix must return it"
    );
    assert_eq!(descendant[0].resource_prefix, Some(prefix.clone()));

    let unrelated = Resource {
        id: "https://other/docs/".to_string(),
        kind: "folder".to_string(),
        data: None,
    };
    let miss = policies
        .get_policies(None, None, &[], None, std::slice::from_ref(&unrelated))
        .await
        .unwrap();
    assert!(
        miss.is_empty(),
        "an unrelated prefix must not match the hierarchy policy"
    );
}

#[tokio::test]
async fn test_get_policies_paginated_with_principal() {
    let (policies, _) = connect_database().await;

    let action = new_action();
    let resource = new_resource();

    let principal = new_principal();
    let policy = "permit(\
            principal == Principal::\"test-user\", \
            action == Action::\"storage:read\", \
            resource == File::\"/test.data\"
        );";
    policies
        .add_policy(
            policy,
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let mut other_user = new_principal();
    other_user.id = "other-user".to_string();

    let other_policy = "permit(\
            principal == Principal::\"other-user\", \
            action == Action::\"storage:read\", \
            resource == File::\"/test.data\"
        );";
    policies
        .add_policy(
            other_policy,
            Some(&action),
            Some(&other_user),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let global_policy = "permit(principal, action, resource);";
    policies
        .add_policy(
            global_policy,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let page_result = policies
        .get_policies_paginated(
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            &[],
            None,
            None,
            1,
            10,
        )
        .await
        .unwrap();
    assert_eq!(page_result.items.len(), 1);

    assert_eq!(page_result.items[0].id, 1);
    assert_eq!(page_result.items[0].action, Some(action));
    assert_eq!(page_result.items[0].principal, Some(principal));
    assert_eq!(page_result.items[0].resource, Some(resource));
    assert_eq!(page_result.items[0].text, policy.to_string());
    assert_eq!(
        page_result.items[0].created_by,
        DEFAULT_CREATED_BY.to_string()
    );
    assert!(!page_result.items[0].created_at.is_empty());
}

#[tokio::test]
async fn test_get_policies_paginated_with_action() {
    let (policies, _) = connect_database().await;

    let action = new_action();
    let resource = new_resource();

    let principal = new_principal();
    let policy = "permit(\
            principal == Principal::\"test-user\", \
            action == Action::\"storage:read\", \
            resource == File::\"/test.data\"
        );";
    policies
        .add_policy(
            policy,
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let mut other_action = new_action();
    other_action.name = "write".to_string();

    let other_policy = "permit(\
            principal == Principal::\"test-user\", \
            action == Action::\"storage:write\", \
            resource == File::\"/test.data\"
        );";
    policies
        .add_policy(
            other_policy,
            Some(&other_action),
            Some(&principal),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let global_policy = "permit(principal, action, resource);";
    policies
        .add_policy(
            global_policy,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let page_result = policies
        .get_policies_paginated(
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            &[],
            None,
            None,
            1,
            10,
        )
        .await
        .unwrap();
    assert_eq!(page_result.items.len(), 1);

    assert_eq!(page_result.items[0].id, 1);
    assert_eq!(page_result.items[0].action, Some(action));
    assert_eq!(page_result.items[0].principal, Some(principal));
    assert_eq!(page_result.items[0].resource, Some(resource));
    assert_eq!(page_result.items[0].text, policy.to_string());
    assert_eq!(
        page_result.items[0].created_by,
        DEFAULT_CREATED_BY.to_string()
    );
    assert!(!page_result.items[0].created_at.is_empty());
}

#[tokio::test]
async fn test_get_policies_paginated_with_resource() {
    let (policies, _) = connect_database().await;

    let action = new_action();
    let resource = new_resource();

    let principal = new_principal();
    let policy = "permit(\
            principal == Principal::\"test-user\", \
            action == Action::\"storage:read\", \
            resource == File::\"/test.data\"
        );";
    policies
        .add_policy(
            policy,
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let mut other_resource = new_resource();
    other_resource.id = "scene.usd".to_string();

    let other_policy = "permit(\
            principal == Principal::\"test-user\", \
            action == Action::\"storage:write\", \
            resource == File::\"/test.data\"
        );";
    policies
        .add_policy(
            other_policy,
            Some(&action),
            Some(&principal),
            None,
            Some(&other_resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let global_policy = "permit(principal, action, resource);";
    policies
        .add_policy(
            global_policy,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let page_result = policies
        .get_policies_paginated(
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            &[],
            None,
            None,
            1,
            10,
        )
        .await
        .unwrap();
    assert_eq!(page_result.items.len(), 1);

    assert_eq!(page_result.items[0].id, 1);
    assert_eq!(page_result.items[0].action, Some(action));
    assert_eq!(page_result.items[0].principal, Some(principal));
    assert_eq!(page_result.items[0].resource, Some(resource));
    assert_eq!(page_result.items[0].text, policy.to_string());
    assert_eq!(
        page_result.items[0].created_by,
        DEFAULT_CREATED_BY.to_string()
    );
    assert!(!page_result.items[0].created_at.is_empty());
}

#[tokio::test]
async fn test_get_policies_paginated_invalid_page() {
    let (policies, _) = connect_database().await;
    let result = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, -1, 10)
        .await;
    match result {
        Err(StorageErr {
            kind: StorageErrKind::InvalidPagination,
            msg,
        }) => {
            assert_eq!(&msg, "`page` must be at least 1.");
        }
        result => panic!("{:?}", result),
    }
}

#[tokio::test]
async fn test_get_policies_paginated_invalid_limit() {
    let (policies, _) = connect_database().await;

    let result = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 0)
        .await;
    match result {
        Err(StorageErr {
            kind: StorageErrKind::InvalidPagination,
            msg,
        }) => {
            assert_eq!(&msg, "`limit` must be between 1 and 50.");
        }
        result => panic!("{:?}", result),
    }

    let result = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 100)
        .await;
    match result {
        Err(StorageErr {
            kind: StorageErrKind::InvalidPagination,
            msg,
        }) => {
            assert_eq!(&msg, "`limit` must be between 1 and 50.");
        }
        result => panic!("{:?}", result),
    }
}

#[tokio::test]
async fn test_remove_policy() {
    let (policies, _) = connect_database().await;
    let text = r#"
        permit(
            principal,
            action,
            resource
        ) when {
            principal.groups.contains("admin")
        };
    "#;

    let policy = policies
        .add_policy(
            text,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap()
        .policy;
    policies
        .remove_policy(&policy.id, policy.order)
        .await
        .unwrap();

    let action = new_action();
    let resource = new_resource();
    let principal = new_principal();
    let result = policies
        .get_policies(Some(&action), Some(&principal), &[], Some(&resource), &[])
        .await
        .unwrap();

    assert_eq!(result.len(), 0);
}

#[tokio::test]
async fn test_get_meta() {
    let (_, meta) = connect_database().await;
    let action = new_action();
    let resource = new_resource();

    let service_meta = new_service_meta(&action.service);
    meta.set_service_meta(&service_meta).await.unwrap();

    let resource_meta = new_resource_meta(&action.service, &resource);
    meta.set_resource_type_meta(&resource_meta).await.unwrap();

    let result = meta.get_meta(&action, Some(&resource)).await.unwrap();
    assert_eq!(
        result,
        Meta {
            service: service_meta,
            resource: resource_meta,
        }
    );
}

#[tokio::test]
async fn test_get_resource_types() {
    let (_, meta) = connect_database().await;
    let service = "storage";

    let resource_types = vec![
        ResourceTypeMeta {
            service: service.to_string(),
            kind: "File".to_string(),
            evaluation_priority: EvaluationPriority::Permit,
            parent_type: None,
        },
        ResourceTypeMeta {
            service: service.to_string(),
            kind: "Folder".to_string(),
            evaluation_priority: EvaluationPriority::Forbid,
            parent_type: None,
        },
        ResourceTypeMeta {
            service: service.to_string(),
            kind: "Bucket".to_string(),
            evaluation_priority: EvaluationPriority::Permit,
            parent_type: None,
        },
    ];

    for resource_type in &resource_types {
        meta.set_resource_type_meta(resource_type).await.unwrap();
    }

    let result = meta.get_service_resource_types(service).await.unwrap();
    assert_eq!(result.len(), resource_types.len());

    let mut result = result;
    result.sort_by(|a, b| a.kind.cmp(&b.kind));
    let mut expected = resource_types;
    expected.sort_by(|a, b| a.kind.cmp(&b.kind));

    for (actual, expected) in result.iter().zip(expected.iter()) {
        assert_eq!(actual.service, expected.service);
        assert_eq!(actual.kind, expected.kind);
        assert_eq!(actual.evaluation_priority, expected.evaluation_priority);
    }
}

#[tokio::test]
async fn test_get_default_meta() {
    let (_, meta) = connect_database().await;
    let action = new_action();
    let resource = new_resource();

    let result = meta.get_meta(&action, Some(&resource)).await.unwrap();
    assert_eq!(
        result,
        Meta {
            service: default_service_meta(&action.service),
            resource: ResourceTypeMeta::new(&action.service, &resource.kind),
        }
    );
}

#[tokio::test]
async fn test_get_meta_without_resource_meta() {
    let (_, meta) = connect_database().await;
    let action = new_action();
    let resource = new_resource();

    let service_meta = new_service_meta(&action.service);
    meta.set_service_meta(&service_meta).await.unwrap();

    let result = meta.get_meta(&action, Some(&resource)).await.unwrap();
    assert_eq!(
        result,
        Meta {
            service: service_meta,
            resource: ResourceTypeMeta::new(&action.service, &resource.kind),
        }
    );
}

#[tokio::test]
async fn test_get_meta_with_multiple_resource_meta() {
    let (_, meta) = connect_database().await;
    let action = new_action();

    let service_meta = new_service_meta(&action.service);
    meta.set_service_meta(&service_meta).await.unwrap();

    let mut folder = new_resource();
    folder.kind = "Folder".to_string();

    meta.set_resource_type_meta(&ResourceTypeMeta {
        service: action.service.clone(),
        kind: "Folder".to_string(),
        evaluation_priority: EvaluationPriority::Permit,
        parent_type: None,
    })
    .await
    .unwrap();

    let mut file = new_resource();
    file.kind = "File".to_string();

    meta.set_resource_type_meta(&ResourceTypeMeta {
        service: action.service.clone(),
        kind: "File".to_string(),
        evaluation_priority: EvaluationPriority::Permit,
        parent_type: None,
    })
    .await
    .unwrap();

    let result = meta.get_meta(&action, Some(&file)).await.unwrap();
    assert_eq!(
        result,
        Meta {
            service: service_meta.clone(),
            resource: ResourceTypeMeta {
                service: action.service.clone(),
                kind: file.kind.clone(),
                evaluation_priority: EvaluationPriority::Permit,
                parent_type: None,
            }
        }
    );

    let result = meta.get_meta(&action, Some(&folder)).await.unwrap();
    assert_eq!(
        result,
        Meta {
            service: service_meta.clone(),
            resource: ResourceTypeMeta {
                service: action.service.clone(),
                kind: folder.kind.clone(),
                evaluation_priority: EvaluationPriority::Permit,
                parent_type: None,
            }
        }
    );

    let result = meta.get_meta(&action, None).await.unwrap();
    assert_eq!(
        result,
        Meta {
            service: service_meta.clone(),
            resource: ResourceTypeMeta {
                service: action.service.clone(),
                kind: String::new(),
                evaluation_priority: EvaluationPriority::default(),
                parent_type: None,
            }
        }
    );
}

#[tokio::test]
async fn test_get_meta_with_unregistered_resource_type() {
    let (_, meta) = connect_database().await;
    let action = new_action();
    let resource = new_resource();

    let service_meta = new_service_meta(&action.service);
    meta.set_service_meta(&service_meta).await.unwrap();

    meta.set_resource_type_meta(&ResourceTypeMeta {
        service: action.service.clone(),
        kind: "Folder".to_string(),
        evaluation_priority: EvaluationPriority::Permit,
        parent_type: None,
    })
    .await
    .unwrap();

    let result = meta.get_meta(&action, Some(&resource)).await.unwrap();
    assert_eq!(
        result,
        Meta {
            service: service_meta,
            resource: ResourceTypeMeta::new(&action.service, &resource.kind),
        }
    );
}

#[tokio::test]
async fn test_get_meta_without_service_meta() {
    let (_, meta) = connect_database().await;
    let action = new_action();
    let resource = new_resource();

    let resource_meta = new_resource_meta(&action.service, &resource);
    meta.set_resource_type_meta(&resource_meta).await.unwrap();

    let result = meta.get_meta(&action, Some(&resource)).await.unwrap();
    assert_eq!(
        result,
        Meta {
            service: default_service_meta(&action.service),
            resource: resource_meta,
        }
    );
}

#[tokio::test]
async fn test_delete_resource_meta() {
    let (_, meta) = connect_database().await;
    let action = new_action();
    let resource = new_resource();

    let resource_meta = new_resource_meta(&action.service, &resource);
    meta.set_resource_type_meta(&resource_meta).await.unwrap();
    meta.delete_resource_type_meta(&action.service, &resource.kind)
        .await
        .unwrap();

    let result = meta
        .get_resource_type(&action.service, &resource.kind)
        .await
        .unwrap();
    assert_eq!(
        result,
        ResourceTypeMeta::new(&action.service, &resource.kind)
    );
}

#[tokio::test]
async fn test_delete_service_meta() {
    let (_, meta) = connect_database().await;
    let action = new_action();

    let service_meta = new_service_meta(&action.service);
    meta.set_service_meta(&service_meta).await.unwrap();
    meta.delete_service_meta(&action.service).await.unwrap();

    let result = meta.get_service_meta(&action.service).await.unwrap();
    assert_eq!(result, default_service_meta(&action.service));
}

#[tokio::test]
async fn test_get_services() {
    let (_, meta) = connect_database().await;

    let services = vec![
        ServiceMeta {
            service: "storage".to_string(),
            id_claim: "email".to_string(),
        },
        ServiceMeta {
            service: "compute".to_string(),
            id_claim: "sub".to_string(),
        },
        ServiceMeta {
            service: "network".to_string(),
            id_claim: "username".to_string(),
        },
    ];
    for service in &services {
        meta.set_service_meta(service).await.unwrap();
    }

    let result = meta.get_services().await.unwrap();
    assert_eq!(result.len(), services.len());

    let mut result = result;
    result.sort_by(|a, b| a.service.cmp(&b.service));
    let mut expected = services;
    expected.sort_by(|a, b| a.service.cmp(&b.service));

    for (actual, expected) in result.iter().zip(expected.iter()) {
        assert_eq!(actual.service, expected.service);
        assert_eq!(actual.id_claim, expected.id_claim);
    }
}

#[tokio::test]
async fn test_get_service_actions() {
    let (_, meta) = connect_database().await;
    let service = "storage";
    let action_name = "read";

    let action = meta.set_service_action(service, action_name).await.unwrap();
    assert_eq!(action.service, service);
    assert_eq!(action.name, action_name);

    let actions = meta.get_service_actions(service).await.unwrap();
    assert_eq!(actions.len(), 1);
    assert_eq!(actions[0], action);
}

#[tokio::test]
async fn test_set_multiple_service_actions() {
    let (_, meta) = connect_database().await;
    let service = "storage";
    let action_names = vec!["read", "write", "delete"];

    for action_name in &action_names {
        meta.set_service_action(service, action_name).await.unwrap();
    }

    let actions = meta.get_service_actions(service).await.unwrap();
    assert_eq!(actions.len(), action_names.len());

    let mut actual_actions: Vec<String> = actions.iter().map(|a| a.name.clone()).collect();
    actual_actions.sort();
    let mut expected_actions = action_names.clone();
    expected_actions.sort();

    assert_eq!(actual_actions, expected_actions);
}

#[tokio::test]
async fn test_delete_service_action() {
    let (_, meta) = connect_database().await;
    let service = "storage";
    let action_name = "read";

    meta.set_service_action(service, action_name).await.unwrap();
    meta.delete_service_action(service, action_name)
        .await
        .unwrap();

    let actions = meta.get_service_actions(service).await.unwrap();
    assert_eq!(actions.len(), 0);
}

#[tokio::test]
async fn test_delete_unknown_action() {
    let (_, meta) = connect_database().await;
    let service = "storage";
    let action_name = "unknown";

    meta.delete_service_action(service, action_name)
        .await
        .unwrap();

    let actions = meta.get_service_actions(service).await.unwrap();
    assert_eq!(actions.len(), 0);
}

#[tokio::test]
async fn test_set_duplicate_service_action() {
    let (_, meta) = connect_database().await;
    let service = "storage";
    let action_name = "read";

    let action1 = meta.set_service_action(service, action_name).await.unwrap();
    let action2 = meta.set_service_action(service, action_name).await.unwrap();

    assert_eq!(action1, action2);

    let actions = meta.get_service_actions(service).await.unwrap();
    assert_eq!(actions.len(), 1);
    assert_eq!(actions[0], action1);
}

#[tokio::test]
async fn test_replace_service_actions() {
    let (_, meta) = connect_database().await;
    let service = "storage";

    let initial_actions = vec!["read", "write", "delete"];
    for action in &initial_actions {
        meta.set_service_action(service, action).await.unwrap();
    }

    let actions = meta.get_service_actions(service).await.unwrap();
    assert_eq!(actions.len(), initial_actions.len());

    // Replace with new set of actions
    let new_actions = vec![
        Action {
            service: service.to_string(),
            name: "create".to_string(),
        },
        Action {
            service: service.to_string(),
            name: "update".to_string(),
        },
    ];

    meta.replace_service_actions(service, new_actions.clone())
        .await
        .unwrap();

    // Verify old actions are gone and new ones are set
    let actions = meta.get_service_actions(service).await.unwrap();
    assert_eq!(actions.len(), new_actions.len());

    let mut actual_actions: Vec<String> = actions.iter().map(|a| a.name.clone()).collect();
    actual_actions.sort();
    let mut expected_actions: Vec<String> = new_actions.iter().map(|a| a.name.clone()).collect();
    expected_actions.sort();

    assert_eq!(actual_actions, expected_actions);
}

#[tokio::test]
async fn test_replace_service_actions_empty() {
    let (_, meta) = connect_database().await;
    let service = "storage";

    let initial_actions = vec!["read", "write", "delete"];
    for action in &initial_actions {
        meta.set_service_action(service, action).await.unwrap();
    }

    meta.replace_service_actions(service, vec![]).await.unwrap();

    let actions = meta.get_service_actions(service).await.unwrap();
    assert_eq!(actions.len(), 0);
}

#[tokio::test]
async fn test_replace_service_actions_failure_keeps_previous_actions() {
    let (_, meta) = connect_database().await;
    let service = "storage";

    for action in ["read", "write"] {
        meta.set_service_action(service, action).await.unwrap();
    }

    let action = |name: &str| Action {
        service: service.to_string(),
        name: name.to_string(),
    };
    let duplicate = vec![action("get"), action("get")];
    let too_long = vec![action("create"), action(&"a".repeat(256))];

    for replacement in [duplicate, too_long] {
        meta.replace_service_actions(service, replacement)
            .await
            .unwrap_err();

        let mut names: Vec<String> = meta
            .get_service_actions(service)
            .await
            .unwrap()
            .into_iter()
            .map(|a| a.name)
            .collect();
        names.sort();
        assert_eq!(names, vec!["read", "write"]);
    }
}

#[tokio::test]
async fn test_replace_resource_types() {
    let (_, meta) = connect_database().await;
    let service = "storage";

    let initial_types = vec![
        ResourceTypeMeta {
            service: service.to_string(),
            kind: "File".to_string(),
            evaluation_priority: EvaluationPriority::Permit,
            parent_type: None,
        },
        ResourceTypeMeta {
            service: service.to_string(),
            kind: "Folder".to_string(),
            evaluation_priority: EvaluationPriority::Forbid,
            parent_type: None,
        },
    ];

    for resource_type in &initial_types {
        meta.set_resource_type_meta(resource_type).await.unwrap();
    }

    let types = meta.get_service_resource_types(service).await.unwrap();
    assert_eq!(types.len(), initial_types.len());

    // Replace with new set of resource types
    let new_types = vec![
        ResourceTypeMeta {
            service: service.to_string(),
            kind: "Bucket".to_string(),
            evaluation_priority: EvaluationPriority::Permit,
            parent_type: None,
        },
        ResourceTypeMeta {
            service: service.to_string(),
            kind: "Object".to_string(),
            evaluation_priority: EvaluationPriority::Forbid,
            parent_type: None,
        },
    ];

    meta.replace_resource_types(service, new_types.clone())
        .await
        .unwrap();

    // Verify old types are gone and new ones are set
    let types = meta.get_service_resource_types(service).await.unwrap();
    assert_eq!(types.len(), new_types.len());

    let mut actual_types: Vec<(String, EvaluationPriority)> = types
        .iter()
        .map(|t| (t.kind.clone(), t.evaluation_priority.clone()))
        .collect();
    actual_types.sort_by(|a, b| a.0.cmp(&b.0));

    let mut expected_types: Vec<(String, EvaluationPriority)> = new_types
        .iter()
        .map(|t| (t.kind.clone(), t.evaluation_priority.clone()))
        .collect();
    expected_types.sort_by(|a, b| a.0.cmp(&b.0));

    assert_eq!(actual_types, expected_types);
}

#[tokio::test]
async fn test_replace_resource_types_empty() {
    let (_, meta) = connect_database().await;
    let service = "storage";

    let initial_types = vec![
        ResourceTypeMeta {
            service: service.to_string(),
            kind: "File".to_string(),
            evaluation_priority: EvaluationPriority::Permit,
            parent_type: None,
        },
        ResourceTypeMeta {
            service: service.to_string(),
            kind: "Folder".to_string(),
            evaluation_priority: EvaluationPriority::Forbid,
            parent_type: None,
        },
    ];

    for resource_type in &initial_types {
        meta.set_resource_type_meta(resource_type).await.unwrap();
    }

    meta.replace_resource_types(service, vec![]).await.unwrap();

    let types = meta.get_service_resource_types(service).await.unwrap();
    assert_eq!(types.len(), 0);
}

#[tokio::test]
async fn test_get_resource_type_by_kind_returns_single_owner() {
    let (_, meta) = connect_database().await;

    let resource_meta = ResourceTypeMeta {
        service: "storage".to_string(),
        kind: "Object".to_string(),
        evaluation_priority: EvaluationPriority::Permit,
        parent_type: Some("Folder".to_string()),
    };
    meta.set_resource_type_meta(&resource_meta).await.unwrap();

    let resolved = meta
        .get_resource_type_by_kind("Object")
        .await
        .unwrap()
        .expect("registered kind resolves");
    assert_eq!(resolved.service, "storage");
    assert_eq!(resolved.kind, "Object");
    assert_eq!(resolved.parent_type.as_deref(), Some("Folder"));
    assert_eq!(resolved.evaluation_priority, EvaluationPriority::Permit);

    let missing = meta.get_resource_type_by_kind("Unknown").await.unwrap();
    assert!(missing.is_none());
}

#[tokio::test]
async fn test_set_resource_type_meta_cross_service_conflict() {
    let (_, meta) = connect_database().await;

    meta.set_resource_type_meta(&ResourceTypeMeta {
        service: "storage".to_string(),
        kind: "Widget".to_string(),
        evaluation_priority: EvaluationPriority::Forbid,
        parent_type: None,
    })
    .await
    .unwrap();

    let err = meta
        .set_resource_type_meta(&ResourceTypeMeta {
            service: "billing".to_string(),
            kind: "Widget".to_string(),
            evaluation_priority: EvaluationPriority::Forbid,
            parent_type: None,
        })
        .await
        .expect_err("cross-service duplicate kind must conflict");
    assert_eq!(err.kind, StorageErrKind::Conflict);

    // The original owner is unchanged.
    let resolved = meta
        .get_resource_type_by_kind("Widget")
        .await
        .unwrap()
        .expect("kind still resolves to its owner");
    assert_eq!(resolved.service, "storage");
}

#[tokio::test]
async fn test_replace_resource_types_conflict_rolls_back() {
    let (_, meta) = connect_database().await;

    meta.set_resource_type_meta(&ResourceTypeMeta {
        service: "storage".to_string(),
        kind: "Shared".to_string(),
        evaluation_priority: EvaluationPriority::Forbid,
        parent_type: None,
    })
    .await
    .unwrap();

    let billing_types = vec![
        ResourceTypeMeta {
            service: "billing".to_string(),
            kind: "Invoice".to_string(),
            evaluation_priority: EvaluationPriority::Forbid,
            parent_type: None,
        },
        ResourceTypeMeta {
            service: "billing".to_string(),
            kind: "Account".to_string(),
            evaluation_priority: EvaluationPriority::Permit,
            parent_type: None,
        },
    ];
    for resource_type in &billing_types {
        meta.set_resource_type_meta(resource_type).await.unwrap();
    }

    // Replacing with a set that steals another service's kind must fail and
    // leave billing's original resource types intact (transactional rollback).
    let err = meta
        .replace_resource_types(
            "billing",
            vec![
                ResourceTypeMeta {
                    service: "billing".to_string(),
                    kind: "Report".to_string(),
                    evaluation_priority: EvaluationPriority::Forbid,
                    parent_type: None,
                },
                ResourceTypeMeta {
                    service: "billing".to_string(),
                    kind: "Shared".to_string(),
                    evaluation_priority: EvaluationPriority::Forbid,
                    parent_type: None,
                },
            ],
        )
        .await
        .expect_err("replace stealing another service's kind must conflict");
    assert_eq!(err.kind, StorageErrKind::Conflict);

    let mut kinds: Vec<String> = meta
        .get_service_resource_types("billing")
        .await
        .unwrap()
        .into_iter()
        .map(|t| t.kind)
        .collect();
    kinds.sort();
    assert_eq!(kinds, vec!["Account".to_string(), "Invoice".to_string()]);
}

fn resource_type_config(kind: &str) -> crate::MetadataResourceTypeConfig {
    crate::MetadataResourceTypeConfig {
        kind: kind.to_string(),
        evaluation_priority: EvaluationPriority::Forbid,
        parent_type: None,
    }
}

fn service_config(name: &str, kinds: &[&str]) -> crate::MetadataServiceConfig {
    crate::MetadataServiceConfig {
        name: name.to_string(),
        principal: crate::MetadataPrincipalConfig::default(),
        actions: Vec::new(),
        resource_types: kinds.iter().map(|k| resource_type_config(k)).collect(),
    }
}

#[test]
fn test_validate_unique_resource_types_accepts_distinct_kinds() {
    let config = crate::MetadataConfig {
        services: vec![
            service_config("storage", &["File", "Folder"]),
            service_config("billing", &["Invoice"]),
        ],
    };
    assert!(config.validate_unique_resource_types().is_ok());
}

#[test]
fn test_validate_unique_resource_types_rejects_cross_service_duplicate() {
    let config = crate::MetadataConfig {
        services: vec![
            service_config("storage", &["File", "Shared"]),
            service_config("billing", &["Shared"]),
        ],
    };
    let err = config
        .validate_unique_resource_types()
        .expect_err("duplicate kind across services must be rejected");
    assert!(
        err.contains("Shared"),
        "error should name the conflict: {err}"
    );
}

#[test]
fn test_validate_names_accepts_names_the_api_accepts() {
    let config: crate::MetadataConfig = serde_norway::from_str(
        r#"
services:
  - name: "storage-service"
    principal:
      idClaim: "email"
    actions: ["read", "consume-all-storage-create-events", "meta:read"]
    resourceTypes:
      - type: "object"
        parentType: "folder"
      - type: "Ns::MetadataNamespace"
"#,
    )
    .unwrap();
    assert_eq!(config.validate_names(), Ok(()));
}

#[test]
fn test_validate_names_rejects_names_the_api_rejects() {
    let long_claim = "c".repeat(256);
    for (yaml, expected) in [
        (
            r#"services: [{ name: "a:b" }]"#.to_string(),
            "service 'a:b' has an invalid name or idClaim: ",
        ),
        (
            format!(r#"services: [{{ name: "svc", principal: {{ idClaim: "{long_claim}" }} }}]"#),
            "service 'svc' has an invalid name or idClaim: ",
        ),
        (
            r#"services: [{ name: "svc", actions: ["bad name"] }]"#.to_string(),
            "service 'svc' has an invalid action 'bad name': ",
        ),
        (
            r#"services: [{ name: "svc", resourceTypes: [{ type: "my-type" }] }]"#.to_string(),
            "service 'svc' has an invalid resource type 'my-type': ",
        ),
        (
            r#"services: [{ name: "svc", resourceTypes: [{ type: "if" }] }]"#.to_string(),
            "service 'svc' has an invalid resource type 'if': ",
        ),
        (
            r#"services: [{ name: "svc", resourceTypes: [{ type: "object", parentType: "my-folder" }] }]"#
                .to_string(),
            "service 'svc' has an invalid resource type 'object': ",
        ),
        (
            r#"services: [{ name: "svc", resourceTypes: [{ type: "object", parentType: "in" }] }]"#
                .to_string(),
            "service 'svc' has an invalid resource type 'object': parent_type: not a valid Cedar entity type name",
        ),
    ] {
        let config: crate::MetadataConfig = serde_norway::from_str(&yaml).unwrap();
        let err = config.validate().unwrap_err();
        assert!(err.starts_with(expected), "{yaml}: {err}");
    }
}

#[test]
fn test_validate_rejects_resource_type_registered_by_two_services() {
    let config = crate::MetadataConfig {
        services: vec![
            service_config("storage", &["File", "Shared"]),
            service_config("billing", &["Shared"]),
        ],
    };
    let err = config.validate().unwrap_err();
    assert!(err.contains("globally unique"), "{err}");
    assert!(err.contains("Shared"), "{err}");
}

#[tokio::test]
async fn test_config_file_set_system_metadata_rejects_invalid_names() {
    let path = write_config_file(STORAGE_METADATA_YAML).await;
    let metadata = ConfigFileMetadataStorage::new(path, "sub".to_string());
    metadata.initialize().await.unwrap();
    let before = loaded_services(&metadata).await;

    let err = metadata
        .set_system_metadata(crate::MetadataConfig {
            services: vec![service_config("a:b", &[])],
        })
        .await
        .unwrap_err();
    assert_eq!(err.kind, StorageErrKind::Internal);
    assert!(
        err.msg
            .starts_with("Invalid system metadata: service 'a:b' has an invalid name or idClaim: "),
        "{}",
        err.msg
    );
    assert_eq!(loaded_services(&metadata).await, before);
}

#[tokio::test]
async fn test_config_file_metadata_storage_rejects_invalid_names() {
    let path = write_config_file(
        r#"
services:
  - name: "storage"
    resourceTypes:
      - type: "my-type"
"#,
    )
    .await;
    let metadata = ConfigFileMetadataStorage::new(path, "sub".to_string());
    let err = metadata.initialize().await.unwrap_err();
    assert_eq!(err.kind, StorageErrKind::Internal);
    assert!(
        err.msg
            .contains("service 'storage' has an invalid resource type 'my-type': "),
        "{}",
        err.msg
    );
}

#[tokio::test]
async fn test_set_system_metadata_accepts_names_at_column_limit() {
    let (_, meta) = connect_database().await;
    let name = "s".repeat(255);
    let mut service = service_config(&name, &[&"t".repeat(255)]);
    service.principal.id_claim = "c".repeat(255);
    service.actions = vec!["a".repeat(255)];

    meta.set_system_metadata(crate::MetadataConfig {
        services: vec![service],
    })
    .await
    .unwrap();

    assert_eq!(
        meta.get_service_meta(&name).await.unwrap().id_claim,
        "c".repeat(255)
    );
}

#[tokio::test]
async fn test_set_system_metadata_rejects_names_longer_than_columns() {
    let (_, meta) = connect_database().await;
    let mut service = service_config("storage", &["File"]);
    service.actions = vec!["read".to_string(), "a".repeat(256)];

    let err = meta
        .set_system_metadata(crate::MetadataConfig {
            services: vec![service],
        })
        .await
        .expect_err("an action longer than the column must be rejected");

    assert_eq!(err.kind, StorageErrKind::Constraint);
    assert!(
        err.msg.contains("storage") && err.msg.contains("action"),
        "error should name the service and field: {}",
        err.msg
    );
}

#[tokio::test]
async fn test_initialize_widens_metadata_columns_created_by_older_releases() {
    let (schema, pool) = create_legacy_metadata_schema().await;
    pool.get()
        .await
        .unwrap()
        .execute(
            "INSERT INTO metadata_services (service, id_claim) VALUES ('storage', 'email')",
            &[],
        )
        .await
        .unwrap();

    let meta = schema_metadata_storage(&pool);
    meta.initialize().await.unwrap();

    assert_eq!(
        metadata_column_lengths(&pool).await,
        widened_column_lengths()
    );
    assert_eq!(
        meta.get_service_meta("storage").await.unwrap().id_claim,
        "email"
    );

    let long = ServiceMeta {
        service: "s".repeat(255),
        id_claim: "c".repeat(255),
    };
    meta.set_service_meta(&long).await.unwrap();
    meta.initialize().await.unwrap();
    assert_eq!(meta.get_service_meta(&long.service).await.unwrap(), long);

    drop_schema(&pool, &schema).await;
}

/// Creates a schema with the metadata tables as older releases created them,
/// and returns its name with a pool whose connections use that schema.
async fn create_legacy_metadata_schema() -> (String, Arc<dyn ConnectionPool>) {
    let (schema, pool) = create_private_schema("perm_legacy_metadata").await;

    pool.get()
        .await
        .unwrap()
        .batch_execute(&format!(
            r#"CREATE TABLE {schema}.metadata_resource_types (
                   service VARCHAR(100) NOT NULL,
                   type VARCHAR(100) NOT NULL,
                   evaluation_priority VARCHAR(30) NOT NULL,
                   system BOOLEAN NOT NULL DEFAULT FALSE,
                   parent_type VARCHAR(100) NULL,
                   PRIMARY KEY(service, type)
               );
               CREATE TABLE {schema}.metadata_services (
                   service VARCHAR(100) NOT NULL PRIMARY KEY,
                   id_claim VARCHAR(20) NOT NULL,
                   system BOOLEAN NOT NULL DEFAULT FALSE
               );
               CREATE TABLE {schema}.metadata_actions (
                   service VARCHAR(100) NOT NULL,
                   action VARCHAR(100) NOT NULL,
                   system BOOLEAN NOT NULL DEFAULT FALSE,
                   PRIMARY KEY(service, action)
               );
               CREATE UNIQUE INDEX ux_metadata_resource_types_type
                   ON {schema}.metadata_resource_types (type);"#
        ))
        .await
        .unwrap();

    (schema, pool)
}

/// Creates an empty schema and returns its name with a pool whose connections
/// use it, so that tables in it are shared between connections.
async fn create_private_schema(prefix: &str) -> (String, Arc<dyn ConnectionPool>) {
    let schema = format!(
        "{prefix}_{}",
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    );

    let mut pg_config = test_pg_config();
    pg_config.options = Some(format!("-c search_path={schema}"));
    let pool: Arc<dyn ConnectionPool> = Arc::new(DirectPool::new(Arc::new(
        pg_config
            .create_pool(Some(PgRuntime::Tokio1), NoTls)
            .unwrap(),
    )));

    pool.get()
        .await
        .unwrap()
        .batch_execute(&format!("CREATE SCHEMA {schema}"))
        .await
        .unwrap();

    (schema, pool)
}

fn schema_metadata_storage(pool: &Arc<dyn ConnectionPool>) -> PostgresMetadataStorage {
    PostgresMetadataStorage::new(
        pool.clone(),
        POSTGRES_RUNTIME.clone(),
        "private",
        PostgresDatabaseOptions { temporary: false },
        DEFAULT_ID_CLAIM.to_string(),
    )
}

async fn metadata_column_lengths(pool: &Arc<dyn ConnectionPool>) -> Vec<(String, i32)> {
    pool.get()
        .await
        .unwrap()
        .query(
            r#"SELECT table_name::text || '.' || column_name::text, character_maximum_length::int4
               FROM information_schema.columns
               WHERE table_schema = current_schema()
                 AND column_name::text <> 'evaluation_priority'
                 AND character_maximum_length IS NOT NULL
               ORDER BY 1"#,
            &[],
        )
        .await
        .unwrap()
        .iter()
        .map(|row| (row.get(0), row.get(1)))
        .collect()
}

/// Lists the metadata name columns with the expected widths of the actions,
/// resource-type and service-name columns, and of `id_claim`.
fn widened_column_lengths() -> Vec<(String, i32)> {
    [
        "metadata_actions.action",
        "metadata_actions.service",
        "metadata_resource_types.parent_type",
        "metadata_resource_types.service",
        "metadata_resource_types.type",
        "metadata_services.id_claim",
        "metadata_services.service",
    ]
    .into_iter()
    .map(|column| (column.to_string(), 255))
    .collect()
}

async fn drop_schema(pool: &Arc<dyn ConnectionPool>, schema: &str) {
    pool.get()
        .await
        .unwrap()
        .batch_execute(&format!("DROP SCHEMA {schema} CASCADE"))
        .await
        .unwrap();
}

#[tokio::test]
async fn test_replace_service_actions_waits_for_concurrent_writer() {
    let (schema, pool) = create_private_schema("perm_metadata_replace_actions").await;
    let meta = Arc::new(schema_metadata_storage(&pool));
    meta.initialize().await.unwrap();
    for name in ["read", "write"] {
        meta.set_service_action("storage", name).await.unwrap();
    }

    let mut writer = pool.get().await.unwrap();
    let tx = writer.transaction().await.unwrap();
    tx.batch_execute(
        "DELETE FROM metadata_actions WHERE service = 'storage';
         INSERT INTO metadata_actions (service, action) VALUES ('storage', 'get'), ('storage', 'list')",
    )
    .await
    .unwrap();

    let replace = tokio::spawn({
        let meta = meta.clone();
        async move {
            let action = |name: &str| Action {
                service: "storage".to_string(),
                name: name.to_string(),
            };
            meta.replace_service_actions("storage", vec![action("get"), action("put")])
                .await
        }
    });
    wait_for_table_lock_request(&pool, "metadata_actions").await;
    tx.commit().await.unwrap();
    replace.await.unwrap().unwrap();

    let mut names: Vec<String> = meta
        .get_service_actions("storage")
        .await
        .unwrap()
        .into_iter()
        .map(|action| action.name)
        .collect();
    names.sort();
    assert_eq!(names, vec!["get", "put"]);

    drop_schema(&pool, &schema).await;
}

#[tokio::test]
async fn test_replace_resource_types_waits_for_concurrent_writer() {
    let (schema, pool) = create_private_schema("perm_metadata_replace_types").await;
    let meta = Arc::new(schema_metadata_storage(&pool));
    meta.initialize().await.unwrap();
    meta.set_resource_type_meta(&ResourceTypeMeta::new("storage", "folder"))
        .await
        .unwrap();

    let mut writer = pool.get().await.unwrap();
    let tx = writer.transaction().await.unwrap();
    tx.batch_execute(
        "DELETE FROM metadata_resource_types WHERE service = 'storage';
         INSERT INTO metadata_resource_types (service, type, evaluation_priority)
         VALUES ('storage', 'object', 'forbid'), ('storage', 'link', 'forbid')",
    )
    .await
    .unwrap();

    let replace = tokio::spawn({
        let meta = meta.clone();
        async move {
            meta.replace_resource_types(
                "storage",
                vec![
                    ResourceTypeMeta::new("storage", "object"),
                    ResourceTypeMeta::new("storage", "file"),
                ],
            )
            .await
        }
    });
    wait_for_table_lock_request(&pool, "metadata_resource_types").await;
    tx.commit().await.unwrap();
    replace.await.unwrap().unwrap();

    let mut kinds: Vec<String> = meta
        .get_service_resource_types("storage")
        .await
        .unwrap()
        .into_iter()
        .map(|resource_type| resource_type.kind)
        .collect();
    kinds.sort();
    assert_eq!(kinds, vec!["file", "object"]);

    drop_schema(&pool, &schema).await;
}

#[tokio::test]
async fn test_delete_service_meta_waits_for_concurrent_writer() {
    let (schema, pool) = create_private_schema("perm_metadata_delete").await;
    let meta = Arc::new(schema_metadata_storage(&pool));
    meta.initialize().await.unwrap();
    meta.set_service_meta(&ServiceMeta::new("storage"))
        .await
        .unwrap();
    meta.set_service_action("storage", "read").await.unwrap();

    let mut writer = pool.get().await.unwrap();
    let tx = writer.transaction().await.unwrap();
    tx.batch_execute("INSERT INTO metadata_actions (service, action) VALUES ('storage', 'write')")
        .await
        .unwrap();

    let delete = tokio::spawn({
        let meta = meta.clone();
        async move { meta.delete_service_meta("storage").await }
    });
    wait_for_table_lock_request(&pool, "metadata_actions").await;
    tx.commit().await.unwrap();
    delete.await.unwrap().unwrap();

    assert!(meta
        .get_service_actions("storage")
        .await
        .unwrap()
        .is_empty());

    drop_schema(&pool, &schema).await;
}

/// Waits until a session is waiting for a `SHARE ROW EXCLUSIVE` lock on
/// `table`, and panics if none does within five seconds.
async fn wait_for_table_lock_request(pool: &Arc<dyn ConnectionPool>, table: &str) {
    let client = pool.get().await.unwrap();
    for _ in 0..100 {
        let waiting: bool = client
            .query_one(
                r#"SELECT EXISTS (
                       SELECT 1 FROM pg_locks
                       WHERE relation = to_regclass($1::text)
                         AND mode = 'ShareRowExclusiveLock'
                         AND NOT granted
                   )"#,
                &[&table],
            )
            .await
            .unwrap()
            .get(0);
        if waiting {
            return;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    panic!("no session waited for a SHARE ROW EXCLUSIVE lock on {table}");
}

#[tokio::test]
async fn test_delete_service_meta_failure_keeps_all_metadata() {
    let (schema, pool) = create_private_schema("perm_metadata_delete_failure").await;
    let meta = schema_metadata_storage(&pool);
    meta.initialize().await.unwrap();

    let service = ServiceMeta {
        service: "storage".to_string(),
        id_claim: "email".to_string(),
    };
    meta.set_service_meta(&service).await.unwrap();
    meta.set_service_action("storage", "read").await.unwrap();
    meta.set_resource_type_meta(&ResourceTypeMeta::new("storage", "object"))
        .await
        .unwrap();

    pool.get()
        .await
        .unwrap()
        .batch_execute(
            r#"CREATE FUNCTION reject_delete() RETURNS trigger LANGUAGE plpgsql AS $$
               BEGIN
                   RAISE EXCEPTION 'delete rejected';
               END
               $$;
               CREATE TRIGGER reject_resource_type_delete
                   BEFORE DELETE ON metadata_resource_types
                   FOR EACH ROW EXECUTE FUNCTION reject_delete();"#,
        )
        .await
        .unwrap();

    meta.delete_service_meta("storage").await.unwrap_err();

    assert_eq!(meta.get_services().await.unwrap(), vec![service]);
    assert_eq!(
        meta.get_service_actions("storage").await.unwrap(),
        vec![Action {
            service: "storage".to_string(),
            name: "read".to_string(),
        }]
    );
    let kinds: Vec<String> = meta
        .get_service_resource_types("storage")
        .await
        .unwrap()
        .into_iter()
        .map(|resource_type| resource_type.kind)
        .collect();
    assert_eq!(kinds, vec!["object"]);

    drop_schema(&pool, &schema).await;
}

#[tokio::test]
async fn test_get_policies_paginated_with_wildcard_action() {
    let (policies, _) = connect_database().await;

    let service = "storage";
    let principal = new_principal();
    let resource = new_resource();

    let actions = vec!["read", "write", "delete", "list"];
    let mut created_policies = Vec::new();

    for action_name in &actions {
        let action = Action {
            name: action_name.to_string(),
            service: service.to_string(),
        };
        let policy_text = format!(
            "permit(\
                principal == Principal::\"{}\", \
                action == Action::\"{}:{}\", \
                resource == {}::\"{}\" \
            );",
            principal.id, service, action_name, resource.kind, resource.id
        );

        let policy = policies
            .add_policy(
                &policy_text,
                Some(&action),
                Some(&principal),
                None,
                Some(&resource),
                None,
                0,
                None,
                DEFAULT_CREATED_BY,
                None,
            )
            .await
            .unwrap()
            .policy;
        created_policies.push(policy);
    }

    // Add a global policy (no action)
    let global_policy = "permit(principal, action, resource);";
    policies
        .add_policy(
            global_policy,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    // Add a policy for a different service
    let different_service_action = Action {
        service: "compute".to_string(),
        name: "delete".to_string(),
    };
    let different_service_policy = "permit(\
        principal == Principal::\"test-user\", \
        action == Action::\"compute:delete\", \
        resource == File::\"/test.data\" \
    );";
    policies
        .add_policy(
            different_service_policy,
            Some(&different_service_action),
            Some(&principal),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let wildcard_action = Action {
        name: "*".to_string(),
        service: service.to_string(),
    };

    let page_result = policies
        .get_policies_paginated(
            Some(&wildcard_action),
            Some(&principal),
            None,
            Some(&resource),
            &[],
            None,
            None,
            1,
            10,
        )
        .await
        .unwrap();

    // Should return only policies for the specified service (4 specific actions)
    // Global policies and policies for other services should NOT be returned
    assert_eq!(page_result.items.len(), 4);

    // Verify that all returned policies have actions from the specified service
    for policy in &page_result.items {
        if let Some(policy_action) = &policy.action {
            assert_eq!(policy_action.service, service);
            assert!(actions.contains(&policy_action.name.as_str()));
        } else {
            panic!("Wildcard query should not return global policies");
        }
    }

    // Test with a different service wildcard - should not match any policies
    let different_service_wildcard = Action {
        name: "*".to_string(),
        service: "different-service".to_string(),
    };

    let page_result = policies
        .get_policies_paginated(
            Some(&different_service_wildcard),
            Some(&principal),
            None,
            Some(&resource),
            &[],
            None,
            None,
            1,
            10,
        )
        .await
        .unwrap();
    assert_eq!(page_result.items.len(), 0);
}

#[tokio::test]
async fn test_get_policies_paginated_with_wildcard_action_matches_service_literally() {
    let (policies, _) = connect_database().await;

    for service in LIKE_WILDCARD_TEST_SERVICES {
        let action = Action {
            service: service.to_string(),
            name: "get".to_string(),
        };
        let policy_text = format!(
            r#"permit(principal, action == Action::"{}", resource);"#,
            action.entity_id().replace('\\', "\\\\")
        );
        policies
            .add_policy(
                &policy_text,
                Some(&action),
                None,
                None,
                None,
                None,
                0,
                None,
                DEFAULT_CREATED_BY,
                None,
            )
            .await
            .unwrap();
    }

    assert_action_wildcard_matches_service_literally(&policies).await;
}

const LIKE_WILDCARD_TEST_SERVICES: [&str; 6] = ["my_svc", "myXsvc", "a%b", "aXYb", "a\\b", "ab"];

/// Asserts that `<service>:*` selects only actions of exactly that service,
/// even when the service contains `LIKE` wildcards or the escape character.
async fn assert_action_wildcard_matches_service_literally(policies: &dyn PolicyStorage) {
    let cases: [(&str, &[&str]); 6] = [
        ("my_svc", &["my_svc:get"]),
        ("a%b", &["a%b:get"]),
        ("a\\b", &["a\\b:get"]),
        ("ab", &["ab:get"]),
        ("%", &[]),
        ("_", &[]),
    ];
    for (service, expected) in cases {
        let wildcard = Action {
            service: service.to_string(),
            name: "*".to_string(),
        };
        let page = policies
            .get_policies_paginated(Some(&wildcard), None, None, None, &[], None, None, 1, 50)
            .await
            .unwrap();
        let actions: Vec<String> = page
            .items
            .iter()
            .filter_map(|policy| policy.action.as_ref().map(Action::entity_id))
            .collect();
        assert_eq!(actions, expected, "wildcard for service `{service}`");
    }
}

#[tokio::test]
async fn test_set_system_policies() {
    let (policies, _) = connect_database().await;

    let regular_policy = "permit(principal, action, resource);";
    let regular_policy_result = policies
        .add_policy(
            regular_policy,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap()
        .policy;

    let system_policies = vec![
        PolicyDbBatch {
            canonical_hash: test_canonical_hash(
                "permit(principal == Principal::\"admin\", action, resource);",
            ),
            policy: "permit(principal == Principal::\"admin\", action, resource);".to_string(),
            action: None,
            principal: Some(Principal {
                id: "admin".to_string(),
                info: None,
            }),
            resource: None,
            group: None,
            order: 0,
            system: false, // This should be set to true by set_system_policies
            created_by: DEFAULT_CREATED_BY.to_string(),
            comment: None,
            resource_prefix: None,
        },
        PolicyDbBatch {
            canonical_hash: test_canonical_hash(
                "permit(principal == Principal::\"system\", action, resource);",
            ),
            policy: "permit(principal == Principal::\"system\", action, resource);".to_string(),
            action: None,
            principal: Some(Principal {
                id: "system".to_string(),
                info: None,
            }),
            resource: None,
            group: None,
            order: 0,
            system: false, // This should be set to true by set_system_policies
            created_by: DEFAULT_CREATED_BY.to_string(),
            comment: None,
            resource_prefix: None,
        },
    ];

    let result = policies.set_system_policies(system_policies).await;
    assert!(result.is_ok());

    let system_policy_results = result.unwrap();
    assert_eq!(system_policy_results.len(), 2);

    for (i, policy) in system_policy_results.iter().enumerate() {
        assert_eq!(policy.id, (i + 2) as i64); // IDs should be 2 and 3 (after regular policy with ID 1)
        assert_eq!(
            policy.text,
            if i == 0 {
                "permit(principal == Principal::\"admin\", action, resource);"
            } else {
                "permit(principal == Principal::\"system\", action, resource);"
            }
        );
        assert_eq!(policy.created_by, SYSTEM_CREATED_BY.to_string());
        assert!(!policy.created_at.is_empty());
    }

    let all_policies_after = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 50)
        .await
        .unwrap();
    assert_eq!(all_policies_after.items.len(), 3); // 1 regular + 2 system

    let new_system_policies = vec![PolicyDbBatch {
        canonical_hash: test_canonical_hash(
            "permit(principal == Principal::\"new-admin\", action, resource);",
        ),
        policy: "permit(principal == Principal::\"new-admin\", action, resource);".to_string(),
        action: None,
        principal: Some(Principal {
            id: "new-admin".to_string(),
            info: None,
        }),
        resource: None,
        group: None,
        order: 0,
        system: false,
        created_by: DEFAULT_CREATED_BY.to_string(),
        comment: None,
        resource_prefix: None,
    }];

    let replace_result = policies.set_system_policies(new_system_policies).await;
    assert!(replace_result.is_ok());

    let new_system_results = replace_result.unwrap();
    assert_eq!(new_system_results.len(), 1);
    assert_eq!(
        new_system_results[0].created_by,
        SYSTEM_CREATED_BY.to_string()
    );
    assert!(!new_system_results[0].created_at.is_empty());

    let all_policies_final = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 50)
        .await
        .unwrap();
    assert_eq!(all_policies_final.items.len(), 2); // 1 regular + 1 new system

    let regular_policy_exists = all_policies_final
        .items
        .iter()
        .any(|p| p.id == regular_policy_result.id);
    assert!(regular_policy_exists);

    let new_system_policy_exists = all_policies_final
        .items
        .iter()
        .any(|p| p.text == "permit(principal == Principal::\"new-admin\", action, resource);");
    assert!(new_system_policy_exists);
}

#[tokio::test]
async fn test_set_system_policies_duplicates_keep_first_entry() {
    let (policies, _) = connect_database().await;
    let text = "permit(principal, action, resource);";
    let entry = |order: i32, comment: &str| PolicyDbBatch {
        comment: Some(comment.to_string()),
        ..new_policy_batch(text, order)
    };

    let seeded = policies
        .set_system_policies(vec![entry(3, "first"), entry(7, "second")])
        .await
        .unwrap();
    assert_eq!(seeded.len(), 2);
    assert_eq!(seeded[0].id, seeded[1].id);

    let page = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 50)
        .await
        .unwrap();
    assert_eq!(page.items.len(), 1);
    assert_eq!(page.items[0].order, 3);
    assert_eq!(page.items[0].comment.as_deref(), Some("first"));
}

#[tokio::test]
async fn test_set_system_policies_empty() {
    let (policies, _) = connect_database().await;

    let system_policies = vec![PolicyDbBatch {
        canonical_hash: test_canonical_hash(
            "permit(principal == Principal::\"admin\", action, resource);",
        ),
        policy: "permit(principal == Principal::\"admin\", action, resource);".to_string(),
        action: Some(new_action()),
        principal: Some(new_principal()),
        resource: Some(new_resource()),
        group: None,
        order: 0,
        system: true,
        created_by: DEFAULT_CREATED_BY.to_string(),
        comment: None,
        resource_prefix: None,
    }];

    policies.set_system_policies(system_policies).await.unwrap();

    let page_result = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 10)
        .await
        .unwrap();
    assert_eq!(page_result.items.len(), 1);
    assert_eq!(
        page_result.items[0].created_by,
        SYSTEM_CREATED_BY.to_string()
    );

    let empty_result = policies.set_system_policies(vec![]).await;
    assert!(empty_result.is_ok());

    let empty_results = empty_result.unwrap();
    assert_eq!(empty_results.len(), 0);

    let all_policies_after = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 50)
        .await
        .unwrap();
    assert_eq!(all_policies_after.items.len(), 0);
}

#[tokio::test]
async fn test_get_policies_paginated_with_empty_principal() {
    let (policies, _) = connect_database().await;

    let action = new_action();
    let resource = new_resource();

    let no_principal_policy = "permit(\
        principal, \
        action == Action::\"storage:read\", \
        resource == File::\"/test.data\" \
    );";
    policies
        .add_policy(
            no_principal_policy,
            Some(&action),
            None,
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let specific_principal_policy = "permit(\
        principal == Principal::\"test-user\", \
        action == Action::\"storage:read\", \
        resource == File::\"/test.data\" \
    );";
    let principal = new_principal();
    policies
        .add_policy(
            specific_principal_policy,
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let empty_principal = Principal::default();

    let page_result = policies
        .get_policies_paginated(
            Some(&action),
            Some(&empty_principal),
            None,
            Some(&resource),
            &[],
            None,
            None,
            1,
            10,
        )
        .await
        .unwrap();

    assert_eq!(page_result.items.len(), 1);
    assert_eq!(page_result.items[0].text, no_principal_policy);
    assert_eq!(page_result.items[0].principal, None);
    assert_eq!(
        page_result.items[0].created_by,
        DEFAULT_CREATED_BY.to_string()
    );
    assert!(!page_result.items[0].created_at.is_empty());
}

#[tokio::test]
async fn test_get_policies_paginated_with_empty_action() {
    let (policies, _) = connect_database().await;

    let action = new_action();
    let principal = new_principal();
    let resource = new_resource();

    let no_action_policy = "permit(\
        principal == Principal::\"test-user\", \
        action, \
        resource == File::\"/test.data\" \
    );";
    policies
        .add_policy(
            no_action_policy,
            None,
            Some(&principal),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let specific_action_policy = "permit(\
        principal == Principal::\"test-user\", \
        action == Action::\"storage:read\", \
        resource == File::\"/test.data\" \
    );";
    policies
        .add_policy(
            specific_action_policy,
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let empty_action = Action::default();

    let page_result = policies
        .get_policies_paginated(
            Some(&empty_action),
            Some(&principal),
            None,
            Some(&resource),
            &[],
            None,
            None,
            1,
            10,
        )
        .await
        .unwrap();

    assert_eq!(page_result.items.len(), 1);
    assert_eq!(page_result.items[0].text, no_action_policy);
    assert_eq!(page_result.items[0].action, None);
    assert_eq!(
        page_result.items[0].created_by,
        DEFAULT_CREATED_BY.to_string()
    );
    assert!(!page_result.items[0].created_at.is_empty());
}

#[tokio::test]
async fn test_get_policies_paginated_with_empty_resource() {
    let (policies, _) = connect_database().await;

    let action = new_action();
    let principal = new_principal();
    let resource = new_resource();

    let no_resource_policy = "permit(\
        principal == Principal::\"test-user\", \
        action == Action::\"storage:read\", \
        resource \
    );";
    policies
        .add_policy(
            no_resource_policy,
            Some(&action),
            Some(&principal),
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let specific_resource_policy = "permit(\
        principal == Principal::\"test-user\", \
        action == Action::\"storage:read\", \
        resource == File::\"/test.data\" \
    );";
    policies
        .add_policy(
            specific_resource_policy,
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let empty_resource = Resource::default();

    let page_result = policies
        .get_policies_paginated(
            Some(&action),
            Some(&principal),
            None,
            Some(&empty_resource),
            &[],
            None,
            None,
            1,
            10,
        )
        .await
        .unwrap();

    assert_eq!(page_result.items.len(), 1);
    assert_eq!(page_result.items[0].text, no_resource_policy);
    assert_eq!(page_result.items[0].resource, None);
    assert_eq!(
        page_result.items[0].created_by,
        DEFAULT_CREATED_BY.to_string()
    );
    assert!(!page_result.items[0].created_at.is_empty());
}

#[tokio::test]
async fn test_get_policies_paginated_with_wildcard_resource() {
    let (policies, _) = connect_database().await;

    let action = new_action();
    let principal = new_principal();
    let resource = new_resource();

    let file_policies = [
        "permit(\
            principal == Principal::\"test-user\", \
            action == Action::\"storage:read\", \
            resource == File::\"/test1.data\" \
        );",
        "permit(\
            principal == Principal::\"test-user\", \
            action == Action::\"storage:read\", \
            resource == File::\"/test2.data\" \
        );",
        "permit(\
            principal == Principal::\"test-user\", \
            action == Action::\"storage:read\", \
            resource == File::\"/test3.data\" \
        );",
    ];

    for (i, policy_text) in file_policies.iter().enumerate() {
        let mut test_resource = resource.clone();
        test_resource.id = format!("/test{}.data", i + 1);
        policies
            .add_policy(
                policy_text,
                Some(&action),
                Some(&principal),
                None,
                Some(&test_resource),
                None,
                0,
                None,
                DEFAULT_CREATED_BY,
                None,
            )
            .await
            .unwrap();
    }

    let folder_policy = "permit(\
        principal == Principal::\"test-user\", \
        action == Action::\"storage:read\", \
        resource == Folder::\"/folder\" \
    );";
    let folder_resource = Resource {
        id: "/folder".to_string(),
        kind: "Folder".to_string(),
        data: None,
    };
    policies
        .add_policy(
            folder_policy,
            Some(&action),
            Some(&principal),
            None,
            Some(&folder_resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let wildcard_resource = Resource {
        id: "*".to_string(),
        kind: "File".to_string(),
        data: None,
    };

    let page_result = policies
        .get_policies_paginated(
            Some(&action),
            Some(&principal),
            None,
            Some(&wildcard_resource),
            &[],
            None,
            None,
            1,
            10,
        )
        .await
        .unwrap();

    assert_eq!(page_result.items.len(), 3);

    for policy in &page_result.items {
        if let Some(policy_resource) = &policy.resource {
            assert_eq!(policy_resource.kind, "File");
            assert!(policy_resource.id.starts_with("/test"));
            assert!(policy_resource.id.ends_with(".data"));
        } else {
            panic!("Wildcard resource query should not return policies without resource");
        }
    }
}

#[tokio::test]
async fn test_get_policies_paginated_wildcard_returns_all_of_type() {
    let (policies, _) = connect_database().await;

    let action = new_action();
    let principal = new_principal();

    let folder_ids = ["/Projects", "/Projects/Astronaut", "/Shared/Library"];
    for id in folder_ids {
        let policy_text = format!(
            "permit(\
                principal == Principal::\"test-user\", \
                action == Action::\"storage:read\", \
                resource == folder::\"{id}\" \
            );"
        );
        let resource = Resource {
            id: id.to_string(),
            kind: "folder".to_string(),
            data: None,
        };
        policies
            .add_policy(
                &policy_text,
                Some(&action),
                Some(&principal),
                None,
                Some(&resource),
                None,
                0,
                None,
                DEFAULT_CREATED_BY,
                None,
            )
            .await
            .unwrap();
    }

    // A resource of a different type must be excluded by a `folder` wildcard.
    let file_policy = "permit(\
        principal == Principal::\"test-user\", \
        action == Action::\"storage:read\", \
        resource == file::\"/Projects/notes.txt\" \
    );";
    let file_resource = Resource {
        id: "/Projects/notes.txt".to_string(),
        kind: "file".to_string(),
        data: None,
    };
    policies
        .add_policy(
            file_policy,
            Some(&action),
            Some(&principal),
            None,
            Some(&file_resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    // A request like `folder::"*"` parses into a type wildcard.
    let wildcard: Resource = r#"folder::"*""#.parse().unwrap();
    assert_eq!(wildcard.kind, "folder");
    assert_eq!(wildcard.id, "*");

    let page_result = policies
        .get_policies_paginated(
            Some(&action),
            Some(&principal),
            None,
            Some(&wildcard),
            &[],
            None,
            None,
            1,
            10,
        )
        .await
        .unwrap();

    assert_eq!(page_result.items.len(), folder_ids.len());
    for policy in &page_result.items {
        let resource = policy
            .resource
            .as_ref()
            .expect("type wildcard must not match resourceless policies");
        assert_eq!(resource.kind, "folder");
    }
}

#[test]
fn test_escape_like_literal() {
    use crate::postgres::escape_like_literal;

    assert_eq!(escape_like_literal("storage"), "storage");
    assert_eq!(escape_like_literal("my_svc"), r"my\_svc");
    assert_eq!(escape_like_literal("100%"), r"100\%");
    assert_eq!(escape_like_literal(r"a\b"), r"a\\b");
    assert_eq!(escape_like_literal(r"\%_"), r"\\\%\_");
    assert_eq!(escape_like_literal(""), "");
}

#[test]
fn test_prefix_upper_bound() {
    use crate::postgres::prefix_upper_bound;

    assert_eq!(
        prefix_upper_bound(r#"File::"/Projects/Astronaut/"#).as_deref(),
        Some(r#"File::"/Projects/Astronaut0"#)
    );
    assert_eq!(prefix_upper_bound(r#"File::""#).as_deref(), Some("File::#"));
    assert_eq!(prefix_upper_bound("a").as_deref(), Some("b"));
    assert_eq!(prefix_upper_bound("").as_deref(), None);

    // Multibyte scalars are incremented by code point, which matches the
    // byte-order boundary because UTF-8 preserves code-point order.
    assert_eq!(prefix_upper_bound("café").as_deref(), Some("cafê")); // é U+00E9 -> ê U+00EA
    assert_eq!(prefix_upper_bound("📁").as_deref(), Some("📂")); // U+1F4C1 -> U+1F4C2

    // The surrogate gap: U+D7FF + 1 is the unrepresentable U+D800, so the bound
    // must skip to the next valid scalar U+E000.
    assert_eq!(
        prefix_upper_bound("a\u{D7FF}").as_deref(),
        Some("a\u{E000}")
    );

    // A trailing maximum scalar has no greater string at that position, so the
    // bound falls back to incrementing the previous character.
    assert_eq!(
        prefix_upper_bound(&format!("a{}", char::MAX)).as_deref(),
        Some("b")
    );
    // Every trailing scalar being the maximum leaves no upper bound at all.
    assert_eq!(
        prefix_upper_bound(&format!("{0}{0}", char::MAX)).as_deref(),
        None
    );
}

#[tokio::test]
async fn test_get_policies_paginated_with_resource_prefix() {
    let (policies, _) = connect_database().await;

    let action = new_action();
    let principal = new_principal();
    let resource = new_resource();

    let matching_ids = [
        "/Projects/Astronaut/mission.usd",
        "/Projects/Astronaut/rover/cam.usd",
        "/Projects/Astronaut/",
    ];
    // `/Projects/Astronaut` is the parent node (not under the folder) and
    // `/Projects/Astronaut2024/...` only shares a textual prefix, so neither
    // must be returned by a `/Projects/Astronaut/*` query.
    let non_matching_ids = ["/Projects/Astronaut", "/Projects/Astronaut2024/x.usd"];

    for id in matching_ids.iter().chain(non_matching_ids.iter()) {
        let mut test_resource = resource.clone();
        test_resource.id = id.to_string();
        let policy_text = format!(
            "permit(\
                principal == Principal::\"test-user\", \
                action == Action::\"storage:read\", \
                resource == File::\"{id}\" \
            );"
        );
        policies
            .add_policy(
                &policy_text,
                Some(&action),
                Some(&principal),
                None,
                Some(&test_resource),
                None,
                0,
                None,
                DEFAULT_CREATED_BY,
                None,
            )
            .await
            .unwrap();
    }

    let prefix_resource = Resource {
        id: "/Projects/Astronaut/*".to_string(),
        kind: "File".to_string(),
        data: None,
    };

    let page_result = policies
        .get_policies_paginated(
            Some(&action),
            Some(&principal),
            None,
            Some(&prefix_resource),
            &[],
            None,
            None,
            1,
            10,
        )
        .await
        .unwrap();

    assert_eq!(page_result.items.len(), matching_ids.len());
    for policy in &page_result.items {
        let resource = policy
            .resource
            .as_ref()
            .expect("prefix query should not return policies without a resource");
        assert_eq!(resource.kind, "File");
        assert!(resource.id.starts_with("/Projects/Astronaut/"));
    }
}

#[tokio::test]
async fn test_get_policies_paginated_with_multiple_empty_params() {
    let (policies, _) = connect_database().await;

    let action = new_action();
    let principal = new_principal();

    let global_policy = "permit(principal, action, resource);";
    let global_policy_result = policies
        .add_policy(
            global_policy,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap()
        .policy;

    let partial_policy1 = "permit(\
        principal == Principal::\"test-user\", \
        action, \
        resource \
    );";
    policies
        .add_policy(
            partial_policy1,
            None,
            Some(&principal),
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let partial_policy2 = "permit(\
        principal, \
        action == Action::\"storage:read\", \
        resource \
    );";
    policies
        .add_policy(
            partial_policy2,
            Some(&action),
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let empty_principal = Principal::default();
    let empty_action = Action::default();
    let empty_resource = Resource::default();

    let page_result = policies
        .get_policies_paginated(
            Some(&empty_action),
            Some(&empty_principal),
            None,
            Some(&empty_resource),
            &[],
            None,
            None,
            1,
            10,
        )
        .await
        .unwrap();

    assert_eq!(page_result.items.len(), 1);
    assert_eq!(page_result.items[0], global_policy_result);
    assert_eq!(page_result.items[0].principal, None);
    assert_eq!(page_result.items[0].action, None);
    assert_eq!(page_result.items[0].resource, None);
}

#[tokio::test]
async fn test_get_policies_sorted_by_order() {
    let (policies, _) = connect_database().await;

    let action = new_action();
    let principal = new_principal();

    let p_high = policies
        .add_policy(
            r#"permit(principal, action, resource) when { context.rank == 10 };"#,
            None,
            None,
            None,
            None,
            None,
            10,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap()
        .policy;
    assert_eq!(p_high.order, 10);

    let p_low = policies
        .add_policy(
            r#"permit(principal, action, resource) when { context.rank == 1 };"#,
            None,
            None,
            None,
            None,
            None,
            1,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap()
        .policy;
    assert_eq!(p_low.order, 1);

    let p_default = policies
        .add_policy(
            r#"permit(principal, action, resource) when { context.rank == 0 };"#,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap()
        .policy;
    assert_eq!(p_default.order, 0);

    let result = policies
        .get_policies(Some(&action), Some(&principal), &[], None, &[])
        .await
        .unwrap();

    assert_eq!(result.len(), 3);
    assert_eq!(result[0].order, 0);
    assert_eq!(result[1].order, 1);
    assert_eq!(result[2].order, 10);
}

#[tokio::test]
async fn test_get_policies_paginated_sorted_by_order() {
    let (policies, _) = connect_database().await;

    policies
        .add_policy(
            r#"permit(principal, action, resource) when { context.rank == 5 };"#,
            None,
            None,
            None,
            None,
            None,
            5,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    policies
        .add_policy(
            r#"permit(principal, action, resource) when { context.rank == 0 };"#,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    policies
        .add_policy(
            r#"permit(principal, action, resource) when { context.rank == 3 };"#,
            None,
            None,
            None,
            None,
            None,
            3,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let page_result = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 10)
        .await
        .unwrap();

    assert_eq!(page_result.items.len(), 3);
    assert_eq!(page_result.items[0].order, 0);
    assert_eq!(page_result.items[1].order, 3);
    assert_eq!(page_result.items[2].order, 5);
}

#[tokio::test]
async fn test_get_policies_paginated_filtered_by_order() {
    let (policies, _) = connect_database().await;

    for (rank, order) in [(0, 10), (1, 20), (2, 20)] {
        policies
            .add_policy(
                &format!("permit(principal, action, resource) when {{ context.rank == {rank} }};"),
                None,
                None,
                None,
                None,
                None,
                order,
                None,
                DEFAULT_CREATED_BY,
                None,
            )
            .await
            .unwrap();
    }

    let page_result = policies
        .get_policies_paginated(None, None, None, None, &[], Some(20), None, 1, 10)
        .await
        .unwrap();
    assert_eq!(page_result.items.len(), 2);
    assert!(page_result.items.iter().all(|p| p.order == 20));

    let page_result = policies
        .get_policies_paginated(None, None, None, None, &[], Some(10), None, 1, 10)
        .await
        .unwrap();
    assert_eq!(page_result.items.len(), 1);
    assert_eq!(page_result.items[0].order, 10);

    let page_result = policies
        .get_policies_paginated(None, None, None, None, &[], Some(999), None, 1, 10)
        .await
        .unwrap();
    assert_eq!(page_result.items.len(), 0);
}

#[tokio::test]
async fn test_get_policies_paginated_filtered_by_created_by() {
    let (policies, _) = connect_database().await;

    let read = new_action();
    let mut write = new_action();
    write.name = "write".to_string();

    for (rank, order, action, created_by) in [
        (0, 20, Some(&read), "alice"),
        (1, 10, Some(&read), "alice"),
        (2, 10, Some(&write), "alice"),
        (3, 0, Some(&read), "bob"),
        (4, 0, None, ""),
    ] {
        let action_head = match action {
            Some(action) => format!(r#"action == Action::"{}""#, action.entity_id()),
            None => "action".to_string(),
        };
        policies
            .add_policy(
                &format!(
                    "permit(principal, {action_head}, resource) when {{ context.rank == {rank} }};"
                ),
                action,
                None,
                None,
                None,
                None,
                order,
                None,
                created_by,
                None,
            )
            .await
            .unwrap();
    }

    let page_result = policies
        .get_policies_paginated(None, None, None, None, &[], None, Some("alice"), 1, 10)
        .await
        .unwrap();
    assert_eq!(page_result.items.len(), 3);
    assert!(page_result.items.iter().all(|p| p.created_by == "alice"));
    let orders: Vec<i32> = page_result.items.iter().map(|p| p.order).collect();
    assert_eq!(orders, vec![10, 10, 20]);
    assert!(page_result.items[0].id < page_result.items[1].id);

    let page_result = policies
        .get_policies_paginated(
            Some(&read),
            None,
            None,
            None,
            &[],
            None,
            Some("alice"),
            1,
            10,
        )
        .await
        .unwrap();
    assert_eq!(page_result.items.len(), 2);
    assert!(page_result
        .items
        .iter()
        .all(|p| p.created_by == "alice" && p.action.as_ref() == Some(&read)));

    let page_result = policies
        .get_policies_paginated(None, None, None, None, &[], None, Some(""), 1, 10)
        .await
        .unwrap();
    assert_eq!(page_result.items.len(), 1);
    assert_eq!(page_result.items[0].created_by, "");

    let page_result = policies
        .get_policies_paginated(None, None, None, None, &[], None, Some("nobody"), 1, 10)
        .await
        .unwrap();
    assert_eq!(page_result.items.len(), 0);

    let first_page = policies
        .get_policies_paginated(None, None, None, None, &[], None, Some("alice"), 1, 2)
        .await
        .unwrap();
    let orders: Vec<i32> = first_page.items.iter().map(|p| p.order).collect();
    assert_eq!(orders, vec![10, 10]);

    let second_page = policies
        .get_policies_paginated(None, None, None, None, &[], None, Some("alice"), 2, 2)
        .await
        .unwrap();
    assert_eq!(second_page.items.len(), 1);
    assert_eq!(second_page.items[0].order, 20);
    assert_eq!(second_page.items[0].created_by, "alice");
}

#[tokio::test]
async fn test_get_policies_excludes_scoped_when_filter_is_none() {
    let (policies, _) = connect_database().await;

    let action = new_action();
    let principal = new_principal();
    let resource = new_resource();

    let unscoped_policy = "permit(principal, action, resource);";
    policies
        .add_policy(
            unscoped_policy,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let scoped_resource_policy = r#"permit(
            principal == Principal::"test-user",
            action == Action::"storage:read",
            resource == File::"/test.data"
        );"#;
    policies
        .add_policy(
            scoped_resource_policy,
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let principal_only_policy = r#"permit(
            principal == Principal::"test-user",
            action,
            resource
        );"#;
    policies
        .add_policy(
            principal_only_policy,
            None,
            Some(&principal),
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    // Authorization with all scopes specified: should match all three policies
    let result = policies
        .get_policies(Some(&action), Some(&principal), &[], Some(&resource), &[])
        .await
        .unwrap();
    assert_eq!(result.len(), 3);

    // Authorization without resource: should NOT return the resource-scoped policy
    let result = policies
        .get_policies(Some(&action), Some(&principal), &[], None, &[])
        .await
        .unwrap();
    assert_eq!(result.len(), 2);
    assert!(result.iter().all(|p| p.resource.is_none()));

    // Authorization without principal: should NOT return principal-scoped policies
    let result = policies
        .get_policies(Some(&action), None, &[], Some(&resource), &[])
        .await
        .unwrap();
    assert_eq!(result.len(), 1);
    assert!(result[0].principal.is_none());
    assert!(result[0].action.is_none());

    // Authorization with no scopes: should only return the fully unscoped policy
    let result = policies
        .get_policies(None, None, &[], None, &[])
        .await
        .unwrap();
    assert_eq!(result.len(), 1);
    assert!(result[0].principal.is_none());
    assert!(result[0].action.is_none());
    assert!(result[0].resource.is_none());
}

#[tokio::test]
async fn test_get_policies_paginated_includes_all_when_filter_is_none() {
    let (policies, _) = connect_database().await;

    let action = new_action();
    let principal = new_principal();
    let resource = new_resource();

    policies
        .add_policy(
            "permit(principal, action, resource);",
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    policies
        .add_policy(
            r#"permit(
            principal == Principal::"test-user",
            action == Action::"storage:read",
            resource == File::"/test.data"
        );"#,
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    policies
        .add_policy(
            r#"permit(
            principal == Principal::"test-user",
            action,
            resource
        );"#,
            None,
            Some(&principal),
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    // Search with no filters: returns ALL policies regardless of scopes
    let result = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 50)
        .await
        .unwrap();
    assert_eq!(result.items.len(), 3);

    // Search with principal filter: exact match on principal
    let result = policies
        .get_policies_paginated(None, Some(&principal), None, None, &[], None, None, 1, 50)
        .await
        .unwrap();
    assert_eq!(result.items.len(), 2);

    // Search with resource filter: exact match on resource
    let result = policies
        .get_policies_paginated(None, None, None, Some(&resource), &[], None, None, 1, 50)
        .await
        .unwrap();
    assert_eq!(result.items.len(), 1);

    // Search with all filters: exact match on all dimensions
    let result = policies
        .get_policies_paginated(
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            &[],
            None,
            None,
            1,
            50,
        )
        .await
        .unwrap();
    assert_eq!(result.items.len(), 1);
}

async fn create_config_file_storage(yaml: &str) -> ConfigFilePolicyStorage {
    let storage = ConfigFilePolicyStorage::new(write_config_file(yaml).await);
    storage.initialize().await.unwrap();
    storage
}

async fn write_config_file(yaml: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("permission-db-test-{}", std::process::id()));
    tokio::fs::create_dir_all(&dir).await.unwrap();

    let path = dir.join(format!(
        "policies-{}.yaml",
        CONFIG_FILE_COUNTER.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
    ));
    tokio::fs::write(&path, yaml).await.unwrap();
    path
}

static CONFIG_FILE_COUNTER: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

#[test]
fn test_policy_config_rejects_negative_order() {
    let yaml = r#"
policies:
  - policy: 'permit(principal, action, resource);'
    order: -1
"#;
    let err = serde_norway::from_str::<PolicyConfig>(yaml).unwrap_err();
    assert!(
        err.to_string().contains("policy order must be at least 0"),
        "unexpected error: {err}"
    );
}

#[test]
fn test_policy_config_accepts_zero_and_omitted_order() {
    let yaml = r#"
policies:
  - policy: 'permit(principal, action, resource);'
    order: 0
  - policy: 'forbid(principal, action, resource);'
"#;
    let config = serde_norway::from_str::<PolicyConfig>(yaml).unwrap();
    let orders: Vec<Option<i32>> = config.policies.iter().map(|entry| entry.order).collect();
    assert_eq!(orders, vec![Some(0), None]);
}

#[tokio::test]
async fn test_config_file_rejects_negative_order() {
    let yaml = r#"
policies:
  - policy: 'permit(principal, action, resource);'
    order: -5
"#;
    let storage = ConfigFilePolicyStorage::new(write_config_file(yaml).await);
    let err = storage.initialize().await.unwrap_err();
    assert!(
        err.msg.contains("policy order must be at least 0"),
        "unexpected error: {}",
        err.msg
    );
}

#[tokio::test]
async fn test_config_file_get_policies_excludes_scoped_when_filter_is_none() {
    let yaml = r#"
policies:
  - policy: 'permit(principal, action, resource);'
  - policy: 'permit(principal == Principal::"test-user", action == Action::"storage:read", resource == File::"/test.data");'
  - policy: 'permit(principal == Principal::"test-user", action, resource);'
"#;
    let policies = create_config_file_storage(yaml).await;

    let action = new_action();
    let principal = new_principal();
    let resource = new_resource();

    // All scopes specified: all three policies match
    let result = policies
        .get_policies(Some(&action), Some(&principal), &[], Some(&resource), &[])
        .await
        .unwrap();
    assert_eq!(result.len(), 3);

    // Without resource: should NOT return the resource-scoped policy
    let result = policies
        .get_policies(Some(&action), Some(&principal), &[], None, &[])
        .await
        .unwrap();
    assert_eq!(result.len(), 2);
    assert!(result.iter().all(|p| p.resource.is_none()));

    // Without principal: should NOT return principal-scoped policies
    let result = policies
        .get_policies(Some(&action), None, &[], Some(&resource), &[])
        .await
        .unwrap();
    assert_eq!(result.len(), 1);
    assert!(result[0].principal.is_none());
    assert!(result[0].action.is_none());

    // No scopes: only the fully unscoped policy
    let result = policies
        .get_policies(None, None, &[], None, &[])
        .await
        .unwrap();
    assert_eq!(result.len(), 1);
    assert!(result[0].principal.is_none());
    assert!(result[0].action.is_none());
    assert!(result[0].resource.is_none());
}

#[tokio::test]
async fn test_config_file_get_policies_ignores_principal_info_and_resource_data() {
    let yaml = r#"
policies:
  - policy: 'permit(principal == Principal::"test-user", action == Action::"storage:read", resource);'
  - policy: 'permit(principal, action == Action::"storage:read", resource == File::"/test.data");'
"#;
    let policies = create_config_file_storage(yaml).await;

    let action = new_action();
    let principal = Principal {
        info: Some(serde_json::json!({ "sub": "test-user", "groups": ["editors"] })),
        ..new_principal()
    };
    let resource = Resource {
        data: Some(serde_json::json!({ "owner": "test-user" })),
        ..new_resource()
    };

    let result = policies
        .get_policies(Some(&action), Some(&principal), &[], Some(&resource), &[])
        .await
        .unwrap();
    assert_eq!(result.len(), 2, "{result:?}");

    let batches = [PolicyQueryBatch {
        action: action.clone(),
        resource: Some(resource.clone()),
    }];
    let result = policies
        .get_policies_batched(Some(&principal), &[], &batches, &[])
        .await
        .unwrap();
    assert_eq!(result.len(), 2, "{result:?}");
}

#[tokio::test]
async fn test_config_file_policy_text_matches_normalized_hierarchy_scope() {
    let yaml = r#"
policies:
  - policy: 'forbid(principal, action, resource in Folder::"https://main/secret");'
"#;
    let policies = create_config_file_storage(yaml).await;

    let policy = policies.get_policy_by_id(&1).await.unwrap();
    assert_eq!(
        policy.resource_prefix.as_ref().map(|r| r.id.as_str()),
        Some("https://main/secret/")
    );
    assert!(
        policy.text.contains(r#"Folder::"https://main/secret/""#),
        "policy text must carry the normalized hierarchy scope: {}",
        policy.text
    );
}

#[tokio::test]
async fn test_config_file_get_policies_paginated_includes_all_when_filter_is_none() {
    let yaml = r#"
policies:
  - policy: 'permit(principal, action, resource);'
  - policy: 'permit(principal == Principal::"test-user", action == Action::"storage:read", resource == File::"/test.data");'
  - policy: 'permit(principal == Principal::"test-user", action, resource);'
"#;
    let policies = create_config_file_storage(yaml).await;

    let principal = new_principal();
    let resource = new_resource();

    // No filters: returns ALL policies
    let result = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 50)
        .await
        .unwrap();
    assert_eq!(result.items.len(), 3);

    // Principal filter: exact match on principal
    let result = policies
        .get_policies_paginated(None, Some(&principal), None, None, &[], None, None, 1, 50)
        .await
        .unwrap();
    assert_eq!(result.items.len(), 2);

    // Resource filter: exact match on resource
    let result = policies
        .get_policies_paginated(None, None, None, Some(&resource), &[], None, None, 1, 50)
        .await
        .unwrap();
    assert_eq!(result.items.len(), 1);
}

#[tokio::test]
async fn test_config_file_get_policies_paginated_filtered_by_order() {
    let yaml = r#"
policies:
  - policy: 'permit(principal, action, resource);'
    order: 10
  - policy: 'permit(principal == Principal::"test-user", action == Action::"storage:read", resource == File::"/test.data");'
    order: 20
  - policy: 'permit(principal == Principal::"test-user", action, resource);'
    order: 20
"#;
    let policies = create_config_file_storage(yaml).await;

    let result = policies
        .get_policies_paginated(None, None, None, None, &[], Some(20), None, 1, 50)
        .await
        .unwrap();
    assert_eq!(result.items.len(), 2);
    assert!(result.items.iter().all(|p| p.order == 20));

    let result = policies
        .get_policies_paginated(None, None, None, None, &[], Some(10), None, 1, 50)
        .await
        .unwrap();
    assert_eq!(result.items.len(), 1);
    assert_eq!(result.items[0].order, 10);

    let result = policies
        .get_policies_paginated(None, None, None, None, &[], Some(999), None, 1, 50)
        .await
        .unwrap();
    assert_eq!(result.items.len(), 0);
}

#[tokio::test]
async fn test_config_file_get_policies_paginated_filtered_by_created_by() {
    let yaml = r#"
policies:
  - policy: 'permit(principal, action, resource);'
  - policy: 'permit(principal == Principal::"test-user", action, resource);'
"#;
    let policies = create_config_file_storage(yaml).await;

    let result = policies
        .get_policies_paginated(
            None,
            None,
            None,
            None,
            &[],
            None,
            Some(SYSTEM_CREATED_BY),
            1,
            50,
        )
        .await
        .unwrap();
    assert_eq!(result.items.len(), 2);

    let result = policies
        .get_policies_paginated(None, None, None, None, &[], None, Some("other"), 1, 50)
        .await
        .unwrap();
    assert_eq!(result.items.len(), 0);

    let result = policies
        .get_policies_paginated(None, None, None, None, &[], None, Some(""), 1, 50)
        .await
        .unwrap();
    assert_eq!(result.items.len(), 0);
}

#[tokio::test]
async fn test_config_file_get_policies_membership_filtering() {
    let yaml = r#"
policies:
  - policy: 'permit(principal, action, resource);'
  - policy: 'permit(principal in Group::"editors", action, resource);'
"#;
    let policies = create_config_file_storage(yaml).await;

    // No memberships: the group-scoped policy is excluded.
    let result = policies
        .get_policies(None, None, &[], None, &[])
        .await
        .unwrap();
    assert_eq!(result.len(), 1);
    assert!(result[0].group.is_none());

    // Member of "editors": both the unscoped and the group-scoped policy.
    let member = vec!["editors".to_string()];
    let result = policies
        .get_policies(None, None, &member, None, &[])
        .await
        .unwrap();
    assert_eq!(result.len(), 2);
    assert!(result
        .iter()
        .any(|p| p.group.as_ref().map(|g| g.id.as_str()) == Some("editors")));

    // Member of an unrelated group: only the unscoped policy.
    let non_member = vec!["viewers".to_string()];
    let result = policies
        .get_policies(None, None, &non_member, None, &[])
        .await
        .unwrap();
    assert_eq!(result.len(), 1);
    assert!(result[0].group.is_none());
}

#[tokio::test]
async fn test_config_file_get_policies_paginated_filtered_by_group() {
    let yaml = r#"
policies:
  - policy: 'permit(principal, action, resource);'
  - policy: 'permit(principal in Group::"editors", action, resource);'
  - policy: 'permit(principal in Group::"viewers", action, resource);'
"#;
    let policies = create_config_file_storage(yaml).await;

    // Exact match: only the editors-scoped policy.
    let editors = Group {
        id: "editors".to_string(),
    };
    let result = policies
        .get_policies_paginated(None, None, Some(&editors), None, &[], None, None, 1, 50)
        .await
        .unwrap();
    assert_eq!(result.items.len(), 1);
    assert_eq!(result.items[0].group.as_ref().unwrap().id, "editors");

    // Empty-id sentinel (`group=NULL`): only policies without a group scope.
    let unscoped = Group { id: String::new() };
    let result = policies
        .get_policies_paginated(None, None, Some(&unscoped), None, &[], None, None, 1, 50)
        .await
        .unwrap();
    assert_eq!(result.items.len(), 1);
    assert!(result.items[0].group.is_none());

    // No group filter: every policy is returned.
    let result = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 50)
        .await
        .unwrap();
    assert_eq!(result.items.len(), 3);
}

#[tokio::test]
async fn test_config_file_policy_rewriter_applies_on_load() {
    let path = write_config_file(
        r#"
policies:
  - policy: 'forbid(principal, action, resource in Folder::"omniverse://alias/secret/");'
"#,
    )
    .await;
    let policies =
        ConfigFilePolicyStorage::new(path).with_policy_rewriter(Arc::new(|policy: &str| {
            Ok(policy.replace("omniverse://alias/", "https://canonical/"))
        }));
    policies.initialize().await.unwrap();

    let policy = policies.get_policy_by_id(&1).await.unwrap();
    assert_eq!(
        policy.resource_prefix.as_ref().map(|r| r.id.as_str()),
        Some("https://canonical/secret/")
    );
    assert!(
        policy
            .text
            .contains(r#"Folder::"https://canonical/secret/""#),
        "policy text must carry the rewritten URL: {}",
        policy.text
    );
}

#[tokio::test]
async fn test_config_file_changes_after_initialize_do_not_apply() {
    let policy_path = write_config_file(ALICE_POLICY_YAML).await;
    let policies = ConfigFilePolicyStorage::new(policy_path.clone());
    policies.initialize().await.unwrap();

    let metadata_path = write_config_file(STORAGE_METADATA_YAML).await;
    let metadata = ConfigFileMetadataStorage::new(metadata_path.clone(), "sub".to_string());
    metadata.initialize().await.unwrap();

    let modified = SystemTime::now() + Duration::from_secs(3600);
    overwrite_config_file(&policy_path, BOB_POLICY_YAML, modified).await;
    overwrite_config_file(&metadata_path, TAGS_METADATA_YAML, modified).await;

    assert_eq!(loaded_principals(&policies).await, ["alice"]);
    assert_eq!(loaded_services(&metadata).await, ["storage"]);
    assert_eq!(
        metadata
            .get_service_resource_types("storage")
            .await
            .unwrap()
            .len(),
        1
    );

    let policies = ConfigFilePolicyStorage::new(policy_path);
    policies.initialize().await.unwrap();
    assert_eq!(
        loaded_principals(&policies).await,
        ["bob"],
        "a new storage must read the changed file"
    );

    let metadata = ConfigFileMetadataStorage::new(metadata_path, "sub".to_string());
    metadata.initialize().await.unwrap();
    assert_eq!(loaded_services(&metadata).await, ["tags"]);
}

#[tokio::test]
async fn test_config_file_failed_rewrite_loads_no_policies() {
    let path = write_config_file(
        r#"
policies:
  - policy: 'permit(principal, action, resource);'
"#,
    )
    .await;
    let policies =
        ConfigFilePolicyStorage::new(path).with_policy_rewriter(Arc::new(|_policy: &str| {
            Err(PolicyErr {
                msg: "invalid remapping".to_string(),
                kind: PolicyErrKind::InvalidPolicy,
            })
        }));

    let err = policies.initialize().await.unwrap_err();
    assert_eq!(err.kind, StorageErrKind::Internal);
    assert!(
        policies
            .get_policies(None, None, &[], None, &[])
            .await
            .unwrap()
            .is_empty(),
        "a policy whose rewrite failed must not be loaded as written"
    );
}

#[tokio::test]
async fn test_config_file_policy_storage_rejects_second_initialize() {
    let path = write_config_file(ALICE_POLICY_YAML).await;
    let policies = ConfigFilePolicyStorage::new(path.clone());
    policies.initialize().await.unwrap();

    let modified = SystemTime::now() + Duration::from_secs(3600);
    overwrite_config_file(&path, BOB_POLICY_YAML, modified).await;

    let err = policies.initialize().await.unwrap_err();
    assert_eq!(err.kind, StorageErrKind::Internal);
    assert_eq!(loaded_principals(&policies).await, ["alice"]);
}

#[tokio::test]
async fn test_config_file_metadata_storage_rejects_second_initialize() {
    let path = write_config_file(STORAGE_METADATA_YAML).await;
    let metadata = ConfigFileMetadataStorage::new(path, "sub".to_string());
    metadata.initialize().await.unwrap();
    metadata
        .set_system_metadata(crate::MetadataConfig {
            services: vec![service_config("permissions", &["PermissionsObject"])],
        })
        .await
        .unwrap();

    let err = metadata.initialize().await.unwrap_err();
    assert_eq!(err.kind, StorageErrKind::Internal);

    let mut services = loaded_services(&metadata).await;
    services.sort();
    assert_eq!(
        services,
        ["permissions", "storage"],
        "a rejected second initialize must keep the merged system metadata"
    );
}

const ALICE_POLICY_YAML: &str = r#"
policies:
  - policy: 'permit(principal == Principal::"alice", action, resource);'
"#;

const STORAGE_METADATA_YAML: &str = r#"
services:
  - name: "storage"
    resource_types:
      - type: "object"
"#;

async fn overwrite_config_file(path: &Path, yaml: &str, modified: SystemTime) {
    tokio::fs::write(path, yaml).await.unwrap();
    std::fs::File::options()
        .write(true)
        .open(path)
        .unwrap()
        .set_modified(modified)
        .unwrap();
}

const BOB_POLICY_YAML: &str = r#"
policies:
  - policy: 'permit(principal == Principal::"bob", action, resource);'
"#;

const TAGS_METADATA_YAML: &str = r#"
services:
  - name: "tags"
"#;

async fn loaded_principals(policies: &ConfigFilePolicyStorage) -> Vec<String> {
    policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 50)
        .await
        .unwrap()
        .items
        .into_iter()
        .filter_map(|p| p.principal.map(|principal| principal.id))
        .collect()
}

async fn loaded_services(metadata: &ConfigFileMetadataStorage) -> Vec<String> {
    metadata
        .get_services()
        .await
        .unwrap()
        .into_iter()
        .map(|s| s.service)
        .collect()
}

#[tokio::test]
async fn test_config_file_invalid_or_missing_file_fails_initialize() {
    let invalid = ConfigFilePolicyStorage::new(write_config_file("policies: [").await);
    let err = invalid.initialize().await.unwrap_err();
    assert_eq!(err.kind, StorageErrKind::Internal);

    let invalid =
        ConfigFileMetadataStorage::new(write_config_file("services: [").await, "sub".to_string());
    let err = invalid.initialize().await.unwrap_err();
    assert_eq!(err.kind, StorageErrKind::Internal);

    let missing_path = std::env::temp_dir().join(format!(
        "permission-db-test-{}-missing.yaml",
        std::process::id()
    ));
    let missing = ConfigFilePolicyStorage::new(missing_path.clone());
    let err = missing.initialize().await.unwrap_err();
    assert_eq!(err.kind, StorageErrKind::Internal);

    let missing = ConfigFileMetadataStorage::new(missing_path, "sub".to_string());
    let err = missing.initialize().await.unwrap_err();
    assert_eq!(err.kind, StorageErrKind::Internal);
}

#[tokio::test]
async fn test_config_file_wildcard_action_matches_service_literally() {
    let mut yaml = String::from("policies:\n");
    for service in LIKE_WILDCARD_TEST_SERVICES {
        yaml.push_str(&format!(
            "  - policy: 'permit(principal, action == Action::\"{}:get\", resource);'\n",
            service.replace('\\', "\\\\")
        ));
    }
    let policies = create_config_file_storage(&yaml).await;

    assert_action_wildcard_matches_service_literally(&policies).await;
}

#[tokio::test]
async fn test_update_policy_updates_existing_row() {
    let (policies, _) = connect_database().await;

    let original = "permit(principal, action, resource);";
    let inserted = policies
        .add_policy(
            original,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap()
        .policy;

    let new_text = r#"permit(principal, action, resource) when { context.updated == true };"#;
    let updated = policies
        .update_policy(
            inserted.id,
            new_text,
            None,
            None,
            None,
            None,
            None,
            7,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    assert_eq!(updated.id, inserted.id);
    assert_eq!(updated.text, new_text);
    assert_eq!(updated.order, 7);

    let page = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 50)
        .await
        .unwrap();
    assert_eq!(page.items.len(), 1);
    assert_eq!(page.items[0].id, inserted.id);
    assert_eq!(page.items[0].text, new_text);
}

#[tokio::test]
async fn test_update_policy_inserts_when_id_does_not_exist() {
    let (policies, _) = connect_database().await;

    let text = "permit(principal, action, resource);";
    let result = policies
        .update_policy(
            42,
            text,
            None,
            None,
            None,
            None,
            None,
            3,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    assert_eq!(result.id, 42);
    assert_eq!(result.text, text);
    assert_eq!(result.order, 3);

    let page = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 50)
        .await
        .unwrap();
    assert_eq!(page.items.len(), 1);
    assert_eq!(page.items[0].id, 42);
}

#[tokio::test]
async fn test_update_policy_returns_existing_when_hash_matches_other_row() {
    let (policies, _) = connect_database().await;

    let shared = "permit(principal, action, resource);";
    let first = policies
        .add_policy(
            shared,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap()
        .policy;

    let other = r#"permit(principal, action, resource) when { context.other == true };"#;
    let second = policies
        .add_policy(
            other,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap()
        .policy;
    assert_ne!(first.id, second.id);

    // Attempt to retarget `second.id` at the text already stored under `first.id`.
    let result = policies
        .update_policy(
            second.id,
            shared,
            None,
            None,
            None,
            None,
            None,
            99,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    // The row at `first.id` is returned unchanged; no write happened at `second.id`.
    assert_eq!(result.id, first.id);
    assert_eq!(result.text, first.text);
    assert_eq!(result.order, first.order);

    let second_current = policies.get_policy_by_id(&second.id).await.unwrap();
    assert_eq!(second_current.text, other);
    assert_eq!(second_current.order, 0);
}

#[tokio::test]
async fn test_update_policy_whitespace_variant_matches_existing_row() {
    let (policies, _) = connect_database().await;

    let canonical = "permit(principal, action, resource);";
    let first = policies
        .add_policy(
            canonical,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap()
        .policy;

    let placeholder = r#"permit(principal, action, resource) when { context.v == 1 };"#;
    let second = policies
        .add_policy(
            placeholder,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap()
        .policy;

    // Whitespace-only variant of `canonical` - should canonicalize to the same hash as `first`.
    let whitespace_variant =
        "permit(\n    principal,\n\taction,\n    resource\n);\n// trailing comment\n";
    let result = policies
        .update_policy(
            second.id,
            whitespace_variant,
            None,
            None,
            None,
            None,
            None,
            0,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    assert_eq!(result.id, first.id);
    assert_eq!(result.text, first.text);
}

#[tokio::test]
async fn test_update_policy_same_id_same_text_updates_fields() {
    let (policies, _) = connect_database().await;

    let text = "permit(principal, action, resource);";
    let inserted = policies
        .add_policy(
            text,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap()
        .policy;

    // Same id, same canonical text, different order - fields should still update.
    let updated = policies
        .update_policy(
            inserted.id,
            text,
            None,
            None,
            None,
            None,
            None,
            5,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    assert_eq!(updated.id, inserted.id);
    assert_eq!(updated.text, text);
    assert_eq!(updated.order, 5);
}

#[tokio::test]
async fn test_update_policy_invalid_cedar_returns_constraint_error() {
    let (policies, _) = connect_database().await;

    let err = policies
        .update_policy(
            1,
            "not a cedar policy",
            None,
            None,
            None,
            None,
            None,
            0,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .expect_err("invalid Cedar text must be rejected");
    assert_eq!(err.kind, StorageErrKind::Constraint);
}

#[tokio::test]
async fn test_add_policy_with_comment() {
    let (policies, _) = connect_database().await;

    let policy = "permit(principal, action, resource);";
    let comment = "owned by platform team; reviewed 2026-Q1";

    let inserted = policies
        .add_policy(
            policy,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            Some(comment),
        )
        .await
        .unwrap()
        .policy;
    assert_eq!(inserted.comment.as_deref(), Some(comment));

    let fetched = policies.get_policy_by_id(&inserted.id).await.unwrap();
    assert_eq!(fetched.comment.as_deref(), Some(comment));

    let paginated = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 10)
        .await
        .unwrap();
    let entry = paginated
        .items
        .iter()
        .find(|p| p.id == inserted.id)
        .expect("inserted policy must appear in paginated results");
    assert_eq!(entry.comment.as_deref(), Some(comment));
}

/// Re-PUTing the same Cedar text via `add_policy` must refresh the mutable
/// fields (`order`, `comment`) and the audit columns (`created_by`,
/// `created_at`) on the existing row rather than silently returning stale
/// values from the dedup path.
#[tokio::test]
async fn test_add_policy_conflict_updates_order_comment_and_audit() {
    let (policies, _) = connect_database().await;

    let policy = "permit(principal, action, resource);";

    let first = policies
        .add_policy(
            policy,
            None,
            None,
            None,
            None,
            None,
            1,
            None,
            DEFAULT_CREATED_BY,
            Some("initial comment"),
        )
        .await
        .unwrap();
    assert!(first.created, "first insert must report created=true");
    let first = first.policy;
    assert_eq!(first.order, 1);
    assert_eq!(first.comment.as_deref(), Some("initial comment"));
    assert_eq!(first.created_by, DEFAULT_CREATED_BY);

    let second_created_by = "other-creator";
    let second = policies
        .add_policy(
            policy,
            None,
            None,
            None,
            None,
            None,
            42,
            Some(1),
            second_created_by,
            Some("updated comment"),
        )
        .await
        .unwrap();
    assert!(
        !second.created,
        "conflict-hit upsert must report created=false"
    );
    let second = second.policy;

    assert_eq!(second.id, first.id);
    assert_eq!(second.order, 42);
    assert_eq!(second.comment.as_deref(), Some("updated comment"));
    assert_eq!(second.created_by, second_created_by);
    assert!(!second.created_at.is_empty());
    assert!(
        second.created_at >= first.created_at,
        "created_at should be refreshed to >= original ({} vs {})",
        second.created_at,
        first.created_at,
    );

    let fetched = policies.get_policy_by_id(&first.id).await.unwrap();
    assert_eq!(fetched.order, 42);
    assert_eq!(fetched.comment.as_deref(), Some("updated comment"));
    assert_eq!(fetched.created_by, second_created_by);

    let third = policies
        .add_policy(
            policy,
            None,
            None,
            None,
            None,
            None,
            7,
            Some(42),
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();
    assert!(
        !third.created,
        "repeat upsert after first update must remain created=false"
    );
    let third = third.policy;
    assert_eq!(third.id, first.id);
    assert_eq!(third.order, 7);
    assert_eq!(third.comment, None);
    assert_eq!(third.created_by, DEFAULT_CREATED_BY);
}

/// Same contract as `test_add_policy_conflict_updates_order_comment_and_audit`
/// but exercises the batched upsert path used by the batch PUT API.
#[tokio::test]
async fn test_add_policy_batch_conflict_updates_order_comment_and_audit() {
    let (policies, _) = connect_database().await;

    let policy = "permit(principal, action, resource);";
    let canonical_hash = test_canonical_hash(policy);

    let first_batch = vec![PolicyDbBatch {
        policy: policy.to_string(),
        action: None,
        principal: None,
        resource: None,
        group: None,
        order: 1,
        system: false,
        created_by: DEFAULT_CREATED_BY.to_string(),
        comment: Some("initial comment".to_string()),
        canonical_hash: canonical_hash.clone(),
        resource_prefix: None,
    }];
    let first = policies
        .add_policy_batch(first_batch, &[None])
        .await
        .unwrap();
    assert_eq!(first.len(), 1);
    let first = first.into_iter().next().unwrap();
    assert!(first.created, "first batch insert must report created=true");
    let first = first.policy;
    assert_eq!(first.order, 1);
    assert_eq!(first.comment.as_deref(), Some("initial comment"));
    assert_eq!(first.created_by, DEFAULT_CREATED_BY);

    let second_created_by = "other-creator";
    let second_batch = vec![PolicyDbBatch {
        policy: policy.to_string(),
        action: None,
        principal: None,
        resource: None,
        group: None,
        order: 99,
        system: false,
        created_by: second_created_by.to_string(),
        comment: Some("updated comment".to_string()),
        canonical_hash,
        resource_prefix: None,
    }];
    let second = policies
        .add_policy_batch(second_batch, &[Some(1)])
        .await
        .unwrap();
    assert_eq!(second.len(), 1);
    let second = second.into_iter().next().unwrap();
    assert!(
        !second.created,
        "conflict-hit batch upsert must report created=false"
    );
    let second = second.policy;

    assert_eq!(second.id, first.id);
    assert_eq!(second.order, 99);
    assert_eq!(second.comment.as_deref(), Some("updated comment"));
    assert_eq!(second.created_by, second_created_by);
    assert!(
        second.created_at >= first.created_at,
        "created_at should be refreshed to >= original ({} vs {})",
        second.created_at,
        first.created_at,
    );

    let fetched = policies.get_policy_by_id(&first.id).await.unwrap();
    assert_eq!(fetched.order, 99);
    assert_eq!(fetched.comment.as_deref(), Some("updated comment"));
    assert_eq!(fetched.created_by, second_created_by);

    let paginated = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 10)
        .await
        .unwrap();
    assert_eq!(paginated.items.len(), 1);
    assert_eq!(paginated.items[0].id, first.id);
}

/// `add_policy_batch` must report `created=true` only for the rows that were
/// newly inserted by the current call. A mixed batch where some hashes already
/// exist in the database must return per-item flags reflecting that.
#[tokio::test]
async fn test_add_policy_batch_mixed_created_flags() {
    let (policies, _) = connect_database().await;

    let existing = "permit(principal, action, resource);";
    policies
        .add_policy(
            existing,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();

    let fresh =
        r#"permit(principal, action, resource) when { context.fresh == true };"#.to_string();
    let mixed = vec![
        PolicyDbBatch {
            policy: existing.to_string(),
            action: None,
            principal: None,
            resource: None,
            group: None,
            order: 0,
            system: false,
            created_by: DEFAULT_CREATED_BY.to_string(),
            comment: None,
            canonical_hash: test_canonical_hash(existing),
            resource_prefix: None,
        },
        PolicyDbBatch {
            policy: fresh.clone(),
            action: None,
            principal: None,
            resource: None,
            group: None,
            order: 0,
            system: false,
            created_by: DEFAULT_CREATED_BY.to_string(),
            comment: None,
            canonical_hash: test_canonical_hash(&fresh),
            resource_prefix: None,
        },
    ];

    let results = policies
        .add_policy_batch(mixed, &[Some(0), None])
        .await
        .unwrap();
    assert_eq!(results.len(), 2);
    assert!(
        !results[0].created,
        "row that already existed must report created=false"
    );
    assert!(
        results[1].created,
        "row inserted by this call must report created=true"
    );
}

/// Within a single `add_policy_batch` call, duplicate items collapse to a
/// single inserted row; every duplicate slot in the response must share the
/// same `created=true` flag since the underlying row was created by this call.
#[tokio::test]
async fn test_add_policy_batch_intra_batch_duplicates_share_created_flag() {
    let (policies, _) = connect_database().await;

    let policy = "permit(principal, action, resource);";
    let hash = test_canonical_hash(policy);
    let batch = vec![
        PolicyDbBatch {
            policy: policy.to_string(),
            action: None,
            principal: None,
            resource: None,
            group: None,
            order: 0,
            system: false,
            created_by: DEFAULT_CREATED_BY.to_string(),
            comment: None,
            canonical_hash: hash.clone(),
            resource_prefix: None,
        },
        PolicyDbBatch {
            policy: policy.to_string(),
            action: None,
            principal: None,
            resource: None,
            group: None,
            order: 0,
            system: false,
            created_by: DEFAULT_CREATED_BY.to_string(),
            comment: None,
            canonical_hash: hash,
            resource_prefix: None,
        },
    ];

    let results = policies
        .add_policy_batch(batch, &[None, None])
        .await
        .unwrap();
    assert_eq!(results.len(), 2);
    assert!(results[0].created);
    assert!(results[1].created);
    assert_eq!(results[0].policy.id, results[1].policy.id);
}

#[tokio::test]
async fn test_add_policy_batch_intra_batch_duplicates_keep_first_order_and_comment() {
    let (policies, _) = connect_database().await;

    let policy = "permit(principal, action, resource);";
    let hash = test_canonical_hash(policy);
    let item = |order: i32, comment: &str| PolicyDbBatch {
        policy: policy.to_string(),
        action: None,
        principal: None,
        resource: None,
        group: None,
        order,
        system: false,
        created_by: DEFAULT_CREATED_BY.to_string(),
        comment: Some(comment.to_string()),
        canonical_hash: hash.clone(),
        resource_prefix: None,
    };

    let results = policies
        .add_policy_batch(vec![item(1, "first"), item(5, "second")], &[None, None])
        .await
        .unwrap();
    assert_eq!(results.len(), 2);
    for result in &results {
        assert_eq!(result.policy.id, results[0].policy.id);
        assert_eq!(result.policy.order, 1);
        assert_eq!(result.policy.comment.as_deref(), Some("first"));
    }

    let stored = policies.get_policies_by_hashes(&[hash]).await.unwrap();
    assert_eq!(stored.len(), 1);
    assert_eq!(stored[0].order, 1);
    assert_eq!(stored[0].comment.as_deref(), Some("first"));
}

#[tokio::test]
async fn test_get_policies_by_hashes_returns_only_known_policies() {
    let (policies, _) = connect_database().await;

    let known = add_unscoped_policy(&policies, "permit(principal, action, resource);", 3).await;
    add_unscoped_policy(&policies, "forbid(principal, action, resource);", 4).await;

    let found = policies
        .get_policies_by_hashes(&[known.policy_hash.clone(), "0".repeat(32)])
        .await
        .unwrap();
    assert_eq!(found.len(), 1);
    assert_eq!(found[0].id, known.id);
    assert_eq!(found[0].order, 3);

    let none = policies.get_policies_by_hashes(&[]).await.unwrap();
    assert!(none.is_empty());
}

async fn add_unscoped_policy(policies: &PostgresPolicyStorage, text: &str, order: i32) -> Policy {
    policies
        .add_policy(
            text,
            None,
            None,
            None,
            None,
            None,
            order,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap()
        .policy
}

#[tokio::test]
async fn test_add_policy_rejects_mismatched_expected_order() {
    let (policies, _) = connect_database().await;

    let text = "permit(principal, action, resource);";
    let existing = add_unscoped_policy(&policies, text, 1).await;

    let err = policies
        .add_policy(
            text,
            None,
            None,
            None,
            None,
            None,
            200,
            Some(5),
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .expect_err("a stale expected order must be rejected");
    assert_eq!(err.kind, StorageErrKind::Conflict);

    let fetched = policies.get_policy_by_id(&existing.id).await.unwrap();
    assert_eq!(fetched.order, 1);
}

#[tokio::test]
async fn test_add_policy_rejects_existing_policy_when_absence_expected() {
    let (policies, _) = connect_database().await;

    let text = "permit(principal, action, resource);";
    let existing = add_unscoped_policy(&policies, text, 1).await;

    let err = policies
        .add_policy(
            text,
            None,
            None,
            None,
            None,
            None,
            200,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .expect_err("a policy created concurrently must be rejected");
    assert_eq!(err.kind, StorageErrKind::Conflict);

    let fetched = policies.get_policy_by_id(&existing.id).await.unwrap();
    assert_eq!(fetched.order, 1);
}

#[tokio::test]
async fn test_add_policy_inserts_when_expected_policy_was_deleted() {
    let (policies, _) = connect_database().await;

    let inserted = policies
        .add_policy(
            "permit(principal, action, resource);",
            None,
            None,
            None,
            None,
            None,
            200,
            Some(1),
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();
    assert!(inserted.created);
    assert_eq!(inserted.policy.order, 200);
}

#[tokio::test]
async fn test_add_policy_rejects_system_policy_collision() {
    let (policies, _) = connect_database().await;

    let text = "permit(principal, action, resource);";
    policies
        .set_system_policies(vec![new_policy_batch(text, 0)])
        .await
        .unwrap();

    for expected_order in [None, Some(0)] {
        let err = policies
            .add_policy(
                text,
                None,
                None,
                None,
                None,
                None,
                200,
                expected_order,
                DEFAULT_CREATED_BY,
                None,
            )
            .await
            .expect_err("a system policy must not be overwritten");
        assert_eq!(err.kind, StorageErrKind::Forbidden);
    }
}

fn new_policy_batch(text: &str, order: i32) -> PolicyDbBatch {
    PolicyDbBatch {
        policy: text.to_string(),
        action: None,
        principal: None,
        resource: None,
        group: None,
        order,
        system: false,
        created_by: DEFAULT_CREATED_BY.to_string(),
        comment: None,
        canonical_hash: test_canonical_hash(text),
        resource_prefix: None,
    }
}

#[tokio::test]
async fn test_add_policy_batch_mismatched_expected_order_writes_nothing() {
    let (policies, _) = connect_database().await;

    let existing_text = "permit(principal, action, resource);";
    let existing = add_unscoped_policy(&policies, existing_text, 1).await;
    let fresh_text = "forbid(principal, action, resource);";

    let err = policies
        .add_policy_batch(
            vec![
                new_policy_batch(fresh_text, 200),
                new_policy_batch(existing_text, 200),
            ],
            &[None, Some(5)],
        )
        .await
        .expect_err("a stale expected order must reject the whole batch");
    assert_eq!(err.kind, StorageErrKind::Conflict);

    let fresh = policies
        .get_policies_by_hashes(&[test_canonical_hash(fresh_text)])
        .await
        .unwrap();
    assert!(fresh.is_empty(), "no batch item may be written");
    let fetched = policies.get_policy_by_id(&existing.id).await.unwrap();
    assert_eq!(fetched.order, 1);
}

#[tokio::test]
async fn test_add_policy_batch_rejects_existing_policy_when_absence_expected() {
    let (policies, _) = connect_database().await;

    let text = "permit(principal, action, resource);";
    let existing = add_unscoped_policy(&policies, text, 1).await;

    let err = policies
        .add_policy_batch(vec![new_policy_batch(text, 200)], &[None])
        .await
        .expect_err("a policy created concurrently must be rejected");
    assert_eq!(err.kind, StorageErrKind::Conflict);

    let fetched = policies.get_policy_by_id(&existing.id).await.unwrap();
    assert_eq!(fetched.order, 1);
}

#[tokio::test]
async fn test_add_policy_batch_updates_when_expected_order_matches() {
    let (policies, _) = connect_database().await;

    let text = "permit(principal, action, resource);";
    let existing = add_unscoped_policy(&policies, text, 1).await;

    let results = policies
        .add_policy_batch(vec![new_policy_batch(text, 200)], &[Some(1)])
        .await
        .unwrap();
    assert_eq!(results.len(), 1);
    assert!(!results[0].created);
    assert_eq!(results[0].policy.id, existing.id);
    assert_eq!(results[0].policy.order, 200);
}

#[tokio::test]
async fn test_add_policy_batch_rejects_system_policy_collision() {
    let (policies, _) = connect_database().await;

    let system_text = "permit(principal, action, resource);";
    policies
        .set_system_policies(vec![new_policy_batch(system_text, 0)])
        .await
        .unwrap();
    let fresh_text = "forbid(principal, action, resource);";

    let err = policies
        .add_policy_batch(
            vec![
                new_policy_batch(fresh_text, 200),
                new_policy_batch(system_text, 200),
            ],
            &[None, None],
        )
        .await
        .expect_err("a batch colliding with a system policy must be rejected");
    assert_eq!(err.kind, StorageErrKind::Forbidden);

    let fresh = policies
        .get_policies_by_hashes(&[test_canonical_hash(fresh_text)])
        .await
        .unwrap();
    assert!(fresh.is_empty(), "no batch item may be written");
}

#[tokio::test]
async fn test_remove_policy_requires_expected_order() {
    let (policies, _) = connect_database().await;

    let policy = add_unscoped_policy(&policies, "permit(principal, action, resource);", 1).await;

    let err = policies
        .remove_policy(&policy.id, 2)
        .await
        .expect_err("a stale expected order must be rejected");
    assert_eq!(err.kind, StorageErrKind::Conflict);
    assert!(policies.get_policy_by_id(&policy.id).await.is_ok());

    policies.remove_policy(&policy.id, 1).await.unwrap();
    assert!(policies.get_policy_by_id(&policy.id).await.is_err());
}

#[tokio::test]
async fn test_remove_policy_missing_id_succeeds() {
    let (policies, _) = connect_database().await;

    policies.remove_policy(&9999, 0).await.unwrap();
}

#[tokio::test]
async fn test_remove_policy_rejects_system_policy() {
    let (policies, _) = connect_database().await;

    let system = policies
        .set_system_policies(vec![new_policy_batch(
            "permit(principal, action, resource);",
            0,
        )])
        .await
        .unwrap();

    let err = policies
        .remove_policy(&system[0].id, system[0].order)
        .await
        .expect_err("a system policy must not be deleted");
    assert_eq!(err.kind, StorageErrKind::Forbidden);
}

#[tokio::test]
async fn test_set_system_policies_absorbs_identical_user_policy() {
    let (policies, _) = connect_database().await;

    let text = "permit(principal, action, resource);";
    let user = add_unscoped_policy(&policies, text, 1).await;

    let system = policies
        .set_system_policies(vec![new_policy_batch(text, 0)])
        .await
        .unwrap();
    assert_eq!(system.len(), 1);
    assert_eq!(system[0].id, user.id);
    assert_eq!(system[0].order, 0);
    assert_eq!(system[0].created_by, SYSTEM_CREATED_BY);

    let err = policies
        .remove_policy(&user.id, 0)
        .await
        .expect_err("an absorbed policy must not be deleted");
    assert_eq!(err.kind, StorageErrKind::Forbidden);

    let err = policies
        .add_policy(
            text,
            None,
            None,
            None,
            None,
            None,
            200,
            Some(0),
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .expect_err("an absorbed policy must not be overwritten");
    assert_eq!(err.kind, StorageErrKind::Forbidden);

    let err = policies
        .add_policy_batch(vec![new_policy_batch(text, 200)], &[Some(0)])
        .await
        .expect_err("an absorbed policy must not be overwritten by a batch");
    assert_eq!(err.kind, StorageErrKind::Forbidden);
    assert_eq!(policies.get_policy_by_id(&user.id).await.unwrap().order, 0);

    policies.set_system_policies(vec![]).await.unwrap();
    assert!(policies.get_policy_by_id(&user.id).await.is_err());
}

#[tokio::test]
async fn test_set_system_policies_concurrently_keeps_seed_visible() {
    let (schema, pool) = create_private_schema("perm_system_policies").await;
    let policies = schema_policy_storage(&pool);
    policies.initialize().await.unwrap();
    let outcome = tokio::spawn(seed_concurrently(policies)).await;
    drop_schema(&pool, &schema).await;
    if let Err(err) = outcome {
        std::panic::resume_unwind(err.into_panic());
    }
}

fn schema_policy_storage(pool: &Arc<dyn ConnectionPool>) -> PostgresPolicyStorage {
    PostgresPolicyStorage::new(
        pool.clone(),
        POSTGRES_RUNTIME.clone(),
        "private",
        PostgresDatabaseOptions { temporary: false },
    )
}

async fn seed_concurrently(policies: PostgresPolicyStorage) {
    let seed: Vec<PolicyDbBatch> = SEED_TEXTS
        .iter()
        .zip(0..)
        .map(|(text, order)| new_policy_batch(text, order))
        .collect();
    policies.set_system_policies(seed.clone()).await.unwrap();

    let seeding = AtomicBool::new(true);
    let (observed_counts, ()) = tokio::join!(count_policies_while(&policies, &seeding), async {
        for _ in 0..SEED_ROUNDS {
            let replicas: Vec<_> = (0..SEED_REPLICAS)
                .map(|_| {
                    let policies = policies.clone();
                    let seed = seed.clone();
                    tokio::spawn(async move { policies.set_system_policies(seed).await })
                })
                .collect();
            for replica in replicas {
                replica
                    .await
                    .unwrap()
                    .expect("concurrent seeding must succeed");
            }
        }
        seeding.store(false, Ordering::Relaxed);
    });
    assert_eq!(
        observed_counts,
        BTreeSet::from([seed.len()]),
        "readers must always see the complete seed"
    );

    let stored = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 50)
        .await
        .unwrap()
        .items;
    assert_eq!(stored.len(), seed.len());
    for policy in &stored {
        assert_eq!(policy.created_by, SYSTEM_CREATED_BY);
        let err = policies
            .remove_policy(&policy.id, policy.order)
            .await
            .expect_err("a seeded policy must be a system policy");
        assert_eq!(err.kind, StorageErrKind::Forbidden);
    }
}

const SEED_TEXTS: [&str; 3] = [
    "permit(principal, action, resource);",
    "forbid(principal, action, resource);",
    "permit(principal == Principal::\"admin\", action, resource);",
];

/// Counts the stored policies until `seeding` is cleared, at least once, and
/// returns every distinct count observed.
async fn count_policies_while(
    policies: &PostgresPolicyStorage,
    seeding: &AtomicBool,
) -> BTreeSet<usize> {
    let mut counts = BTreeSet::new();
    loop {
        let page = policies
            .get_policies_paginated(None, None, None, None, &[], None, None, 1, 50)
            .await
            .unwrap();
        counts.insert(page.items.len());
        if !seeding.load(Ordering::Relaxed) {
            return counts;
        }
    }
}

const SEED_ROUNDS: usize = 10;
const SEED_REPLICAS: usize = 4;

#[tokio::test]
async fn test_legacy_policy_without_hash_is_listed_and_read_by_id() {
    let (policies, _, pool) = connect_database_with_pool().await;

    let text = r#"permit(principal == Principal::"test-user", action == Action::"storage:read", resource == File::"/test.data");"#;
    let action = new_action();
    let principal = new_principal();
    let resource = new_resource();
    let id = insert_legacy_policy(
        &pool,
        text,
        Some(&action),
        Some(&principal),
        Some(&resource),
    )
    .await;

    let page = policies
        .get_policies_paginated(None, None, None, None, &[], None, None, 1, 10)
        .await
        .unwrap();
    assert_eq!(page.items.len(), 1);
    assert_eq!(page.items[0].id, id);
    assert_eq!(page.items[0].text, text);
    assert_eq!(page.items[0].action, Some(action));
    assert_eq!(page.items[0].principal, Some(principal));
    assert_eq!(page.items[0].resource, Some(resource));
    assert_eq!(page.items[0].policy_hash, test_canonical_hash(text));

    let policy = policies.get_policy_by_id(&id).await.unwrap();
    assert_eq!(policy, page.items[0]);
}

/// Inserts a row the way releases before 0.0.51 stored it: without a
/// `policy_hash`.
async fn insert_legacy_policy(
    pool: &Arc<dyn ConnectionPool>,
    text: &str,
    action: Option<&Action>,
    principal: Option<&Principal>,
    resource: Option<&Resource>,
) -> PolicyId {
    let client = pool.get().await.unwrap();
    let row = client
        .query_one(
            r#"INSERT INTO policies (action, principal, resource, policy) VALUES ($1, $2, $3, $4) RETURNING id"#,
            &[
                &action.map(|a| a.entity_id()),
                &principal.map(|p| p.id.as_str()),
                &resource.map(|r| r.to_string()),
                &text,
            ],
        )
        .await
        .unwrap();
    row.get(0)
}

#[tokio::test]
async fn test_policy_without_text_fails_reads_instead_of_panicking() {
    let (policies, _, pool) = connect_database_with_pool().await;
    let id: PolicyId = pool
        .get()
        .await
        .unwrap()
        .query_one(
            "INSERT INTO policies (policy) VALUES (NULL) RETURNING id",
            &[],
        )
        .await
        .unwrap()
        .get(0);
    let assert_text_error = |err: StorageErr| {
        assert_eq!(err.kind, StorageErrKind::Internal, "{}", err.msg);
        assert_eq!(
            err.msg,
            format!("Policy {id} is stored without policy text.")
        );
    };

    assert_text_error(
        policies
            .get_policies_paginated(None, None, None, None, &[], None, None, 1, 10)
            .await
            .unwrap_err(),
    );
    assert_text_error(policies.get_policy_by_id(&id).await.unwrap_err());
    assert_text_error(
        policies
            .get_policies(None, None, &[], None, &[])
            .await
            .unwrap_err(),
    );
    let batches = [PolicyQueryBatch {
        action: new_action(),
        resource: Some(new_resource()),
    }];
    assert_text_error(
        policies
            .get_policies_batched(Some(&new_principal()), &[], &batches, &[])
            .await
            .unwrap_err(),
    );
}

#[tokio::test]
async fn test_policy_with_hash_and_without_text_fails_writes_of_its_text() {
    let (policies, _, pool) = connect_database_with_pool().await;
    let text = "permit(principal, action, resource);";
    let stored = add_unscoped_policy(&policies, text, 5).await;
    pool.get()
        .await
        .unwrap()
        .execute(
            "UPDATE policies SET policy = NULL WHERE id = $1",
            &[&stored.id],
        )
        .await
        .unwrap();
    let assert_text_error = |err: StorageErr| {
        assert_eq!(err.kind, StorageErrKind::Internal, "{}", err.msg);
        assert_eq!(
            err.msg,
            format!("Policy {} is stored without policy text.", stored.id)
        );
    };

    assert_text_error(
        policies
            .get_policies_by_hashes(&[test_canonical_hash(text)])
            .await
            .unwrap_err(),
    );
    assert_text_error(
        policies
            .add_policy_batch(vec![new_policy_batch(text, 7)], &[Some(5)])
            .await
            .unwrap_err(),
    );
    assert_text_error(
        policies
            .set_system_policies(vec![new_policy_batch(text, 7)])
            .await
            .unwrap_err(),
    );

    let row = pool
        .get()
        .await
        .unwrap()
        .query_one(
            r#"SELECT "order", system FROM policies WHERE id = $1"#,
            &[&stored.id],
        )
        .await
        .unwrap();
    assert_eq!((row.get::<_, i32>(0), row.get::<_, bool>(1)), (5, false));
}

#[tokio::test]
async fn test_legacy_policies_without_hash_are_returned_for_evaluation() {
    let (policies, _, pool) = connect_database_with_pool().await;

    let scoped_text = r#"permit(principal == Principal::"test-user", action == Action::"storage:read", resource == File::"/test.data");"#;
    let global_text = "forbid(principal, action, resource);";
    let action = new_action();
    let principal = new_principal();
    let resource = new_resource();
    let scoped_id = insert_legacy_policy(
        &pool,
        scoped_text,
        Some(&action),
        Some(&principal),
        Some(&resource),
    )
    .await;
    let global_id = insert_legacy_policy(&pool, global_text, None, None, None).await;

    let expected = vec![
        (scoped_id, test_canonical_hash(scoped_text)),
        (global_id, test_canonical_hash(global_text)),
    ];

    let found = policies
        .get_policies(Some(&action), Some(&principal), &[], Some(&resource), &[])
        .await
        .unwrap();
    let found: Vec<(PolicyId, String)> = found.into_iter().map(|p| (p.id, p.policy_hash)).collect();
    assert_eq!(found, expected);

    let batches = vec![PolicyQueryBatch {
        action: action.clone(),
        resource: Some(resource.clone()),
    }];
    let found = policies
        .get_policies_batched(Some(&principal), &[], &batches, &[])
        .await
        .unwrap();
    let found: Vec<(PolicyId, String)> = found.into_iter().map(|p| (p.id, p.policy_hash)).collect();
    assert_eq!(found, expected);
}

/// A NULL `policy_hash` never conflicts, so writing the text of a legacy row
/// again inserts a second row. The new row's stored hash must equal the hash
/// computed for the legacy row on read.
#[tokio::test]
async fn test_rewriting_legacy_policy_text_stores_the_computed_hash() {
    let (policies, _, pool) = connect_database_with_pool().await;

    let single_text = r#"permit(principal == Principal::"test-user", action == Action::"storage:read", resource == File::"/test.data");"#;
    let batch_text = r#"forbid(principal == Principal::"test-user", action == Action::"storage:read", resource == File::"/test.data");"#;
    let action = new_action();
    let principal = new_principal();
    let resource = new_resource();
    let single_legacy_id = insert_legacy_policy(
        &pool,
        single_text,
        Some(&action),
        Some(&principal),
        Some(&resource),
    )
    .await;
    let batch_legacy_id = insert_legacy_policy(
        &pool,
        batch_text,
        Some(&action),
        Some(&principal),
        Some(&resource),
    )
    .await;
    let single_legacy = policies.get_policy_by_id(&single_legacy_id).await.unwrap();
    let batch_legacy = policies.get_policy_by_id(&batch_legacy_id).await.unwrap();

    let single = policies
        .add_policy(
            single_text,
            Some(&action),
            Some(&principal),
            None,
            Some(&resource),
            None,
            0,
            None,
            DEFAULT_CREATED_BY,
            None,
        )
        .await
        .unwrap();
    assert!(single.created);
    assert_ne!(single.policy.id, single_legacy_id);
    assert_eq!(single.policy.policy_hash, single_legacy.policy_hash);

    let processed = process_policy(batch_text, true).unwrap();
    let batch = policies
        .add_policy_batch(
            vec![PolicyDbBatch {
                policy: processed.text,
                action: processed.scopes.action,
                principal: processed.scopes.principal,
                group: processed.scopes.group,
                resource: processed.scopes.resource,
                resource_prefix: processed.scopes.resource_prefix,
                order: 0,
                system: false,
                created_by: DEFAULT_CREATED_BY.to_string(),
                comment: None,
                canonical_hash: processed.canonical_hash,
            }],
            &[None],
        )
        .await
        .unwrap();
    assert!(batch[0].created);
    assert_ne!(batch[0].policy.id, batch_legacy_id);
    assert_eq!(batch[0].policy.policy_hash, batch_legacy.policy_hash);

    let found = policies
        .get_policies_by_hashes(&[single_legacy.policy_hash, batch_legacy.policy_hash])
        .await
        .unwrap();
    let mut found_ids: Vec<PolicyId> = found.into_iter().map(|p| p.id).collect();
    found_ids.sort();
    assert_eq!(found_ids, vec![single.policy.id, batch[0].policy.id]);
}

#[tokio::test]
async fn test_legacy_policy_with_unparseable_text_is_read_with_empty_hash() {
    let (policies, _, pool) = connect_database_with_pool().await;

    let text = "not a cedar policy";
    let id = insert_legacy_policy(&pool, text, None, None, None).await;

    let policy = policies.get_policy_by_id(&id).await.unwrap();
    assert_eq!(policy.text, text);
    assert_eq!(policy.policy_hash, "");

    let found = policies
        .get_policies(Some(&new_action()), Some(&new_principal()), &[], None, &[])
        .await
        .unwrap();
    assert_eq!(found.len(), 1);
    assert_eq!(found[0].id, id);
    assert_eq!(found[0].policy_hash, "");
}
