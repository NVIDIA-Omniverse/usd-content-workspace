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

use assert_matches::assert_matches;
use rstest::{fixture, rstest};
use storage_service_protos::google;
use tonic::Code;

use crate::common::clients::metadata::types::v1beta2::{
    batch_error_entry, DeleteMetadataBatchRequestEntry, DeleteMetadataBatchResponseEntry, GetMetadataBatchRequestEntry,
    GetMetadataBatchResponseEntry, QueryMetadataResponseEntry, ResourceLocation, ResourceLocationExt,
    UpdateMetadataBatchRequestEntry, UpdateMetadataBatchResponseEntry,
};
use crate::common::random::{get_random_path, get_random_path_item};
use crate::common::service::Service as StorageService;
use crate::common::types::Interface;

#[fixture]
#[once]
fn storage_service() -> StorageService {
    StorageService::builder()
        .enable_s3(true)
        .enable_postgres_metadata()
        .enable_url_normalization()
        .start()
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_normalizes_resource_locations(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let (uri, normalized_uri) = random_uri_pair(storage_service);
    let etag_0 = set_metadata(&client, Kind::ResourceAddress.location(&normalized_uri), "value-0").await;
    let etag_1 = set_metadata(
        &client,
        Kind::ResourceAddressWithEtag.location(&normalized_uri),
        "value-1",
    )
    .await;
    let etag_2 = set_metadata(
        &client,
        Kind::VersionedResourceAddress.location(&normalized_uri),
        "value-2",
    )
    .await;
    let etag_3 = set_metadata(
        &client,
        Kind::VersionedResourceAddressWithEtag.location(&normalized_uri),
        "value-3",
    )
    .await;
    let etag_4 = set_metadata(&client, Kind::FolderAddress.location(&normalized_uri), "value-4").await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                get_entry(Kind::ResourceAddress.location(&uri), "key"),
                get_entry(Kind::ResourceAddressWithEtag.location(&uri), "key"),
                get_entry(Kind::VersionedResourceAddress.location(&uri), "key"),
                get_entry(Kind::VersionedResourceAddressWithEtag.location(&uri), "key"),
                get_entry(Kind::FolderAddress.location(&uri), "key"),
            ],
        })
        .await
        .expect("get metadata batch failed");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                get_success(0, "value-0", etag_0),
                get_success(1, "value-1", etag_1),
                get_success(2, "value-2", etag_2),
                get_success(3, "value-3", etag_3),
                get_success(4, "value-4", etag_4),
            ],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_invalid_request_uris_are_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let (uri, _) = random_uri_pair(storage_service);

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                get_entry(kind.location("text"), "a"),
                get_entry(kind.location(&uri), "b"),
                get_entry(kind.location("text"), "c"),
            ],
        })
        .await
        .expect("get metadata batch failed");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                get_invalid_argument(0, "resource address is invalid"),
                get_not_found(1),
                get_invalid_argument(2, "resource address is invalid"),
            ],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_metadata_normalizes_resource_addresses(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::{QueryMetadataRequest, QueryMetadataResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let (uri, normalized_uri) = random_uri_pair(storage_service);
    let etag_a = set_metadata_key(&client, kind.location(&normalized_uri), "key-a", "value-a").await;
    let etag_b = set_metadata_key(&client, kind.location(&normalized_uri), "key-b", "value-b").await;

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(kind.location(&uri)),
            namespace: None,
        })
        .await
        .expect("query metadata failed");

    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![
                query_entry("key-a", "value-a", etag_a),
                query_entry("key-b", "value-b", etag_b),
            ],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_metadata_normalizes_folder_addresses(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{QueryMetadataRequest, QueryMetadataResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let (uri, normalized_uri) = random_uri_pair(storage_service);
    let folder = ResourceLocation::folder_address(format!("{normalized_uri}/"));
    let etag_a = set_metadata_key(&client, folder.clone(), "key-a", "value-a").await;
    let etag_b = set_metadata_key(&client, folder, "key-b", "value-b").await;

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(ResourceLocation::folder_address(format!("{uri}?query"))),
            namespace: None,
        })
        .await
        .expect("query metadata failed");

    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![
                query_entry("key-a", "value-a", etag_a),
                query_entry("key-b", "value-b", etag_b),
            ],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_metadata_invalid_uri_is_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::QueryMetadataRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;

    let status = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(kind.location("aboba")),
            namespace: None,
        })
        .await
        .expect_err("query metadata succeeded");

    assert_eq!(status.code(), Code::InvalidArgument);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_metadata_batch_normalizes_resource_locations(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, UpdateMetadataBatchRequest};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let (uri, normalized_uri) = random_uri_pair(storage_service);
    let mismatch = || Some("does-not-match".to_owned());

    let update_response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry(Kind::ResourceAddress.location(&uri), "key", "value-0", None),
                update_entry(Kind::ResourceAddressWithEtag.location(&uri), "key", "value-1", None),
                update_entry(Kind::VersionedResourceAddress.location(&uri), "key", "value-2", None),
                update_entry(
                    Kind::VersionedResourceAddressWithEtag.location(&uri),
                    "key",
                    "value-3",
                    None,
                ),
                update_entry(Kind::FolderAddress.location(&uri), "key", "value-4", None),
                update_entry(Kind::ResourceAddress.location(&uri), "other", "value", mismatch()),
                update_entry(
                    Kind::ResourceAddressWithEtag.location(&uri),
                    "other",
                    "value",
                    mismatch(),
                ),
                update_entry(
                    Kind::VersionedResourceAddress.location(&uri),
                    "other",
                    "value",
                    mismatch(),
                ),
                update_entry(
                    Kind::VersionedResourceAddressWithEtag.location(&uri),
                    "other",
                    "value",
                    mismatch(),
                ),
                update_entry(Kind::FolderAddress.location(&uri), "other", "value", mismatch()),
            ],
        })
        .await
        .expect("update metadata batch failed");
    let get_response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                get_entry(Kind::ResourceAddress.location(&normalized_uri), "key"),
                get_entry(Kind::ResourceAddressWithEtag.location(&normalized_uri), "key"),
                get_entry(Kind::VersionedResourceAddress.location(&normalized_uri), "key"),
                get_entry(Kind::VersionedResourceAddressWithEtag.location(&normalized_uri), "key"),
                get_entry(Kind::FolderAddress.location(&normalized_uri), "key"),
            ],
        })
        .await
        .expect("get metadata batch failed");

    assert_eq!(
        update_response.results[5..],
        [
            update_failed_precondition(5),
            update_failed_precondition(6),
            update_failed_precondition(7),
            update_failed_precondition(8),
            update_failed_precondition(9),
        ]
    );
    assert_eq!(
        get_response.results,
        [
            get_success(0, "value-0", update_success_etag(&update_response.results[0])),
            get_success(1, "value-1", update_success_etag(&update_response.results[1])),
            get_success(2, "value-2", update_success_etag(&update_response.results[2])),
            get_success(3, "value-3", update_success_etag(&update_response.results[3])),
            get_success(4, "value-4", update_success_etag(&update_response.results[4])),
        ]
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_metadata_batch_invalid_request_uris_are_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest,
    };

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = storage_service.s3_url_builder().path(get_random_path()).to_string();

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry(kind.location("text"), "key", "value", None),
                update_entry(ResourceLocation::folder_address("text"), "key", "value", None),
                update_entry(kind.location(&uri), "key", "value", None),
            ],
        })
        .await
        .expect("update metadata batch failed");

    assert_eq!(
        response.results[..2],
        [
            update_invalid_argument(0, "resource address is invalid"),
            update_invalid_argument(1, "folder address is invalid"),
        ]
    );
    assert_matches!(&response.results[2].outcome, Some(Outcome::Success(success)) if !success.etag.is_empty());
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_metadata_batch_all_invalid_urls_are_rejected(
    storage_service: &StorageService,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::{UpdateMetadataBatchRequest, UpdateMetadataBatchResponse};

    let client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry(kind.location("text"), "key", "value", None),
                update_entry(
                    ResourceLocation::folder_address("s3://host/folder%0G"),
                    "key",
                    "value",
                    None,
                ),
                update_entry(kind.location("s3://host/file%"), "key", "value", None),
                update_entry(
                    ResourceLocation::folder_address("s3://host:8a/folder"),
                    "key",
                    "value",
                    None,
                ),
            ],
        })
        .await
        .expect("update metadata batch failed");

    assert_eq!(
        response,
        UpdateMetadataBatchResponse {
            results: vec![
                update_invalid_argument(0, "resource address is invalid"),
                update_invalid_argument(1, "folder address is invalid"),
                update_invalid_argument(2, "resource address is invalid"),
                update_invalid_argument(3, "folder address is invalid"),
            ],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_batch_normalizes_resource_locations(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{DeleteMetadataBatchRequest, DeleteMetadataBatchResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let (uri, normalized_uri) = random_uri_pair(storage_service);
    let etag_0 = set_metadata(&client, Kind::ResourceAddress.location(&normalized_uri), "value").await;
    let etag_1 = set_metadata(
        &client,
        Kind::ResourceAddressWithEtag.location(&normalized_uri),
        "value",
    )
    .await;
    let etag_2 = set_metadata(
        &client,
        Kind::VersionedResourceAddress.location(&normalized_uri),
        "value",
    )
    .await;
    let etag_3 = set_metadata(
        &client,
        Kind::VersionedResourceAddressWithEtag.location(&normalized_uri),
        "value",
    )
    .await;
    let etag_4 = set_metadata(&client, Kind::FolderAddress.location(&normalized_uri), "value").await;

    let response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                delete_entry(Kind::ResourceAddress.location(&uri), Some(etag_0)),
                delete_entry(Kind::ResourceAddressWithEtag.location(&uri), Some(etag_1)),
                delete_entry(Kind::VersionedResourceAddress.location(&uri), Some(etag_2)),
                delete_entry(Kind::VersionedResourceAddressWithEtag.location(&uri), Some(etag_3)),
                delete_entry(Kind::FolderAddress.location(&uri), Some(etag_4)),
            ],
        })
        .await
        .expect("delete metadata batch failed");

    assert_eq!(
        response,
        DeleteMetadataBatchResponse {
            results: vec![
                delete_success(0),
                delete_success(1),
                delete_success(2),
                delete_success(3),
                delete_success(4),
            ],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_batch_invalid_request_uris_are_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::{DeleteMetadataBatchRequest, DeleteMetadataBatchResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = storage_service.s3_url_builder().path(get_random_path()).to_string();

    let response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                delete_entry(kind.location("text"), None),
                delete_entry(kind.location(&uri), None),
                delete_entry(ResourceLocation::folder_address("text"), None),
            ],
        })
        .await
        .expect("delete metadata batch failed");

    assert_eq!(
        response,
        DeleteMetadataBatchResponse {
            results: vec![
                delete_invalid_argument(0, "resource address is invalid"),
                delete_success(1),
                delete_invalid_argument(2, "folder address is invalid"),
            ],
        }
    );
}

