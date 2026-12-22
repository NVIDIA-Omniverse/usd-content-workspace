// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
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

mod common;

use std::ops::Deref;

use assert_matches::assert_matches;
use rstest::{fixture, rstest};
use storage_service_protos::google::protobuf::Value;
use storage_service_test::mocks::permissions::{
    grpc::Service as GrpcPermissionService, rest::Service as RestPermissionService, Context, Decision, RuleSetGuard,
};
use tonic::{Code, Status};

use crate::common::clients::metadata::types::v1beta2::{
    BatchErrorEntry, DeleteMetadataBatchRequestEntry, DeleteMetadataBatchResponseEntry, GetMetadataBatchRequestEntry,
    GetMetadataBatchResponseEntry, QueryMetadataRequest, QueryMetadataResponse, QueryMetadataResponseEntry,
    ResourceLocation, ResourceLocationExt, UpdateMetadataBatchRequestEntry, UpdateMetadataBatchResponseEntry,
};
use crate::common::clients::metadata::v1beta2::Client as MetadataClient;
use crate::common::env::get_env;
use crate::common::random::{get_random_alphanumeric_string, get_random_path};
use crate::common::service::{Builder as StorageServiceBuilder, Service as StorageService};
use crate::common::types::Interface;

const EXEMPT_NAMESPACE: &str = "exempt";

const ROOT_S3_ENDPOINT: &str = "https://bucket.example";

const CONTENT_ETAG: &str = "\"e1\"";

#[derive(Debug, Copy, Clone)]
enum PermissionBackend {
    Rest,
    Grpc,
}

impl PermissionBackend {
    fn interface(self) -> Interface {
        match self {
            Self::Grpc => Interface::Grpc,
            Self::Rest => Interface::Rest,
        }
    }
}

/// The resource location kinds of the Metadata API v1beta2 that name the metadata of a resource address.
#[derive(Debug, Copy, Clone)]
enum Kind {
    ResourceAddress,
    ResourceAddressWithEtag,
    VersionedResourceAddress,
    VersionedResourceAddressWithEtag,
    FolderAddress,
}

impl Kind {
    /// Returns the location of this kind for a URI, which names an object without a trailing slash and a folder with
    /// one, because a resource address whose path ends in a slash is invalid.
    fn location(self, uri: &str) -> ResourceLocation {
        let object_uri = object_uri(uri);
        let versioned_uri = format!("{object_uri}?version-id=v1");

        match self {
            Self::ResourceAddress => ResourceLocation::resource_address(object_uri),
            Self::ResourceAddressWithEtag => ResourceLocation::content_at_resource_address(object_uri, CONTENT_ETAG),
            Self::VersionedResourceAddress => ResourceLocation::resource_address(versioned_uri),
            Self::VersionedResourceAddressWithEtag => {
                ResourceLocation::content_at_resource_address(versioned_uri, CONTENT_ETAG)
            },
            Self::FolderAddress => ResourceLocation::folder_address(uri),
        }
    }
}

/// Grants access to a URI either as an object or as a folder, and denies the other.
#[derive(Debug, Copy, Clone)]
enum Policy {
    ObjectsOnly,
    FoldersOnly,
}

impl Policy {
    fn apply_reads(self, rule_set: &RuleSetGuard, uri: &str) {
        match self {
            Self::ObjectsOnly => {
                rule_set.allow_object_read(object_uri(uri));
                rule_set.forbid_folder_read(uri);
            },
            Self::FoldersOnly => {
                rule_set.allow_folder_read(uri);
                rule_set.forbid_object_read(object_uri(uri));
            },
        }
    }

    fn apply_writes(self, rule_set: &RuleSetGuard, uri: &str) {
        match self {
            Self::ObjectsOnly => {
                rule_set.allow_object_write(object_uri(uri));
                rule_set.forbid_folder_write(uri);
            },
            Self::FoldersOnly => {
                rule_set.allow_folder_write(uri);
                rule_set.forbid_object_write(object_uri(uri));
            },
        }
    }
}

#[derive(Debug, Copy, Clone)]
struct ServiceSet<'a> {
    storage_service: &'a StorageService,
    permission_context: &'a Context,
}

impl ServiceSet<'_> {
    fn random_uri(&self) -> String {
        self.az_url_builder().path(get_random_path()).to_string()
    }

    /// Returns a random folder URI, which names the object of the same name without its trailing slash.
    fn random_folder_uri(&self) -> String {
        self.az_url_builder()
            .path(format!("{}/", get_random_path()))
            .to_string()
    }

    async fn create_random_metadata(&self, location: ResourceLocation, key: &str) -> (Value, String) {
        self.create_random_metadata_with_ns(location, key, None).await
    }

    async fn create_random_metadata_with_ns(
        &self,
        location: ResourceLocation,
        key: &str,
        namespace: Option<&str>,
    ) -> (Value, String) {
        use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

        // The location may name an object or a folder, so writes are allowed for both.
        let rule_set = self.permission_context.new_rule_set();
        rule_set.allow_object_write(location_uri(&location));
        rule_set.allow_folder_write(location_uri(&location));

        let value = create_random_value();
        let client = self.metadata_v1beta2_client(Interface::Grpc).await;
        let response = client
            .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
                requests: vec![UpdateMetadataBatchRequestEntry {
                    resource_location: Some(location),
                    user_metadata_key: key.into(),
                    user_metadata: Some(value.clone()),
                    expected_etag: None,
                    namespace: namespace.map(Into::into),
                }],
            })
            .await
            .expect("metadata update failed");

        (value, get_update_success_etag(&response.results[0]))
    }
}

impl Deref for ServiceSet<'_> {
    type Target = StorageService;

    fn deref(&self) -> &Self::Target {
        self.storage_service
    }
}

struct StorageFixture {
    rest_storage_service: StorageService,
    grpc_storage_service: StorageService,
    rest_permission_context: Context,
    grpc_permission_context: Context,
    _rest_permission_service: RestPermissionService,
    _grpc_permission_service: GrpcPermissionService,
}

impl StorageFixture {
    fn new(include_acl_in_all_keys: bool) -> Self {
        Self::with_az_permissions(include_acl_in_all_keys, true)
    }

    /// Build a fixture whose Azure endpoint either enforces the permission layer or opts out of it.
    fn with_az_permissions(include_acl_in_all_keys: bool, enable_az_permissions: bool) -> Self {
        Self::with_options(include_acl_in_all_keys, enable_az_permissions, |builder| builder)
    }

    /// Build a fixture whose metadata backend requires namespace permissions, except for the `EXEMPT_NAMESPACE`
    /// namespace.
    fn with_namespace_permissions(
        include_acl_in_all_keys: bool,
        enable_az_permissions: bool,
        action_names: Option<serde_json::Value>,
    ) -> Self {
        Self::with_options(include_acl_in_all_keys, enable_az_permissions, |builder| {
            let builder = builder.enable_metadata_namespace_permissions([EXEMPT_NAMESPACE]);
            if let Some(action_names) = action_names.clone() {
                builder.action_names(action_names)
            } else {
                builder
            }
        })
    }

    /// Build a fixture with an S3 endpoint at `ROOT_S3_ENDPOINT`, which has no path, bound to a metadata backend that
    /// requires namespace permissions.
    fn with_root_s3_namespace_permissions() -> Self {
        Self::with_options(false, true, |builder| {
            let env = get_env().unwrap_s3();

            builder
                .with_s3_config(serde_json::json!({
                    "endpoints": {
                        ROOT_S3_ENDPOINT: {
                            "credentials": {
                                "access_key": {
                                    "access_key_id": &env.access_key_id,
                                    "secret_access_key": &env.secret_access_key,
                                },
                            },
                            "endpoint_url": env.endpoint_url(),
                            "addressing_style": "path",
                            "metadata_backend": "default",
                        },
                    },
                }))
                .enable_metadata_namespace_permissions(Vec::<String>::new())
        })
    }

    fn with_options(
        include_acl_in_all_keys: bool,
        enable_az_permissions: bool,
        configure: impl Fn(StorageServiceBuilder) -> StorageServiceBuilder,
    ) -> Self {
        let rest_permission_context = Context::new();
        let rest_permission_service = RestPermissionService::new(rest_permission_context.clone());

        let grpc_permission_context = Context::new();
        let grpc_permission_service = GrpcPermissionService::new(grpc_permission_context.clone());

        Self {
            rest_storage_service: configure(
                StorageService::builder()
                    .enable_az_with_permissions(true, enable_az_permissions)
                    .enable_postgres_metadata()
                    .enable_permissions("rest", rest_permission_service.endpoint_url(), include_acl_in_all_keys),
            )
            .start(),
            grpc_storage_service: configure(
                StorageService::builder()
                    .enable_az_with_permissions(true, enable_az_permissions)
                    .enable_postgres_metadata()
                    .enable_permissions("grpc", grpc_permission_service.endpoint_url(), include_acl_in_all_keys),
            )
            .start(),
            _grpc_permission_service: grpc_permission_service,
            _rest_permission_service: rest_permission_service,
            rest_permission_context,
            grpc_permission_context,
        }
    }

    fn service_set<'a>(&'a self, backend: PermissionBackend) -> ServiceSet<'a> {
        match backend {
            PermissionBackend::Grpc => ServiceSet {
                storage_service: &self.grpc_storage_service,
                permission_context: &self.grpc_permission_context,
            },
            PermissionBackend::Rest => ServiceSet {
                storage_service: &self.rest_storage_service,
                permission_context: &self.rest_permission_context,
            },
        }
    }
}

#[fixture]
#[once]
fn storage_fixture() -> StorageFixture {
    StorageFixture::new(false)
}

#[fixture]
#[once]
fn storage_fixture_with_injected_metadata_acls() -> StorageFixture {
    StorageFixture::new(true)
}

