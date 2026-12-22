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

//! Compatibility of the PostgreSQL metadata backend with release 1.2.5 over the Metadata API v1alpha: release 1.2.5 keys
//! a resource address that ends in a slash and the folder address of its path by one resource URI. This suite goes
//! once that compatibility is dropped.

mod common;

use crate::common::random::get_random_path;
use crate::common::service::Service as StorageService;
use crate::common::types::Interface;
use rstest::{fixture, rstest};
use storage_service_protos::google;
use storage_service_protos::nvidia::omniverse::storage::metadata::v1alpha::*;

#[fixture]
#[once]
fn storage_service() -> StorageService {
    StorageService::builder()
        .enable_s3(true)
        .enable_postgres_metadata()
        .start()
}

#[fixture]
#[once]
fn cached_storage_service() -> StorageService {
    StorageService::builder()
        .enable_s3(true)
        .enable_postgres_metadata()
        .enable_metadata_cache(false)
        .start()
}

/// A resource address that ends in a slash shares the resource URI of the folder address of its path, whether the
/// slash is literal or percent-encoded and whether the folder address ends in a slash: each reads and queries what
/// the other writes until it is written itself, and a delete through one leaves the value that the other wrote.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_resource_address_with_trailing_slash_reads_metadata_of_the_folder_address(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values("/", "%2F", "%2f")] slash: &str,
    #[values("/", "")] folder_slash: &str,
) {
    use crate::common::clients::metadata::types::v1alpha::ResourceLocationExt as _;
    use get_metadata_batch_response_entry::Outcome;

    let client = storage_service.metadata_v1alpha_client(interface).await;
    let by_address = storage_service.s3_url_builder().path(get_random_path()).to_string();
    let by_folder = storage_service.s3_url_builder().path(get_random_path()).to_string();
    let address = |uri: &str| ResourceLocation::resource_address(format!("{uri}{slash}"));
    let folder = |uri: &str| ResourceLocation::folder_address(format!("{uri}{folder_slash}"));
    let get_entry = |location: ResourceLocation| GetMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: "key".into(),
        namespace: None,
    };
    let address_etag = client
        .set_metadata_value(address(&by_address), "key", create_string_value("by-address"))
        .await
        .expect("set through the resource address failed");
    let folder_etag = client
        .set_metadata_value(folder(&by_folder), "key", create_string_value("by-folder"))
        .await
        .expect("set through the folder address failed");

    let read = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![get_entry(folder(&by_address)), get_entry(address(&by_folder))],
        })
        .await
        .expect("get metadata batch failed");
    let queried = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(address(&by_folder)),
            namespace: None,
        })
        .await
        .expect("query metadata failed");
    let deleted = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![DeleteMetadataBatchRequestEntry {
                resource_location: Some(folder(&by_address)),
                user_metadata_key: "key".into(),
                expected_etag: Some(address_etag.clone()),
                namespace: None,
            }],
        })
        .await
        .expect("delete metadata batch failed");
    let after_delete = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![get_entry(address(&by_address))],
        })
        .await
        .expect("get metadata batch failed");

    assert!(
        matches!(
            &read.results[0].outcome,
            Some(Outcome::Success(entry))
                if entry.value == Some(create_string_value("by-address")) && entry.etag == address_etag
        ),
        "{read:?}"
    );
    assert!(
        matches!(
            &read.results[1].outcome,
            Some(Outcome::Success(entry))
                if entry.value == Some(create_string_value("by-folder")) && entry.etag == folder_etag
        ),
        "{read:?}"
    );
    assert_eq!(
        queried
            .results
            .iter()
            .map(|entry| {
                let value = entry.user_metadata.as_ref().expect("value is missing");
                (
                    entry.user_metadata_key.as_str(),
                    value.value.clone(),
                    value.etag.as_str(),
                )
            })
            .collect::<Vec<_>>(),
        [("key", Some(create_string_value("by-folder")), folder_etag.as_str())]
    );
    assert!(
        matches!(
            deleted.results[0].outcome,
            Some(delete_metadata_batch_response_entry::Outcome::Success(_))
        ),
        "{deleted:?}"
    );
    assert!(
        matches!(
            &after_delete.results[0].outcome,
            Some(Outcome::Success(entry))
                if entry.value == Some(create_string_value("by-address")) && entry.etag == address_etag
        ),
        "{after_delete:?}"
    );
}

/// A batch that writes a resource address that ends in a slash and the folder address of its path writes two
/// locations, so every entry is written.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_batch_resource_address_with_trailing_slash_and_folder_address_of_the_path_are_written(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values("/", "%2F")] slash: &str,
) {
    use crate::common::clients::metadata::types::v1alpha::ResourceLocationExt as _;
    use update_metadata_batch_response_entry::Outcome;

    let client = storage_service.metadata_v1alpha_client(interface).await;
    let uri = storage_service.s3_url_builder().path(get_random_path()).to_string();
    let entry = |location: ResourceLocation, key: &str, value: &str| UpdateMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: key.into(),
        user_metadata: Some(create_string_value(value)),
        expected_etag: None,
        namespace: None,
    };

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                entry(
                    ResourceLocation::resource_address(format!("{uri}{slash}")),
                    "key",
                    "by-address",
                ),
                entry(ResourceLocation::folder_address(&uri), "key", "by-folder"),
                entry(
                    ResourceLocation::resource_address(format!("{uri}{slash}")),
                    "other",
                    "other",
                ),
            ],
        })
        .await
        .expect("update metadata batch failed");

    for result in &response.results {
        assert!(matches!(result.outcome, Some(Outcome::Success(_))), "{response:?}");
    }
}

/// The metadata cache keys a resource address that ends in a slash and the folder address of its path alike, so a
/// write through one replaces the value that the other cached.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_cache_shares_the_resource_address_with_trailing_slash_and_the_folder_address(
    cached_storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1alpha::ResourceLocationExt as _;
    use get_metadata_batch_response_entry::Outcome;

    let client = cached_storage_service.metadata_v1alpha_client(interface).await;
    let uri = cached_storage_service
        .s3_url_builder()
        .path(get_random_path())
        .to_string();
    let folder = ResourceLocation::folder_address(&uri);
    let first_etag = client
        .set_metadata_value(folder.clone(), "key", create_string_value("first"))
        .await
        .expect("set through the folder address failed");
    let get = || {
        client.get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![GetMetadataBatchRequestEntry {
                resource_location: Some(ResourceLocation::resource_address(format!("{uri}/"))),
                user_metadata_key: "key".into(),
                namespace: None,
            }],
        })
    };

    let first = get().await.expect("get metadata batch failed");
    let second_etag = client
        .set_metadata_value(folder, "key", create_string_value("second"))
        .await
        .expect("set through the folder address failed");
    let second = get().await.expect("get metadata batch failed");

    assert!(
        matches!(
            &first.results[0].outcome,
            Some(Outcome::Success(entry))
                if entry.value == Some(create_string_value("first")) && entry.etag == first_etag
        ),
        "{first:?}"
    );
    assert!(
        matches!(
            &second.results[0].outcome,
            Some(Outcome::Success(entry))
                if entry.value == Some(create_string_value("second")) && entry.etag == second_etag
        ),
        "{second:?}"
    );
}

fn create_string_value(value: impl Into<String>) -> google::protobuf::Value {
    google::protobuf::Value {
        kind: Some(google::protobuf::value::Kind::StringValue(value.into())),
    }
}