#[derive(Debug, Clone, Copy)]
enum Kind {
    ResourceAddress,
    ResourceAddressWithEtag,
    VersionedResourceAddress,
    VersionedResourceAddressWithEtag,
    FolderAddress,
}

impl Kind {
    fn location(self, address: &str) -> ResourceLocation {
        match self {
            Self::ResourceAddress => ResourceLocation::resource_address(address),
            Self::ResourceAddressWithEtag => ResourceLocation::content_at_resource_address(address, "\"e1\""),
            Self::VersionedResourceAddress => ResourceLocation::resource_address(format!("{address}?version-id=v1")),
            Self::VersionedResourceAddressWithEtag => {
                ResourceLocation::content_at_resource_address(format!("{address}?version-id=v1"), "\"e1\"")
            },
            Self::FolderAddress => ResourceLocation::folder_address(address),
        }
    }
}

/// Returns a random resource URI whose path has dot and empty segments, and the URI that it normalizes to.
fn random_uri_pair(storage_service: &StorageService) -> (String, String) {
    let root = get_random_path_item();
    let name = get_random_path_item();
    let uri = storage_service
        .s3_url_builder()
        .path(format!("{root}/{}/.././/{name}", get_random_path_item()))
        .to_string();
    let normalized_uri = storage_service
        .s3_url_builder()
        .path(format!("{root}/{name}"))
        .to_string();

    (uri, normalized_uri)
}