// Requests against an endpoint that opted out of permission enforcement must succeed even when the configured rules
// deny access, because the permission service is never consulted.
#[fixture]
#[once]
fn bypassed_storage_fixture() -> StorageFixture {
    StorageFixture::with_az_permissions(false, false)
}

#[fixture]
#[once]
fn bypassed_storage_fixture_with_injected_metadata_acls() -> StorageFixture {
    StorageFixture::with_az_permissions(true, false)
}

#[fixture]
#[once]
fn namespace_storage_fixture() -> StorageFixture {
    StorageFixture::with_namespace_permissions(false, true, None)
}

#[fixture]
#[once]
fn namespace_storage_fixture_with_injected_metadata_acls() -> StorageFixture {
    StorageFixture::with_namespace_permissions(true, true, None)
}

#[fixture]
#[once]
fn bypassed_namespace_storage_fixture() -> StorageFixture {
    StorageFixture::with_namespace_permissions(false, false, None)
}

#[fixture]
#[once]
fn root_s3_namespace_storage_fixture() -> StorageFixture {
    StorageFixture::with_root_s3_namespace_permissions()
}

#[fixture]
#[once]
fn namespace_storage_fixture_with_action_names() -> StorageFixture {
    StorageFixture::with_namespace_permissions(
        false,
        true,
        Some(serde_json::json!({
            "get_metadata": "get-metadata",
            "update_metadata": "update-metadata",
        })),
    )
}

/// The batch holds a resource address and the content at a versioned resource address, checked as objects, and a
/// folder address, checked as a folder.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_all_permitted(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri_1 = service_set.random_uri();
    let resource_uri_2 = service_set.random_uri();
    let resource_uri_3 = service_set.random_folder_uri();
    rule_set.allow_object_read(&resource_uri_1);
    rule_set.allow_object_read(&resource_uri_2);
    rule_set.allow_folder_read(&resource_uri_3);
    let (value_1, etag_1) = service_set
        .create_random_metadata(Kind::ResourceAddress.location(&resource_uri_1), "key-1")
        .await;
    let (value_2, etag_2) = service_set
        .create_random_metadata(
            Kind::VersionedResourceAddressWithEtag.location(&resource_uri_2),
            "key-2",
        )
        .await;
    let (value_3, etag_3) = service_set
        .create_random_metadata(Kind::FolderAddress.location(&resource_uri_3), "key-3")
        .await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                create_get_entry(Kind::ResourceAddress.location(&resource_uri_1), "key-1"),
                create_get_entry(
                    Kind::VersionedResourceAddressWithEtag.location(&resource_uri_2),
                    "key-2",
                ),
                create_get_entry(Kind::FolderAddress.location(&resource_uri_3), "key-3"),
            ],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                create_get_success(0, value_1, etag_1),
                create_get_success(1, value_2, etag_2),
                create_get_success(2, value_3, etag_3),
            ],
        }
    );
}

/// The batch holds a resource address and the content at a versioned resource address, checked as objects, and a
/// folder address, checked as a folder.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_forbidden_reads_are_rejected(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri_1 = service_set.random_uri();
    let resource_uri_2 = service_set.random_uri();
    let resource_uri_3 = service_set.random_folder_uri();
    rule_set.allow_object_read(&resource_uri_2);
    service_set
        .create_random_metadata(Kind::ResourceAddress.location(&resource_uri_1), "key-1")
        .await;
    let (value, etag) = service_set
        .create_random_metadata(
            Kind::VersionedResourceAddressWithEtag.location(&resource_uri_2),
            "key-2",
        )
        .await;
    service_set
        .create_random_metadata(Kind::FolderAddress.location(&resource_uri_3), "key-3")
        .await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                create_get_entry(Kind::ResourceAddress.location(&resource_uri_1), "key-1"),
                create_get_entry(
                    Kind::VersionedResourceAddressWithEtag.location(&resource_uri_2),
                    "key-2",
                ),
                create_get_entry(Kind::FolderAddress.location(&resource_uri_3), "key-3"),
            ],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                create_get_error(0, create_forbidden_error()),
                create_get_success(1, value, etag),
                create_get_error(2, create_forbidden_error()),
            ],
        }
    );
}

/// The batch holds a resource address and the content at a versioned resource address, checked as objects, and a
/// folder address, checked as a folder.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_returns_acls(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri_1 = service_set.random_uri();
    let resource_uri_2 = service_set.random_uri();
    let resource_uri_3 = service_set.random_folder_uri();
    rule_set.allow_object_read(&resource_uri_2);
    rule_set.allow_folder_read(&resource_uri_3);
    rule_set.allow_folder_write(&resource_uri_3);
    let (value_2, etag_2) = service_set
        .create_random_metadata(
            Kind::VersionedResourceAddressWithEtag.location(&resource_uri_2),
            "key-2",
        )
        .await;
    let (value_3, etag_3) = service_set
        .create_random_metadata(Kind::FolderAddress.location(&resource_uri_3), "key-3")
        .await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                create_get_entry(Kind::ResourceAddress.location(&resource_uri_1), "acl"),
                create_get_entry(
                    Kind::VersionedResourceAddressWithEtag.location(&resource_uri_2),
                    "key-2",
                ),
                create_get_entry(Kind::FolderAddress.location(&resource_uri_3), "key-3"),
                create_get_entry(Kind::VersionedResourceAddressWithEtag.location(&resource_uri_2), "acl"),
                create_get_entry(Kind::FolderAddress.location(&resource_uri_3), "acl"),
            ],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                create_get_error(0, create_forbidden_error()),
                create_get_success(1, value_2, etag_2),
                create_get_success(2, value_3, etag_3),
                create_get_success(3, create_acls_value(["read"]), ""),
                create_get_success(4, create_acls_value(["read", "write"]), ""),
            ],
        }
    );
}

/// The batch holds a resource address and the content at a versioned resource address, checked as objects, and a
/// folder address, checked as a folder.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_invalid_uris_are_rejected(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    rule_set.allow_object_read(&resource_uri);
    let (value, etag) = service_set
        .create_random_metadata(Kind::VersionedResourceAddressWithEtag.location(&resource_uri), "key-1")
        .await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                create_get_entry(Kind::ResourceAddress.location("text"), "key-1"),
                create_get_entry(Kind::VersionedResourceAddressWithEtag.location(&resource_uri), "key-1"),
                create_get_entry(Kind::FolderAddress.location("text"), "key-3"),
            ],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                create_get_error(0, create_invalid_resource_uri_error()),
                create_get_success(1, value, etag),
                create_get_error(2, create_invalid_resource_uri_error()),
            ],
        }
    );
}

/// The batch holds a resource address and the content at a versioned resource address, checked as objects, and a
/// folder address, checked as a folder.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_mixed_rejections(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri_1 = service_set.random_uri();
    let resource_uri_2 = service_set.random_uri();
    rule_set.allow_object_read(&resource_uri_2);
    let (value_2, etag_2) = service_set
        .create_random_metadata(
            Kind::VersionedResourceAddressWithEtag.location(&resource_uri_2),
            "key-2",
        )
        .await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                create_get_entry(Kind::ResourceAddress.location(&resource_uri_1), "key-1"),
                create_get_entry(
                    Kind::VersionedResourceAddressWithEtag.location(&resource_uri_2),
                    "key-2",
                ),
                create_get_entry(Kind::FolderAddress.location("text"), "key-3"),
            ],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                create_get_error(0, create_forbidden_error()),
                create_get_success(1, value_2, etag_2),
                create_get_error(2, create_invalid_resource_uri_error()),
            ],
        }
    );
}

/// The batch holds a resource address and the content at a versioned resource address, checked as objects, and a
/// folder address, checked as a folder.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_all_invalid_uris_are_rejected(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = storage_fixture.service_set(backend);
    let client = service_set.metadata_v1beta2_client(interface).await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                create_get_entry(Kind::ResourceAddress.location("text-a"), "key-a"),
                create_get_entry(Kind::VersionedResourceAddressWithEtag.location("text-b"), "key-b"),
                create_get_entry(Kind::FolderAddress.location("text-c"), "key-c"),
            ],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                create_get_error(0, create_invalid_resource_uri_error()),
                create_get_error(1, create_invalid_resource_uri_error()),
                create_get_error(2, create_invalid_resource_uri_error()),
            ],
        }
    );
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_applies_different_policies_to_objects_and_folders(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let object_uri = service_set.random_folder_uri();
    let folder_uri = service_set.random_folder_uri();
    Policy::ObjectsOnly.apply_reads(&rule_set, &object_uri);
    Policy::FoldersOnly.apply_reads(&rule_set, &folder_uri);
    let (value_1, etag_1) = service_set
        .create_random_metadata(Kind::ResourceAddress.location(&object_uri), "key")
        .await;
    let (value_2, etag_2) = service_set
        .create_random_metadata(Kind::ResourceAddressWithEtag.location(&object_uri), "key")
        .await;
    let (value_3, etag_3) = service_set
        .create_random_metadata(Kind::VersionedResourceAddress.location(&object_uri), "key")
        .await;
    let (value_4, etag_4) = service_set
        .create_random_metadata(Kind::VersionedResourceAddressWithEtag.location(&object_uri), "key")
        .await;
    let (value_5, etag_5) = service_set
        .create_random_metadata(Kind::FolderAddress.location(&folder_uri), "key")
        .await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                create_get_entry(Kind::ResourceAddress.location(&object_uri), "key"),
                create_get_entry(Kind::ResourceAddressWithEtag.location(&object_uri), "key"),
                create_get_entry(Kind::VersionedResourceAddress.location(&object_uri), "key"),
                create_get_entry(Kind::VersionedResourceAddressWithEtag.location(&object_uri), "key"),
                create_get_entry(Kind::FolderAddress.location(&object_uri), "key"),
                create_get_entry(Kind::ResourceAddress.location(&folder_uri), "key"),
                create_get_entry(Kind::ResourceAddressWithEtag.location(&folder_uri), "key"),
                create_get_entry(Kind::VersionedResourceAddress.location(&folder_uri), "key"),
                create_get_entry(Kind::VersionedResourceAddressWithEtag.location(&folder_uri), "key"),
                create_get_entry(Kind::FolderAddress.location(&folder_uri), "key"),
            ],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                create_get_success(0, value_1, etag_1),
                create_get_success(1, value_2, etag_2),
                create_get_success(2, value_3, etag_3),
                create_get_success(3, value_4, etag_4),
                create_get_error(4, create_forbidden_error()),
                create_get_error(5, create_forbidden_error()),
                create_get_error(6, create_forbidden_error()),
                create_get_error(7, create_forbidden_error()),
                create_get_error(8, create_forbidden_error()),
                create_get_success(9, value_5, etag_5),
            ],
        }
    );
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc, 0)]
#[case(PermissionBackend::Rest, Interface::Rest, 1)]
#[case(PermissionBackend::Rest, Interface::Rest, 2)]
#[case(PermissionBackend::Rest, Interface::Rest, 4)]
#[test_log::test(tokio::test)]
async fn test_query_metadata_returns_injected_acls(
    storage_fixture_with_injected_metadata_acls: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
    #[case] page_size_hint: usize,
) {
    let service_set = storage_fixture_with_injected_metadata_acls.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let (value_1, etag_1) = service_set
        .create_random_metadata(Kind::VersionedResourceAddressWithEtag.location(&resource_uri), "0")
        .await;
    let (value_2, etag_2) = service_set
        .create_random_metadata(Kind::VersionedResourceAddressWithEtag.location(&resource_uri), "1")
        .await;
    rule_set.allow_object_read(&resource_uri);

    let response = query_metadata_with_page_size_hint_sorted(
        &client,
        QueryMetadataRequest {
            resource_location: Some(Kind::VersionedResourceAddressWithEtag.location(&resource_uri)),
            namespace: None,
        },
        page_size_hint,
    )
    .await
    .expect("failed to query metadata");

    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![
                create_query_entry("0", value_1, etag_1),
                create_query_entry("1", value_2, etag_2),
                create_query_entry("acl", create_acls_value(["read"]), ""),
            ],
        }
    );
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_query_metadata_returns_injected_acls_for_empty_downstream_metadata(
    storage_fixture_with_injected_metadata_acls: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    let service_set = storage_fixture_with_injected_metadata_acls.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    rule_set.allow_object_read(&resource_uri);

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(Kind::VersionedResourceAddressWithEtag.location(&resource_uri)),
            namespace: None,
        })
        .await
        .expect("failed to query metadata");

    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![create_query_entry("acl", create_acls_value(["read"]), "")],
        }
    );
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_query_metadata_forbidden_read_is_rejected(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    rule_set.forbid_object_read(&resource_uri);

    let status = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(Kind::VersionedResourceAddressWithEtag.location(&resource_uri)),
            namespace: None,
        })
        .await
        .expect_err("query metadata is expected to fail");

    assert_eq!(status.code(), Code::PermissionDenied);
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_query_metadata_with_injected_acls_forbidden_read_is_rejected(
    storage_fixture_with_injected_metadata_acls: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    let service_set = storage_fixture_with_injected_metadata_acls.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    rule_set.forbid_object_read(&resource_uri);

    let status = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(Kind::VersionedResourceAddressWithEtag.location(&resource_uri)),
            namespace: None,
        })
        .await
        .expect_err("query metadata is expected to fail");

    assert_eq!(status.code(), Code::PermissionDenied);
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_query_metadata_invalid_uri_is_rejected(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    let service_set = storage_fixture.service_set(backend);
    let client = service_set.metadata_v1beta2_client(interface).await;

    let status = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(Kind::VersionedResourceAddressWithEtag.location("text")),
            namespace: None,
        })
        .await
        .expect_err("query metadata is expected to fail");

    assert_eq!(status.code(), Code::InvalidArgument);
}

#[rstest]
#[case(Kind::ResourceAddress, Policy::ObjectsOnly)]
#[case(Kind::ResourceAddressWithEtag, Policy::ObjectsOnly)]
#[case(Kind::VersionedResourceAddress, Policy::ObjectsOnly)]
#[case(Kind::VersionedResourceAddressWithEtag, Policy::ObjectsOnly)]
#[case(Kind::FolderAddress, Policy::FoldersOnly)]
#[test_log::test(tokio::test)]
async fn test_query_metadata_applies_different_policies_to_objects_and_folders(
    storage_fixture: &StorageFixture,
    #[case] kind: Kind,
    #[case] policy: Policy,
    #[values(PermissionBackend::Grpc, PermissionBackend::Rest)] backend: PermissionBackend,
) {
    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(backend.interface()).await;
    let resource_uri = service_set.random_folder_uri();
    let (value, etag) = service_set
        .create_random_metadata(kind.location(&resource_uri), "a")
        .await;
    policy.apply_reads(&rule_set, &resource_uri);

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(kind.location(&resource_uri)),
            namespace: None,
        })
        .await
        .expect("failed to query metadata");

    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![create_query_entry("a", value, etag)],
        }
    );
}

#[rstest]
#[case(Kind::ResourceAddress, Policy::FoldersOnly)]
#[case(Kind::ResourceAddressWithEtag, Policy::FoldersOnly)]
#[case(Kind::VersionedResourceAddress, Policy::FoldersOnly)]
#[case(Kind::VersionedResourceAddressWithEtag, Policy::FoldersOnly)]
#[case(Kind::FolderAddress, Policy::ObjectsOnly)]
#[test_log::test(tokio::test)]
async fn test_query_metadata_location_forbidden_by_the_policy_of_its_type_is_rejected(
    storage_fixture: &StorageFixture,
    #[case] kind: Kind,
    #[case] policy: Policy,
    #[values(PermissionBackend::Grpc, PermissionBackend::Rest)] backend: PermissionBackend,
) {
    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(backend.interface()).await;
    let resource_uri = service_set.random_folder_uri();
    service_set
        .create_random_metadata(kind.location(&resource_uri), "a")
        .await;
    policy.apply_reads(&rule_set, &resource_uri);

    let status = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(kind.location(&resource_uri)),
            namespace: None,
        })
        .await
        .expect_err("query metadata is expected to fail");

    assert_eq!(status.code(), Code::PermissionDenied);
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_update_metadata_batch_all_permitted(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest,
    };

    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri_1 = service_set.random_uri();
    let resource_uri_2 = service_set.random_uri();
    let resource_uri_3 = service_set.random_uri();
    let resource_uri_4 = service_set.random_uri();
    let resource_uri_5 = service_set.random_folder_uri();
    rule_set.allow_object_write(&resource_uri_1);
    rule_set.allow_object_write(&resource_uri_2);
    rule_set.allow_object_write(&resource_uri_3);
    rule_set.allow_object_write(&resource_uri_4);
    rule_set.allow_folder_write(&resource_uri_5);

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                create_update_entry(Kind::ResourceAddress.location(&resource_uri_1), "key-a"),
                create_update_entry(Kind::ResourceAddressWithEtag.location(&resource_uri_2), "key-b"),
                create_update_entry(Kind::VersionedResourceAddress.location(&resource_uri_3), "key-c"),
                create_update_entry(
                    Kind::VersionedResourceAddressWithEtag.location(&resource_uri_4),
                    "key-d",
                ),
                create_update_entry(Kind::FolderAddress.location(&resource_uri_5), "key-e"),
            ],
        })
        .await
        .expect("metadata update failed");

    assert_matches!(&response.results[0].outcome, Some(Outcome::Success(success)) if !success.etag.is_empty());
    assert_matches!(&response.results[1].outcome, Some(Outcome::Success(success)) if !success.etag.is_empty());
    assert_matches!(&response.results[2].outcome, Some(Outcome::Success(success)) if !success.etag.is_empty());
    assert_matches!(&response.results[3].outcome, Some(Outcome::Success(success)) if !success.etag.is_empty());
    assert_matches!(&response.results[4].outcome, Some(Outcome::Success(success)) if !success.etag.is_empty());
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_update_metadata_batch_forbidden_writes_are_all_rejected(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{UpdateMetadataBatchRequest, UpdateMetadataBatchResponse};

    let service_set = storage_fixture.service_set(backend);
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri_1 = service_set.random_uri();
    let resource_uri_2 = service_set.random_uri();
    let resource_uri_3 = service_set.random_uri();
    let resource_uri_4 = service_set.random_uri();
    let resource_uri_5 = service_set.random_folder_uri();

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                create_update_entry(Kind::ResourceAddress.location(&resource_uri_1), "key"),
                create_update_entry(Kind::ResourceAddressWithEtag.location(&resource_uri_2), "key"),
                create_update_entry(Kind::VersionedResourceAddress.location(&resource_uri_3), "key"),
                create_update_entry(Kind::VersionedResourceAddressWithEtag.location(&resource_uri_4), "key"),
                create_update_entry(Kind::FolderAddress.location(&resource_uri_5), "key"),
            ],
        })
        .await
        .expect("metadata update failed");

    assert_eq!(
        response,
        UpdateMetadataBatchResponse {
            results: vec![
                create_update_error(0, create_forbidden_error()),
                create_update_error(1, create_forbidden_error()),
                create_update_error(2, create_forbidden_error()),
                create_update_error(3, create_forbidden_error()),
                create_update_error(4, create_forbidden_error()),
            ],
        }
    );
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_update_metadata_batch_forbidden_writes_are_rejected(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest,
    };

    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let object_uri = service_set.random_folder_uri();
    let folder_uri = service_set.random_folder_uri();
    let forbidden_error = create_forbidden_error();
    Policy::ObjectsOnly.apply_writes(&rule_set, &object_uri);
    Policy::FoldersOnly.apply_writes(&rule_set, &folder_uri);

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                create_update_entry(Kind::ResourceAddress.location(&object_uri), "1"),
                create_update_entry(Kind::ResourceAddressWithEtag.location(&object_uri), "2"),
                create_update_entry(Kind::VersionedResourceAddress.location(&object_uri), "3"),
                create_update_entry(Kind::VersionedResourceAddressWithEtag.location(&object_uri), "4"),
                create_update_entry(Kind::FolderAddress.location(&object_uri), "5"),
                create_update_entry(Kind::ResourceAddress.location(&folder_uri), "6"),
                create_update_entry(Kind::ResourceAddressWithEtag.location(&folder_uri), "7"),
                create_update_entry(Kind::VersionedResourceAddress.location(&folder_uri), "8"),
                create_update_entry(Kind::VersionedResourceAddressWithEtag.location(&folder_uri), "9"),
                create_update_entry(Kind::FolderAddress.location(&folder_uri), "10"),
            ],
        })
        .await
        .expect("metadata update failed");

    assert_matches!(&response.results[0].outcome, Some(Outcome::Success(_)));
    assert_matches!(&response.results[1].outcome, Some(Outcome::Success(_)));
    assert_matches!(&response.results[2].outcome, Some(Outcome::Success(_)));
    assert_matches!(&response.results[3].outcome, Some(Outcome::Success(_)));
    assert_matches!(&response.results[4].outcome, Some(Outcome::Error(error)) if error == &forbidden_error);
    assert_matches!(&response.results[5].outcome, Some(Outcome::Error(error)) if error == &forbidden_error);
    assert_matches!(&response.results[6].outcome, Some(Outcome::Error(error)) if error == &forbidden_error);
    assert_matches!(&response.results[7].outcome, Some(Outcome::Error(error)) if error == &forbidden_error);
    assert_matches!(&response.results[8].outcome, Some(Outcome::Error(error)) if error == &forbidden_error);
    assert_matches!(&response.results[9].outcome, Some(Outcome::Success(_)));
}