fn string_value(value: &str) -> google::protobuf::Value {
    google::protobuf::Value {
        kind: Some(google::protobuf::value::Kind::StringValue(value.into())),
    }
}

async fn set_metadata(
    client: &crate::common::clients::metadata::v1beta2::Client,
    location: ResourceLocation,
    value: &str,
) -> String {
    set_metadata_key(client, location, "key", value).await
}

async fn set_metadata_key(
    client: &crate::common::clients::metadata::v1beta2::Client,
    location: ResourceLocation,
    key: &str,
    value: &str,
) -> String {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![update_entry(location, key, value, None)],
        })
        .await
        .expect("update metadata batch failed");

    update_success_etag(&response.results[0])
}

fn get_entry(location: ResourceLocation, key: &str) -> GetMetadataBatchRequestEntry {
    GetMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: key.into(),
        namespace: None,
    }
}

fn update_entry(
    location: ResourceLocation,
    key: &str,
    value: &str,
    expected_etag: Option<String>,
) -> UpdateMetadataBatchRequestEntry {
    UpdateMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: key.into(),
        user_metadata: Some(string_value(value)),
        expected_etag,
        namespace: None,
    }
}

fn delete_entry(location: ResourceLocation, expected_etag: Option<String>) -> DeleteMetadataBatchRequestEntry {
    DeleteMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: "key".into(),
        expected_etag,
        namespace: None,
    }
}