/// The batch holds a resource address and the content at a versioned resource address, checked as objects, and a
/// folder address, checked as a folder.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_update_metadata_batch_acl_writes_are_rejected(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest,
    };

    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri_1 = service_set.random_uri();
    let resource_uri_2 = service_set.random_uri();
    let resource_uri_3 = service_set.random_folder_uri();
    let not_editable_error = create_metadata_key_not_editable_error();
    rule_set.allow_object_write(&resource_uri_1);
    rule_set.allow_object_write(&resource_uri_2);
    rule_set.allow_folder_write(&resource_uri_3);

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                create_update_entry(Kind::ResourceAddress.location(&resource_uri_1), "key"),
                create_update_entry(Kind::VersionedResourceAddressWithEtag.location(&resource_uri_2), "acl"),
                create_update_entry(Kind::FolderAddress.location(&resource_uri_3), "key"),
            ],
        })
        .await
        .expect("metadata update failed");

    assert_matches!(&response.results[0].outcome, Some(Outcome::Success(_)));
    assert_matches!(&response.results[1].outcome, Some(Outcome::Error(error)) if error == &not_editable_error);
    assert_matches!(&response.results[2].outcome, Some(Outcome::Success(_)));
}

/// The batch holds a resource address and the content at a versioned resource address, checked as objects, and a
/// folder address, checked as a folder.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_update_metadata_batch_invalid_uris_are_rejected(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest,
    };

    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let invalid_error = create_invalid_resource_uri_error();
    rule_set.allow_object_write(&resource_uri);

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                create_update_entry(Kind::ResourceAddress.location("text-1"), "key"),
                create_update_entry(Kind::VersionedResourceAddressWithEtag.location(&resource_uri), "key"),
                create_update_entry(Kind::FolderAddress.location("text-2"), "key"),
            ],
        })
        .await
        .expect("metadata update failed");

    assert_matches!(&response.results[0].outcome, Some(Outcome::Error(error)) if error == &invalid_error);
    assert_matches!(&response.results[1].outcome, Some(Outcome::Success(_)));
    assert_matches!(&response.results[2].outcome, Some(Outcome::Error(error)) if error == &invalid_error);
}

/// The batch holds a resource address and the content at a versioned resource address, checked as objects, and a
/// folder address, checked as a folder.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_batch_all_permitted(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{DeleteMetadataBatchRequest, DeleteMetadataBatchResponse};

    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri_1 = service_set.random_uri();
    let resource_uri_2 = service_set.random_uri();
    let resource_uri_3 = service_set.random_folder_uri();
    rule_set.allow_object_write(&resource_uri_1);
    rule_set.allow_object_write(&resource_uri_2);
    rule_set.allow_folder_write(&resource_uri_3);

    let response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                create_delete_entry(Kind::ResourceAddress.location(&resource_uri_1), "1"),
                create_delete_entry(Kind::VersionedResourceAddressWithEtag.location(&resource_uri_2), "2"),
                create_delete_entry(Kind::FolderAddress.location(&resource_uri_3), "3"),
            ],
        })
        .await
        .expect("metadata delete failed");

    assert_eq!(
        response,
        DeleteMetadataBatchResponse {
            results: vec![
                create_delete_success(0),
                create_delete_success(1),
                create_delete_success(2),
            ],
        }
    );
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_batch_forbidden_writes_are_rejected(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{DeleteMetadataBatchRequest, DeleteMetadataBatchResponse};

    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let object_uri = service_set.random_folder_uri();
    let folder_uri = service_set.random_folder_uri();
    Policy::ObjectsOnly.apply_writes(&rule_set, &object_uri);
    Policy::FoldersOnly.apply_writes(&rule_set, &folder_uri);

    let response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                create_delete_entry(Kind::ResourceAddress.location(&object_uri), "1"),
                create_delete_entry(Kind::ResourceAddressWithEtag.location(&object_uri), "2"),
                create_delete_entry(Kind::VersionedResourceAddress.location(&object_uri), "3"),
                create_delete_entry(Kind::VersionedResourceAddressWithEtag.location(&object_uri), "4"),
                create_delete_entry(Kind::FolderAddress.location(&object_uri), "5"),
                create_delete_entry(Kind::ResourceAddress.location(&folder_uri), "6"),
                create_delete_entry(Kind::ResourceAddressWithEtag.location(&folder_uri), "7"),
                create_delete_entry(Kind::VersionedResourceAddress.location(&folder_uri), "8"),
                create_delete_entry(Kind::VersionedResourceAddressWithEtag.location(&folder_uri), "9"),
                create_delete_entry(Kind::FolderAddress.location(&folder_uri), "10"),
            ],
        })
        .await
        .expect("metadata delete failed");

    assert_eq!(
        response,
        DeleteMetadataBatchResponse {
            results: vec![
                create_delete_success(0),
                create_delete_success(1),
                create_delete_success(2),
                create_delete_success(3),
                create_delete_error(4, create_forbidden_error()),
                create_delete_error(5, create_forbidden_error()),
                create_delete_error(6, create_forbidden_error()),
                create_delete_error(7, create_forbidden_error()),
                create_delete_error(8, create_forbidden_error()),
                create_delete_success(9),
            ],
        }
    );
}

/// The batch holds a resource address and the content at a versioned resource address, checked as objects, and a
/// folder address, checked as a folder.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_batch_acl_writes_are_rejected(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{DeleteMetadataBatchRequest, DeleteMetadataBatchResponse};

    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri_1 = service_set.random_uri();
    let resource_uri_2 = service_set.random_uri();
    let resource_uri_3 = service_set.random_folder_uri();
    rule_set.allow_object_write(&resource_uri_1);
    rule_set.allow_object_write(&resource_uri_2);
    rule_set.allow_folder_write(&resource_uri_3);

    let response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                create_delete_entry(Kind::ResourceAddress.location(&resource_uri_1), "acl"),
                create_delete_entry(Kind::VersionedResourceAddressWithEtag.location(&resource_uri_2), "key"),
                create_delete_entry(Kind::FolderAddress.location(&resource_uri_3), "acl"),
            ],
        })
        .await
        .expect("metadata delete failed");

    assert_eq!(
        response,
        DeleteMetadataBatchResponse {
            results: vec![
                create_delete_error(0, create_metadata_key_not_editable_error()),
                create_delete_success(1),
                create_delete_error(2, create_metadata_key_not_editable_error()),
            ],
        }
    );
}

/// The batch holds a resource address and the content at a versioned resource address, checked as objects, and a
/// folder address, checked as a folder.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_batch_invalid_uris_are_rejected(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{DeleteMetadataBatchRequest, DeleteMetadataBatchResponse};

    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    rule_set.allow_object_write(&resource_uri);

    let response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                create_delete_entry(Kind::ResourceAddress.location("text-1"), "key"),
                create_delete_entry(Kind::VersionedResourceAddressWithEtag.location(&resource_uri), "acl"),
                create_delete_entry(Kind::FolderAddress.location("text-2"), "key"),
                create_delete_entry(Kind::VersionedResourceAddressWithEtag.location(&resource_uri), "key"),
            ],
        })
        .await
        .expect("metadata delete failed");

    assert_eq!(
        response,
        DeleteMetadataBatchResponse {
            results: vec![
                create_delete_error(0, create_invalid_resource_uri_error()),
                create_delete_error(1, create_metadata_key_not_editable_error()),
                create_delete_error(2, create_invalid_resource_uri_error()),
                create_delete_success(3),
            ],
        }
    );
}

/// The batch holds a resource address and the content at a versioned resource address, checked as objects, and a
/// folder address, checked as a folder.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_batch_all_invalid_uris_are_rejected(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{DeleteMetadataBatchRequest, DeleteMetadataBatchResponse};

    let service_set = storage_fixture.service_set(backend);
    let client = service_set.metadata_v1beta2_client(interface).await;

    let response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                create_delete_entry(Kind::ResourceAddress.location("text-1"), "key"),
                create_delete_entry(Kind::VersionedResourceAddressWithEtag.location("text-2"), "key"),
                create_delete_entry(Kind::FolderAddress.location("text-3"), "key"),
            ],
        })
        .await
        .expect("metadata delete failed");

    assert_eq!(
        response,
        DeleteMetadataBatchResponse {
            results: vec![
                create_delete_error(0, create_invalid_resource_uri_error()),
                create_delete_error(1, create_invalid_resource_uri_error()),
                create_delete_error(2, create_invalid_resource_uri_error()),
            ],
        }
    );
}

/// The batch holds a resource address and the content at a versioned resource address, checked as objects, and a
/// folder address, checked as a folder.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_bypassed_endpoint_get_metadata_batch_succeeds_despite_deny_rules(
    bypassed_storage_fixture: &StorageFixture,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = bypassed_storage_fixture.service_set(PermissionBackend::Grpc);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(Interface::Grpc).await;
    let resource_uri_1 = service_set.random_uri();
    let resource_uri_2 = service_set.random_uri();
    let resource_uri_3 = service_set.random_folder_uri();
    let (value_1, etag_1) = service_set
        .create_random_metadata(Kind::ResourceAddress.location(&resource_uri_1), "key-1")
        .await;
    let (value_2, etag_2) = service_set
        .create_random_metadata(
            Kind::VersionedResourceAddressWithEtag.location(&resource_uri_2),
            "key-2",
        )
        .await;
    let (value_3, etag_3) = service_set
        .create_random_metadata(Kind::FolderAddress.location(&resource_uri_3), "key-3")
        .await;
    rule_set.forbid_object_read(&resource_uri_1);
    rule_set.forbid_object_read(&resource_uri_2);
    rule_set.forbid_folder_read(&resource_uri_3);

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                create_get_entry(Kind::ResourceAddress.location(&resource_uri_1), "key-1"),
                create_get_entry(
                    Kind::VersionedResourceAddressWithEtag.location(&resource_uri_2),
                    "key-2",
                ),
                create_get_entry(Kind::FolderAddress.location(&resource_uri_3), "key-3"),
            ],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                create_get_success(0, value_1, etag_1),
                create_get_success(1, value_2, etag_2),
                create_get_success(2, value_3, etag_3),
            ],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_doesnt_include_acl_in_nondefault_ns(
    storage_fixture_with_injected_metadata_acls: &StorageFixture,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = storage_fixture_with_injected_metadata_acls.service_set(PermissionBackend::Grpc);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(Interface::Grpc).await;
    let resource_uri = service_set.random_uri();
    rule_set.allow_object_read(&resource_uri);
    let (value, etag) = service_set
        .create_random_metadata_with_ns(ResourceLocation::resource_address(&resource_uri), "a", Some("custom"))
        .await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                create_get_entry_with_ns(ResourceLocation::resource_address(&resource_uri), "a", "custom"),
                create_get_entry_with_ns(ResourceLocation::resource_address(&resource_uri), "acl", "custom"),
            ],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                create_get_success(0, value, etag),
                create_get_error(1, create_not_found_error()),
            ],
        }
    );
}