fn get_success(request_index: u32, value: &str, etag: String) -> GetMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::{get_metadata_batch_response_entry, UserMetadataValue};

    GetMetadataBatchResponseEntry {
        request_index,
        outcome: Some(get_metadata_batch_response_entry::Outcome::Success(UserMetadataValue {
            value: Some(string_value(value)),
            etag,
        })),
    }
}

fn get_error(request_index: u32, code: batch_error_entry::Code, message: &str) -> GetMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::{get_metadata_batch_response_entry, BatchErrorEntry};

    GetMetadataBatchResponseEntry {
        request_index,
        outcome: Some(get_metadata_batch_response_entry::Outcome::Error(BatchErrorEntry {
            code: code as i32,
            message: message.into(),
        })),
    }
}

fn get_not_found(request_index: u32) -> GetMetadataBatchResponseEntry {
    get_error(
        request_index,
        batch_error_entry::Code::NotFound,
        "metadata key not found",
    )
}

fn get_invalid_argument(request_index: u32, message: &str) -> GetMetadataBatchResponseEntry {
    get_error(request_index, batch_error_entry::Code::InvalidArgument, message)
}

fn query_entry(key: &str, value: &str, etag: String) -> QueryMetadataResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::UserMetadataValue;

    QueryMetadataResponseEntry {
        user_metadata_key: key.into(),
        user_metadata: Some(UserMetadataValue {
            value: Some(string_value(value)),
            etag,
        }),
    }
}

fn update_error(request_index: u32, code: batch_error_entry::Code, message: &str) -> UpdateMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::{update_metadata_batch_response_entry, BatchErrorEntry};

    UpdateMetadataBatchResponseEntry {
        request_index,
        outcome: Some(update_metadata_batch_response_entry::Outcome::Error(BatchErrorEntry {
            code: code as i32,
            message: message.into(),
        })),
    }
}

fn update_failed_precondition(request_index: u32) -> UpdateMetadataBatchResponseEntry {
    update_error(
        request_index,
        batch_error_entry::Code::FailedPrecondition,
        "metadata was modified",
    )
}

fn update_invalid_argument(request_index: u32, message: &str) -> UpdateMetadataBatchResponseEntry {
    update_error(request_index, batch_error_entry::Code::InvalidArgument, message)
}

fn update_success_etag(entry: &UpdateMetadataBatchResponseEntry) -> String {
    use crate::common::clients::metadata::types::v1beta2::update_metadata_batch_response_entry;

    match &entry.outcome {
        Some(update_metadata_batch_response_entry::Outcome::Success(success)) => success.etag.clone(),
        outcome => panic!("success outcome expected, got {outcome:?}"),
    }
}

fn delete_success(request_index: u32) -> DeleteMetadataBatchResponseEntry {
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

fn delete_invalid_argument(request_index: u32, message: &str) -> DeleteMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::{delete_metadata_batch_response_entry, BatchErrorEntry};

    DeleteMetadataBatchResponseEntry {
        request_index,
        outcome: Some(delete_metadata_batch_response_entry::Outcome::Error(BatchErrorEntry {
            code: batch_error_entry::Code::InvalidArgument as i32,
            message: message.into(),
        })),
    }
}