/// The batch holds a resource address and the content at a versioned resource address, checked as objects, and a
/// folder address, checked as a folder.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_bypassed_endpoint_get_metadata_batch_returns_all_acls(
    bypassed_storage_fixture_with_injected_metadata_acls: &StorageFixture,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = bypassed_storage_fixture_with_injected_metadata_acls.service_set(PermissionBackend::Grpc);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(Interface::Grpc).await;
    let resource_uri_1 = service_set.random_uri();
    let resource_uri_2 = service_set.random_uri();
    let resource_uri_3 = service_set.random_folder_uri();
    rule_set.forbid_object_read(&resource_uri_1);
    rule_set.forbid_object_read(&resource_uri_2);
    rule_set.forbid_folder_read(&resource_uri_3);

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                create_get_entry(Kind::ResourceAddress.location(&resource_uri_1), "acl"),
                create_get_entry(Kind::VersionedResourceAddressWithEtag.location(&resource_uri_2), "acl"),
                create_get_entry(Kind::FolderAddress.location(&resource_uri_3), "acl"),
            ],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                create_get_success(0, create_acls_value(["read", "write"]), ""),
                create_get_success(1, create_acls_value(["read", "write"]), ""),
                create_get_success(2, create_acls_value(["read", "write"]), ""),
            ],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_bypassed_endpoint_query_metadata_returns_all_acls(
    bypassed_storage_fixture_with_injected_metadata_acls: &StorageFixture,
) {
    let service_set = bypassed_storage_fixture_with_injected_metadata_acls.service_set(PermissionBackend::Grpc);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(Interface::Grpc).await;
    let resource_uri = service_set.random_uri();
    let (value, etag) = service_set
        .create_random_metadata(Kind::VersionedResourceAddressWithEtag.location(&resource_uri), "0")
        .await;
    rule_set.forbid_object_read(&resource_uri);

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(Kind::VersionedResourceAddressWithEtag.location(&resource_uri)),
            namespace: None,
        })
        .await
        .expect("failed to query metadata");

    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![
                create_query_entry("0", value, etag),
                create_query_entry("acl", create_acls_value(["read", "write"]), ""),
            ],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_bypassed_endpoint_query_metadata_doesnt_include_acl(bypassed_storage_fixture: &StorageFixture) {
    let service_set = bypassed_storage_fixture.service_set(PermissionBackend::Grpc);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(Interface::Grpc).await;
    let resource_uri = service_set.random_uri();
    let (value, etag) = service_set
        .create_random_metadata(Kind::VersionedResourceAddressWithEtag.location(&resource_uri), "0")
        .await;
    rule_set.forbid_object_read(&resource_uri);

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(Kind::VersionedResourceAddressWithEtag.location(&resource_uri)),
            namespace: None,
        })
        .await
        .expect("failed to query metadata");

    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![create_query_entry("0", value, etag)],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_metadata_doesnt_include_acl_in_nondefault_ns(
    storage_fixture_with_injected_metadata_acls: &StorageFixture,
) {
    let service_set = storage_fixture_with_injected_metadata_acls.service_set(PermissionBackend::Grpc);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(Interface::Grpc).await;
    let resource_uri = service_set.random_uri();
    rule_set.allow_object_read(&resource_uri);
    let (value, etag) = service_set
        .create_random_metadata_with_ns(ResourceLocation::resource_address(&resource_uri), "a", Some("custom"))
        .await;

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(ResourceLocation::resource_address(&resource_uri)),
            namespace: Some("custom".into()),
        })
        .await
        .expect("failed to query metadata");

    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![create_query_entry("a", value, etag)],
        }
    );
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_get_metadata_batch_forbidden_namespace_or_object_is_rejected(
    namespace_storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = namespace_storage_fixture.service_set(backend);
    let client = service_set.metadata_v1beta2_client(interface).await;
    let allowed_uri_1 = service_set.random_uri();
    let allowed_uri_2 = service_set.random_uri();
    let forbidden_uri = service_set.random_uri();
    let allowed_namespace = get_random_namespace();
    let denied_namespace = get_random_namespace();
    let missing_namespace = get_random_namespace();
    let ((value_1, etag_1), (value_2, etag_2)) = {
        let write_rule_set = service_set.permission_context.new_rule_set();
        write_rule_set.set_metadata_namespace_decision(&allowed_namespace, "write", Decision::Allow);

        (
            service_set
                .create_random_metadata_with_ns(
                    ResourceLocation::resource_address(&allowed_uri_1),
                    "key",
                    Some(&allowed_namespace),
                )
                .await,
            service_set
                .create_random_metadata_with_ns(
                    ResourceLocation::resource_address(&allowed_uri_2),
                    "key",
                    Some(&allowed_namespace),
                )
                .await,
        )
    };
    let rule_set = service_set.permission_context.new_rule_set();
    rule_set.allow_object_read(&allowed_uri_1);
    rule_set.allow_object_read(&allowed_uri_2);
    rule_set.forbid_object_read(&forbidden_uri);
    rule_set.set_metadata_namespace_decision(&allowed_namespace, "read", Decision::Allow);
    rule_set.set_metadata_namespace_decision(&denied_namespace, "read", Decision::Deny);

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                create_get_entry_with_ns(
                    ResourceLocation::resource_address(&allowed_uri_1),
                    "key",
                    &denied_namespace,
                ),
                create_get_entry_with_ns(
                    ResourceLocation::resource_address(&allowed_uri_1),
                    "key",
                    &allowed_namespace,
                ),
                create_get_entry_with_ns(
                    ResourceLocation::resource_address(&allowed_uri_1),
                    "key",
                    &missing_namespace,
                ),
                create_get_entry_with_ns(
                    ResourceLocation::resource_address(&forbidden_uri),
                    "key",
                    &allowed_namespace,
                ),
                create_get_entry_with_ns(
                    ResourceLocation::resource_address(&allowed_uri_2),
                    "key",
                    &allowed_namespace,
                ),
            ],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                create_get_error(0, create_forbidden_error()),
                create_get_success(1, value_1, etag_1),
                create_get_error(2, create_forbidden_error()),
                create_get_error(3, create_forbidden_error()),
                create_get_success(4, value_2, etag_2),
            ],
        }
    );
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_update_metadata_batch_forbidden_namespace_or_object_is_rejected(
    namespace_storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, GetMetadataBatchRequest, GetMetadataBatchResponse,
        UpdateMetadataBatchRequest,
    };

    let service_set = namespace_storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let allowed_uri = service_set.random_uri();
    let forbidden_uri = service_set.random_uri();
    let allowed_namespace = get_random_namespace();
    let denied_namespace = get_random_namespace();
    let missing_namespace = get_random_namespace();
    let value_1 = create_random_value();
    let value_2 = create_random_value();
    let forbidden_error = create_forbidden_error();
    rule_set.allow_object_read(&allowed_uri);
    rule_set.allow_object_write(&allowed_uri);
    rule_set.forbid_object_write(&forbidden_uri);
    rule_set.set_metadata_namespace_decision(&allowed_namespace, "read", Decision::Allow);
    rule_set.set_metadata_namespace_decision(&allowed_namespace, "write", Decision::Allow);
    rule_set.set_metadata_namespace_decision(&denied_namespace, "write", Decision::Deny);

    let update_response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                create_update_entry_with_ns(
                    ResourceLocation::resource_address(&allowed_uri),
                    "key-1",
                    value_1.clone(),
                    &allowed_namespace,
                ),
                create_update_entry_with_ns(
                    ResourceLocation::resource_address(&allowed_uri),
                    "key-1",
                    create_random_value(),
                    &denied_namespace,
                ),
                create_update_entry_with_ns(
                    ResourceLocation::resource_address(&allowed_uri),
                    "key-1",
                    create_random_value(),
                    &missing_namespace,
                ),
                create_update_entry_with_ns(
                    ResourceLocation::resource_address(&forbidden_uri),
                    "key-1",
                    create_random_value(),
                    &allowed_namespace,
                ),
                create_update_entry_with_ns(
                    ResourceLocation::resource_address(&allowed_uri),
                    "key-2",
                    value_2.clone(),
                    &allowed_namespace,
                ),
            ],
        })
        .await
        .expect("metadata update failed");

    assert_matches!(&update_response.results[1].outcome, Some(Outcome::Error(error)) if error == &forbidden_error);
    assert_matches!(&update_response.results[2].outcome, Some(Outcome::Error(error)) if error == &forbidden_error);
    assert_matches!(&update_response.results[3].outcome, Some(Outcome::Error(error)) if error == &forbidden_error);
    assert_eq!(
        client
            .get_metadata_batch_sorted(GetMetadataBatchRequest {
                requests: vec![
                    create_get_entry_with_ns(
                        ResourceLocation::resource_address(&allowed_uri),
                        "key-1",
                        &allowed_namespace
                    ),
                    create_get_entry_with_ns(
                        ResourceLocation::resource_address(&allowed_uri),
                        "key-2",
                        &allowed_namespace
                    ),
                ],
            })
            .await
            .expect("failed to fetch metadata"),
        GetMetadataBatchResponse {
            results: vec![
                create_get_success(0, value_1, get_update_success_etag(&update_response.results[0])),
                create_get_success(1, value_2, get_update_success_etag(&update_response.results[4])),
            ],
        }
    );
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_delete_metadata_batch_forbidden_namespace_is_rejected(
    namespace_storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{
        DeleteMetadataBatchRequest, DeleteMetadataBatchResponse, GetMetadataBatchRequest, GetMetadataBatchResponse,
    };

    let service_set = namespace_storage_fixture.service_set(backend);
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let allowed_namespace = get_random_namespace();
    let denied_namespace = get_random_namespace();
    let (value, etag) = {
        let write_rule_set = service_set.permission_context.new_rule_set();
        write_rule_set.set_metadata_namespace_decision(&allowed_namespace, "write", Decision::Allow);
        write_rule_set.set_metadata_namespace_decision(&denied_namespace, "write", Decision::Allow);
        service_set
            .create_random_metadata_with_ns(
                ResourceLocation::resource_address(&resource_uri),
                "key",
                Some(&allowed_namespace),
            )
            .await;

        service_set
            .create_random_metadata_with_ns(
                ResourceLocation::resource_address(&resource_uri),
                "key",
                Some(&denied_namespace),
            )
            .await
    };
    let rule_set = service_set.permission_context.new_rule_set();
    rule_set.allow_object_read(&resource_uri);
    rule_set.allow_object_write(&resource_uri);
    rule_set.set_metadata_namespace_decision(&allowed_namespace, "write", Decision::Allow);
    rule_set.set_metadata_namespace_decision(&denied_namespace, "read", Decision::Allow);
    rule_set.set_metadata_namespace_decision(&denied_namespace, "write", Decision::Deny);

    let delete_response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                create_delete_entry_with_ns(
                    ResourceLocation::resource_address(&resource_uri),
                    "key",
                    &denied_namespace,
                ),
                create_delete_entry_with_ns(
                    ResourceLocation::resource_address(&resource_uri),
                    "key",
                    &allowed_namespace,
                ),
            ],
        })
        .await
        .expect("metadata delete failed");

    assert_eq!(
        delete_response,
        DeleteMetadataBatchResponse {
            results: vec![
                create_delete_error(0, create_forbidden_error()),
                create_delete_success(1),
            ],
        }
    );
    assert_eq!(
        client
            .get_metadata_batch_sorted(GetMetadataBatchRequest {
                requests: vec![create_get_entry_with_ns(
                    ResourceLocation::resource_address(&resource_uri),
                    "key",
                    &denied_namespace,
                )],
            })
            .await
            .expect("failed to fetch metadata"),
        GetMetadataBatchResponse {
            results: vec![create_get_success(0, value, etag)],
        }
    );
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_exempt_namespace_is_not_checked(
    namespace_storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = namespace_storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    rule_set.allow_object_read(&resource_uri);
    let (value, etag) = service_set
        .create_random_metadata_with_ns(
            ResourceLocation::resource_address(&resource_uri),
            "key",
            Some(EXEMPT_NAMESPACE),
        )
        .await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![create_get_entry_with_ns(
                ResourceLocation::resource_address(&resource_uri),
                "key",
                EXEMPT_NAMESPACE,
            )],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![create_get_success(0, value, etag)],
        }
    );
    assert!(service_set
        .permission_context
        .take_recorded_headers_for_resource_id(EXEMPT_NAMESPACE)
        .is_empty());
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_absent_namespace_checks_default_namespace(
    namespace_storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = namespace_storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let request = GetMetadataBatchRequest {
        requests: vec![
            create_get_entry(ResourceLocation::resource_address(&resource_uri), "key"),
            create_get_entry(ResourceLocation::resource_address(&resource_uri), "acl"),
        ],
    };
    rule_set.allow_object_read(&resource_uri);

    // This is the only test that sets decisions for the default namespace in this fixture.
    let forbidden_response = client
        .get_metadata_batch_sorted(request.clone())
        .await
        .expect("failed to fetch metadata");
    rule_set.set_metadata_namespace_decision("default", "read", Decision::Allow);
    let allowed_response = client
        .get_metadata_batch_sorted(request)
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        forbidden_response,
        GetMetadataBatchResponse {
            results: vec![
                create_get_error(0, create_forbidden_error()),
                create_get_error(1, create_forbidden_error()),
            ],
        }
    );
    assert_eq!(
        allowed_response,
        GetMetadataBatchResponse {
            results: vec![
                create_get_error(0, create_not_found_error()),
                create_get_success(1, create_acls_value(["read"]), ""),
            ],
        }
    );
}

/// The content at a resource address is checked for the namespace of its address: a read in a namespace without the
/// read permission is forbidden for the address and for its content alike.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_content_at_resource_address_is_checked_as_its_address(
    namespace_storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = namespace_storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let namespace = get_random_namespace();
    rule_set.allow_object_read(&resource_uri);
    rule_set.set_metadata_namespace_decision(&namespace, "read", Decision::Deny);

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                create_get_entry_with_ns(ResourceLocation::resource_address(&resource_uri), "key", &namespace),
                create_get_entry_with_ns(
                    ResourceLocation::content_at_resource_address(&resource_uri, CONTENT_ETAG),
                    "key",
                    &namespace,
                ),
            ],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                create_get_error(0, create_forbidden_error()),
                create_get_error(1, create_forbidden_error()),
            ],
        }
    );
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_query_metadata_forbidden_namespace_is_rejected(
    namespace_storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
    #[values(Decision::Deny, Decision::Missing)] decision: Decision,
) {
    let service_set = namespace_storage_fixture.service_set(backend);
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let namespace = get_random_namespace();
    let request = QueryMetadataRequest {
        resource_location: Some(ResourceLocation::resource_address(&resource_uri)),
        namespace: Some(namespace.clone()),
    };
    let (value, etag) = {
        let write_rule_set = service_set.permission_context.new_rule_set();
        write_rule_set.set_metadata_namespace_decision(&namespace, "write", Decision::Allow);

        service_set
            .create_random_metadata_with_ns(
                ResourceLocation::resource_address(&resource_uri),
                "key",
                Some(&namespace),
            )
            .await
    };
    let rule_set = service_set.permission_context.new_rule_set();
    rule_set.allow_object_read(&resource_uri);
    rule_set.set_metadata_namespace_decision(&namespace, "read", decision);

    let status = client
        .query_metadata_sorted(request.clone())
        .await
        .expect_err("query metadata is expected to fail");
    rule_set.set_metadata_namespace_decision(&namespace, "read", Decision::Allow);
    let response = client
        .query_metadata_sorted(request)
        .await
        .expect("failed to query metadata");

    assert_eq!(status.code(), Code::PermissionDenied);
    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![create_query_entry("key", value, etag)],
        }
    );
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_are_not_checked_when_disabled(
    storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let namespace = get_random_namespace();
    rule_set.allow_object_read(&resource_uri);
    rule_set.set_metadata_namespace_decision(&namespace, "read", Decision::Deny);

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![create_get_entry_with_ns(
                ResourceLocation::resource_address(&resource_uri),
                "key",
                &namespace,
            )],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![create_get_error(0, create_not_found_error())],
        }
    );
    assert!(service_set
        .permission_context
        .take_recorded_headers_for_resource_id(&namespace)
        .is_empty());
}

/// Metadata API v1beta2 action names configured for the namespace replace the default ones: a write in a namespace
/// that has the default write permission is forbidden until the namespace has the configured one.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_update_metadata_batch_uses_configured_action_names(
    namespace_storage_fixture_with_action_names: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest, UpdateMetadataBatchResponse,
    };

    let service_set = namespace_storage_fixture_with_action_names.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let namespace = get_random_namespace();
    let request = UpdateMetadataBatchRequest {
        requests: vec![create_update_entry_with_ns(
            ResourceLocation::resource_address(&resource_uri),
            "key",
            create_random_value(),
            &namespace,
        )],
    };
    rule_set.set_decision("object", &resource_uri, "update-metadata", Decision::Allow);
    rule_set.set_metadata_namespace_decision(&namespace, "write", Decision::Allow);

    let forbidden_response = client
        .update_metadata_batch_sorted(request.clone())
        .await
        .expect("metadata update failed");
    rule_set.set_metadata_namespace_decision(&namespace, "update-metadata", Decision::Allow);
    let response = client
        .update_metadata_batch_sorted(request)
        .await
        .expect("metadata update failed");

    assert_eq!(
        forbidden_response,
        UpdateMetadataBatchResponse {
            results: vec![create_update_error(0, create_forbidden_error())],
        }
    );
    assert_matches!(&response.results[0].outcome, Some(Outcome::Success(_)));
}

/// Metadata API v1beta2 action names configured for the namespace replace the default ones: a read in a namespace
/// that has the default read permission is forbidden until the namespace has the configured one.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_get_metadata_batch_uses_configured_action_names(
    namespace_storage_fixture_with_action_names: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = namespace_storage_fixture_with_action_names.service_set(backend);
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let namespace = get_random_namespace();
    let request = GetMetadataBatchRequest {
        requests: vec![create_get_entry_with_ns(
            ResourceLocation::resource_address(&resource_uri),
            "key",
            &namespace,
        )],
    };
    let (value, etag) = {
        let write_rule_set = service_set.permission_context.new_rule_set();
        write_rule_set.set_decision("object", &resource_uri, "update-metadata", Decision::Allow);
        write_rule_set.set_metadata_namespace_decision(&namespace, "update-metadata", Decision::Allow);

        service_set
            .create_random_metadata_with_ns(
                ResourceLocation::resource_address(&resource_uri),
                "key",
                Some(&namespace),
            )
            .await
    };
    let rule_set = service_set.permission_context.new_rule_set();
    rule_set.set_decision("object", &resource_uri, "get-metadata", Decision::Allow);
    rule_set.set_metadata_namespace_decision(&namespace, "read", Decision::Allow);

    let forbidden_response = client
        .get_metadata_batch_sorted(request.clone())
        .await
        .expect("failed to fetch metadata");
    rule_set.set_metadata_namespace_decision(&namespace, "get-metadata", Decision::Allow);
    let response = client
        .get_metadata_batch_sorted(request)
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        forbidden_response,
        GetMetadataBatchResponse {
            results: vec![create_get_error(0, create_forbidden_error())],
        }
    );
    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![create_get_success(0, value, etag)],
        }
    );
}

#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_query_metadata_with_injected_acls_forbidden_namespace_is_rejected(
    namespace_storage_fixture_with_injected_metadata_acls: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    let service_set = namespace_storage_fixture_with_injected_metadata_acls.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let request = QueryMetadataRequest {
        resource_location: Some(ResourceLocation::resource_address(&resource_uri)),
        namespace: None,
    };
    rule_set.allow_object_read(&resource_uri);
    rule_set.set_metadata_namespace_decision("default", "read", Decision::Deny);

    let status = client
        .query_metadata_sorted(request.clone())
        .await
        .expect_err("query metadata is expected to fail");
    rule_set.set_metadata_namespace_decision("default", "read", Decision::Allow);
    let response = client
        .query_metadata_sorted(request)
        .await
        .expect("failed to query metadata");

    assert_eq!(status.code(), Code::PermissionDenied);
    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![create_query_entry("acl", create_acls_value(["read"]), "")],
        }
    );
}

/// An endpoint that bypasses the permission layer still checks the namespace of a write.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_bypassed_endpoint_update_metadata_batch_forbidden_namespace_is_rejected(
    bypassed_namespace_storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{UpdateMetadataBatchRequest, UpdateMetadataBatchResponse};

    let service_set = bypassed_namespace_storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let namespace = get_random_namespace();
    rule_set.set_metadata_namespace_decision(&namespace, "write", Decision::Deny);

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![create_update_entry_with_ns(
                ResourceLocation::resource_address(&resource_uri),
                "key",
                create_random_value(),
                &namespace,
            )],
        })
        .await
        .expect("metadata update failed");

    assert_eq!(
        response,
        UpdateMetadataBatchResponse {
            results: vec![create_update_error(0, create_forbidden_error())],
        }
    );
}

/// An endpoint that bypasses the permission layer still checks the namespace of a read.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_bypassed_endpoint_get_metadata_batch_forbidden_namespace_is_rejected(
    bypassed_namespace_storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = bypassed_namespace_storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let namespace = get_random_namespace();
    rule_set.set_metadata_namespace_decision(&namespace, "read", Decision::Deny);

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![create_get_entry_with_ns(
                ResourceLocation::resource_address(&resource_uri),
                "key",
                &namespace,
            )],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![create_get_error(0, create_forbidden_error())],
        }
    );
}

/// An endpoint that bypasses the permission layer still checks the namespace of a query.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_bypassed_endpoint_query_metadata_forbidden_namespace_is_rejected(
    bypassed_namespace_storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    let service_set = bypassed_namespace_storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let namespace = get_random_namespace();
    rule_set.set_metadata_namespace_decision(&namespace, "read", Decision::Deny);

    let status = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(ResourceLocation::resource_address(&resource_uri)),
            namespace: Some(namespace.clone()),
        })
        .await
        .expect_err("query metadata is expected to fail");

    assert_eq!(status.code(), Code::PermissionDenied);
}

/// An endpoint that bypasses the permission layer writes in an allowed namespace without any object rules.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_bypassed_endpoint_update_metadata_batch_allowed_namespace_needs_no_object_rules(
    bypassed_namespace_storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest,
    };

    let service_set = bypassed_namespace_storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let namespace = get_random_namespace();
    rule_set.set_metadata_namespace_decision(&namespace, "write", Decision::Allow);

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![create_update_entry_with_ns(
                ResourceLocation::resource_address(&resource_uri),
                "key",
                create_random_value(),
                &namespace,
            )],
        })
        .await
        .expect("metadata update failed");

    assert_matches!(&response.results[0].outcome, Some(Outcome::Success(_)));
}

/// An endpoint that bypasses the permission layer reads in an allowed namespace without any object rules.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_bypassed_endpoint_get_metadata_batch_allowed_namespace_needs_no_object_rules(
    bypassed_namespace_storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = bypassed_namespace_storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let namespace = get_random_namespace();
    rule_set.set_metadata_namespace_decision(&namespace, "read", Decision::Allow);
    rule_set.set_metadata_namespace_decision(&namespace, "write", Decision::Allow);
    let (value, etag) = service_set
        .create_random_metadata_with_ns(
            ResourceLocation::resource_address(&resource_uri),
            "key",
            Some(&namespace),
        )
        .await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![create_get_entry_with_ns(
                ResourceLocation::resource_address(&resource_uri),
                "key",
                &namespace,
            )],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![create_get_success(0, value, etag)],
        }
    );
}

/// An endpoint that bypasses the permission layer queries in an allowed namespace without any object rules.
#[rstest]
#[case(PermissionBackend::Grpc, Interface::Grpc)]
#[case(PermissionBackend::Rest, Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_bypassed_endpoint_query_metadata_allowed_namespace_needs_no_object_rules(
    bypassed_namespace_storage_fixture: &StorageFixture,
    #[case] backend: PermissionBackend,
    #[case] interface: Interface,
) {
    let service_set = bypassed_namespace_storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(interface).await;
    let resource_uri = service_set.random_uri();
    let namespace = get_random_namespace();
    rule_set.set_metadata_namespace_decision(&namespace, "read", Decision::Allow);
    rule_set.set_metadata_namespace_decision(&namespace, "write", Decision::Allow);
    let (value, etag) = service_set
        .create_random_metadata_with_ns(
            ResourceLocation::resource_address(&resource_uri),
            "key",
            Some(&namespace),
        )
        .await;

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(ResourceLocation::resource_address(&resource_uri)),
            namespace: Some(namespace.clone()),
        })
        .await
        .expect("failed to query metadata");

    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![create_query_entry("key", value, etag)],
        }
    );
}

#[rstest]
#[case(ResourceLocation::folder_address(ROOT_S3_ENDPOINT))]
#[case(ResourceLocation::folder_address(format!("{ROOT_S3_ENDPOINT}?x=1")))]
#[case(ResourceLocation::folder_address(format!("{ROOT_S3_ENDPOINT}#f")))]
#[case(ResourceLocation::resource_address(format!("{ROOT_S3_ENDPOINT}/")))]
#[case(ResourceLocation::content_at_resource_address(format!("{ROOT_S3_ENDPOINT}/"), CONTENT_ETAG))]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_root_endpoint_uri_variants_forbidden_namespace_is_rejected(
    root_s3_namespace_storage_fixture: &StorageFixture,
    #[case] resource_location: ResourceLocation,
    #[values(PermissionBackend::Grpc, PermissionBackend::Rest)] backend: PermissionBackend,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = root_s3_namespace_storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(backend.interface()).await;
    let namespace = get_random_namespace();
    let request = GetMetadataBatchRequest {
        requests: vec![create_get_entry_with_ns(resource_location, "key", &namespace)],
    };
    let root_uri = format!("{ROOT_S3_ENDPOINT}/");
    rule_set.allow_object_read(&root_uri);
    rule_set.allow_folder_read(&root_uri);
    rule_set.set_metadata_namespace_decision(&namespace, "read", Decision::Deny);

    let forbidden_response = client
        .get_metadata_batch_sorted(request.clone())
        .await
        .expect("failed to fetch metadata");
    let forbidden_headers = service_set
        .permission_context
        .take_recorded_headers_for_resource_id(&namespace);
    rule_set.set_metadata_namespace_decision(&namespace, "read", Decision::Allow);
    let allowed_response = client
        .get_metadata_batch_sorted(request)
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        forbidden_response,
        GetMetadataBatchResponse {
            results: vec![create_get_error(0, create_forbidden_error())],
        }
    );
    assert!(!forbidden_headers.is_empty());
    assert_eq!(
        allowed_response,
        GetMetadataBatchResponse {
            results: vec![create_get_error(0, create_not_found_error())],
        }
    );
}

#[rstest]
#[case(ResourceLocation::resource_address(ROOT_S3_ENDPOINT))]
#[case(ResourceLocation::resource_address(format!("{ROOT_S3_ENDPOINT}?x=1")))]
#[case(ResourceLocation::resource_address(format!("{ROOT_S3_ENDPOINT}#f")))]
#[case(ResourceLocation::resource_address(format!("{ROOT_S3_ENDPOINT}?version-id=v1")))]
#[case(ResourceLocation::content_at_resource_address(ROOT_S3_ENDPOINT, CONTENT_ETAG))]
#[case(ResourceLocation::content_at_resource_address(format!("{ROOT_S3_ENDPOINT}?x=1"), CONTENT_ETAG))]
#[case(ResourceLocation::content_at_resource_address(format!("{ROOT_S3_ENDPOINT}#f"), CONTENT_ETAG))]
#[case(ResourceLocation::content_at_resource_address(format!("{ROOT_S3_ENDPOINT}?version-id=v1"), CONTENT_ETAG))]
#[test_log::test(tokio::test)]
async fn test_namespace_permissions_root_endpoint_empty_path_object_is_rejected(
    root_s3_namespace_storage_fixture: &StorageFixture,
    #[case] resource_location: ResourceLocation,
    #[values(PermissionBackend::Grpc, PermissionBackend::Rest)] backend: PermissionBackend,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let service_set = root_s3_namespace_storage_fixture.service_set(backend);
    let rule_set = service_set.permission_context.new_rule_set();
    let client = service_set.metadata_v1beta2_client(backend.interface()).await;
    let namespace = get_random_namespace();
    let root_uri = format!("{ROOT_S3_ENDPOINT}/");
    rule_set.allow_object_read(&root_uri);
    rule_set.allow_folder_read(&root_uri);
    rule_set.set_metadata_namespace_decision(&namespace, "read", Decision::Allow);

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![create_get_entry_with_ns(resource_location, "key", &namespace)],
        })
        .await
        .expect("failed to fetch metadata");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![create_get_error(0, create_invalid_resource_uri_error())],
        }
    );
}

fn object_uri(uri: &str) -> &str {
    uri.strip_suffix('/').unwrap_or(uri)
}

fn location_uri(location: &ResourceLocation) -> &str {
    use crate::common::clients::metadata::types::v1beta2::resource_location::Location;

    match &location.location {
        Some(Location::ResourceAddress(uri)) => uri,
        Some(Location::ContentAtResourceAddress(content)) => &content.resource_address,
        Some(Location::FolderAddress(uri)) => uri,
        None => panic!("resource location is missing"),
    }
}

async fn query_metadata_with_page_size_hint_sorted(
    client: &MetadataClient,
    request: QueryMetadataRequest,
    page_size_hint: usize,
) -> Result<QueryMetadataResponse, Status> {
    use futures::TryStreamExt;

    let mut stream = match client {
        MetadataClient::Grpc(client) => client.query_metadata(request),
        MetadataClient::Rest(client) => client.query_metadata(request, Some(page_size_hint)),
    };
    let mut results = Vec::new();
    while let Some(mut page) = stream.try_next().await? {
        results.append(&mut page.results);
    }

    results.sort_unstable_by(|a, b| a.user_metadata_key.cmp(&b.user_metadata_key));

    Ok(QueryMetadataResponse { results })
}

fn get_random_namespace() -> String {
    format!("ns-{}", get_random_alphanumeric_string(16))
}

fn get_update_success_etag(entry: &UpdateMetadataBatchResponseEntry) -> String {
    use crate::common::clients::metadata::types::v1beta2::update_metadata_batch_response_entry::Outcome;

    match &entry.outcome {
        Some(Outcome::Success(success)) => success.etag.clone(),
        outcome => panic!("success outcome expected, got {outcome:?}"),
    }
}

fn create_random_value() -> Value {
    use storage_service_protos::google::protobuf::value::Kind;

    Value {
        kind: Some(Kind::StringValue(get_random_alphanumeric_string(32))),
    }
}

fn create_acls_value(permissions: impl IntoIterator<Item = impl Into<String>>) -> Value {
    use storage_service_protos::google::protobuf::{value::Kind, ListValue};

    Value {
        kind: Some(Kind::ListValue(ListValue {
            values: permissions
                .into_iter()
                .map(|value| Value {
                    kind: Some(Kind::StringValue(value.into())),
                })
                .collect(),
        })),
    }
}

fn create_get_entry(location: ResourceLocation, key: &str) -> GetMetadataBatchRequestEntry {
    GetMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: key.into(),
        namespace: None,
    }
}

fn create_get_entry_with_ns(location: ResourceLocation, key: &str, namespace: &str) -> GetMetadataBatchRequestEntry {
    GetMetadataBatchRequestEntry {
        namespace: Some(namespace.into()),
        ..create_get_entry(location, key)
    }
}

fn create_update_entry(location: ResourceLocation, key: &str) -> UpdateMetadataBatchRequestEntry {
    UpdateMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: key.into(),
        user_metadata: Some(create_random_value()),
        expected_etag: None,
        namespace: None,
    }
}

fn create_update_entry_with_ns(
    location: ResourceLocation,
    key: &str,
    value: Value,
    namespace: &str,
) -> UpdateMetadataBatchRequestEntry {
    UpdateMetadataBatchRequestEntry {
        user_metadata: Some(value),
        namespace: Some(namespace.into()),
        ..create_update_entry(location, key)
    }
}

fn create_delete_entry(location: ResourceLocation, key: &str) -> DeleteMetadataBatchRequestEntry {
    DeleteMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: key.into(),
        expected_etag: None,
        namespace: None,
    }
}

fn create_delete_entry_with_ns(
    location: ResourceLocation,
    key: &str,
    namespace: &str,
) -> DeleteMetadataBatchRequestEntry {
    DeleteMetadataBatchRequestEntry {
        namespace: Some(namespace.into()),
        ..create_delete_entry(location, key)
    }
}

fn create_forbidden_error() -> BatchErrorEntry {
    use crate::common::clients::metadata::types::v1beta2::batch_error_entry::Code;

    BatchErrorEntry {
        code: Code::PermissionDenied as i32,
        message: "access to the resource is forbidden".into(),
    }
}

fn create_not_found_error() -> BatchErrorEntry {
    use crate::common::clients::metadata::types::v1beta2::batch_error_entry::Code;

    BatchErrorEntry {
        code: Code::NotFound as i32,
        message: "metadata key not found".into(),
    }
}

fn create_invalid_resource_uri_error() -> BatchErrorEntry {
    use crate::common::clients::metadata::types::v1beta2::batch_error_entry::Code;

    BatchErrorEntry {
        code: Code::InvalidArgument as i32,
        message: "resource uri is invalid".into(),
    }
}

fn create_metadata_key_not_editable_error() -> BatchErrorEntry {
    use crate::common::clients::metadata::types::v1beta2::batch_error_entry::Code;

    BatchErrorEntry {
        code: Code::InvalidArgument as i32,
        message: "metadata key is not editable".into(),
    }
}

fn create_get_success(request_index: u32, value: Value, etag: impl Into<String>) -> GetMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::{get_metadata_batch_response_entry, UserMetadataValue};

    GetMetadataBatchResponseEntry {
        request_index,
        outcome: Some(get_metadata_batch_response_entry::Outcome::Success(UserMetadataValue {
            value: Some(value),
            etag: etag.into(),
        })),
    }
}

fn create_get_error(request_index: u32, error: BatchErrorEntry) -> GetMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::get_metadata_batch_response_entry;

    GetMetadataBatchResponseEntry {
        request_index,
        outcome: Some(get_metadata_batch_response_entry::Outcome::Error(error)),
    }
}

fn create_update_error(request_index: u32, error: BatchErrorEntry) -> UpdateMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::update_metadata_batch_response_entry;

    UpdateMetadataBatchResponseEntry {
        request_index,
        outcome: Some(update_metadata_batch_response_entry::Outcome::Error(error)),
    }
}

fn create_delete_success(request_index: u32) -> DeleteMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::{
        delete_metadata_batch_response_entry, DeleteMetadataBatchResponseEntrySuccess,
    };

    DeleteMetadataBatchResponseEntry {
        request_index,
        outcome: Some(delete_metadata_batch_response_entry::Outcome::Success(
            DeleteMetadataBatchResponseEntrySuccess {},
        )),
    }
}

fn create_delete_error(request_index: u32, error: BatchErrorEntry) -> DeleteMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::delete_metadata_batch_response_entry;

    DeleteMetadataBatchResponseEntry {
        request_index,
        outcome: Some(delete_metadata_batch_response_entry::Outcome::Error(error)),
    }
}

fn create_query_entry(key: &str, value: Value, etag: impl Into<String>) -> QueryMetadataResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::UserMetadataValue;

    QueryMetadataResponseEntry {
        user_metadata_key: key.into(),
        user_metadata: Some(UserMetadataValue {
            value: Some(value),
            etag: etag.into(),
        }),
    }
}
