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

//! Compatibility of the PostgreSQL metadata backend with release 1.2.5 over the Metadata API v1beta: release 1.2.5 keys a
//! resource address that ends in a slash and the folder address of its path by one resource URI. This suite goes once
//! that compatibility is dropped.

mod common;

use assert_matches::assert_matches;
use rstest::{fixture, rstest};
use serial_test::serial;
use storage_service_protos::google;

use crate::common::clients::metadata::types::v1beta::*;
use crate::common::random::get_random_path;
use crate::common::service::Service as StorageService;
use crate::common::types::Interface;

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
/// slash is literal or percent-encoded and whether the folder address ends in a slash: each reads what the other
/// writes until it is written itself.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_resource_address_with_trailing_slash_reads_metadata_of_the_folder_address(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values("/", "%2F", "%2f")] slash: &str,
    #[values("/", "")] folder_slash: &str,
) {
    let client = storage_service.metadata_v1beta_client(interface).await;
    let by_address = random_uri(storage_service);
    let by_folder = random_uri(storage_service);
    let address_etag = client
        .set_metadata_value(
            location(format!("{by_address}{slash}")),
            "key",
            string_value("by-address"),
        )
        .await
        .expect("set through the resource address failed");
    let folder_etag = client
        .set_metadata_value(
            ResourceLocation::folder_address(format!("{by_folder}{folder_slash}")),
            "key",
            string_value("by-folder"),
        )
        .await
        .expect("set through the folder address failed");

    let read = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                GetMetadataBatchRequestEntry {
                    resource_location: Some(ResourceLocation::folder_address(format!("{by_address}{folder_slash}"))),
                    user_metadata_key: "key".into(),
                    namespace: None,
                },
                get_entry(&format!("{by_folder}{slash}"), "key"),
            ],
        })
        .await
        .expect("get metadata batch failed");

    assert_eq!(
        read.results,
        [
            get_success(0, "by-address", address_etag),
            get_success(1, "by-folder", folder_etag),
        ]
    );
}

/// A query of a resource address that ends in a slash, literal or percent-encoded, lists what the folder address of its
/// path wrote.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_of_the_resource_address_with_trailing_slash_lists_metadata_of_the_folder_address(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values("/", "%2F", "%2f")] slash: &str,
) {
    let client = storage_service.metadata_v1beta_client(interface).await;
    let uri = random_uri(storage_service);
    let folder_etag = client
        .set_metadata_value(ResourceLocation::folder_address(&uri), "key", string_value("by-folder"))
        .await
        .expect("set through the folder address failed");

    let queried = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(location(format!("{uri}{slash}"))),
            namespace: None,
        })
        .await
        .expect("query metadata failed");

    assert_eq!(
        queried.results,
        [QueryMetadataResponseEntry {
            user_metadata_key: "key".into(),
            user_metadata: Some(UserMetadataValue {
                value: Some(string_value("by-folder")),
                etag: folder_etag,
            }),
        }]
    );
}

/// A delete through the folder address of a path, with the etag of the value that it reads, leaves the value that the
/// resource address of the path that ends in a slash, literal or percent-encoded, wrote.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_of_the_folder_address_leaves_the_value_of_the_resource_address_with_trailing_slash(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values("/", "%2F", "%2f")] slash: &str,
) {
    let client = storage_service.metadata_v1beta_client(interface).await;
    let uri = random_uri(storage_service);
    let address_etag = client
        .set_metadata_value(location(format!("{uri}{slash}")), "key", string_value("by-address"))
        .await
        .expect("set through the resource address failed");

    let deleted = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![DeleteMetadataBatchRequestEntry {
                resource_location: Some(ResourceLocation::folder_address(&uri)),
                user_metadata_key: "key".into(),
                expected_etag: Some(address_etag.clone()),
                namespace: None,
            }],
        })
        .await
        .expect("delete metadata batch failed");

    assert_matches!(
        deleted.results[0].outcome,
        Some(delete_metadata_batch_response_entry::Outcome::Success(_))
    );
    assert_eq!(
        client
            .get_metadata_batch_sorted(GetMetadataBatchRequest {
                requests: vec![get_entry(&format!("{uri}{slash}"), "key")],
            })
            .await
            .expect("get metadata batch failed")
            .results,
        [get_success(0, "by-address", address_etag)]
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
    use update_metadata_batch_response_entry::Outcome;

    let client = storage_service.metadata_v1beta_client(interface).await;
    let uri = random_uri(storage_service);

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry(&format!("{uri}{slash}"), "key", string_value("by-address"), None),
                UpdateMetadataBatchRequestEntry {
                    resource_location: Some(ResourceLocation::folder_address(&uri)),
                    user_metadata_key: "key".into(),
                    user_metadata: Some(string_value("by-folder")),
                    expected_etag: None,
                    namespace: None,
                },
                update_entry(&format!("{uri}{slash}"), "other", string_value("other"), None),
            ],
        })
        .await
        .expect("update metadata batch failed");

    assert_matches!(
        response.results.as_slice(),
        [
            UpdateMetadataBatchResponseEntry {
                outcome: Some(Outcome::Success(_)),
                ..
            },
            UpdateMetadataBatchResponseEntry {
                outcome: Some(Outcome::Success(_)),
                ..
            },
            UpdateMetadataBatchResponseEntry {
                outcome: Some(Outcome::Success(_)),
                ..
            },
        ]
    );
}

/// The metadata cache keys a resource address that ends in a slash and the folder address of its path alike, so a
/// write through one drops the value that the other cached: the read of the resource address that the cache served
/// before the write queries the metadata backend after it.
#[rstest]
#[serial(cached_storage_service)]
#[test_log::test(tokio::test)]
async fn test_cache_shares_the_resource_address_with_trailing_slash_and_the_folder_address(
    cached_storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    let service = cached_storage_service;
    let client = service.metadata_v1beta_client(interface).await;
    let uri = random_uri(service);
    let address = format!("{uri}/");
    let folder = ResourceLocation::folder_address(&uri);
    let first_etag = client
        .set_metadata_value(folder.clone(), "key", string_value("first"))
        .await
        .expect("set through the folder address failed");
    // Populate the cache.
    read_counted(service, &client, &address).await;
    let cached = read_counted(service, &client, &address).await;

    let second_etag = client
        .set_metadata_value(folder, "key", string_value("second"))
        .await
        .expect("set through the folder address failed");

    assert_eq!(
        cached,
        CountedRead {
            entry: get_success(0, "first", first_etag),
            cache_accesses: 1,
            cache_misses: 0,
            backend_queries: 0,
        }
    );
    // The cache looks up the key of the location and then the cached query of the location, and both miss.
    assert_eq!(
        read_counted(service, &client, &address).await,
        CountedRead {
            entry: get_success(0, "second", second_etag),
            cache_accesses: 2,
            cache_misses: 2,
            backend_queries: 1,
        }
    );
}

/// What a read of the key `key` of a resource address returned, and how many accesses and misses of the metadata cache
/// and queries of the metadata backend it added.
#[derive(Debug, PartialEq)]
struct CountedRead {
    entry: GetMetadataBatchResponseEntry,
    cache_accesses: u64,
    cache_misses: u64,
    backend_queries: u64,
}

/// Reads the key `key` of the resource address `uri` and counts what the read added to the counters of `service`.
async fn read_counted(
    service: &StorageService,
    client: &crate::common::clients::metadata::v1beta::Client,
    uri: &str,
) -> CountedRead {
    let metrics = service.metrics_client();
    let cache_before = metrics.get_metadata_cache_metrics().await;
    let backend_before = metrics.get_postgres_metadata_backend_metrics().await;
    let mut response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![get_entry(uri, "key")],
        })
        .await
        .expect("get metadata batch failed");
    let cache_after = metrics.get_metadata_cache_metrics().await;
    let backend_after = metrics.get_postgres_metadata_backend_metrics().await;

    CountedRead {
        entry: response.results.remove(0),
        cache_accesses: increase(cache_before.cache_access, cache_after.cache_access),
        cache_misses: increase(cache_before.cache_miss, cache_after.cache_miss),
        backend_queries: increase(
            backend_before.query_metadata_batch_count,
            backend_after.query_metadata_batch_count,
        ),
    }
}

/// Returns how much a counter increased from `before` to `after`; a counter never decreases.
#[track_caller]
fn increase(before: u64, after: u64) -> u64 {
    after.checked_sub(before).expect("a counter decreased")
}

fn random_uri(storage_service: &StorageService) -> String {
    storage_service.s3_url_builder().path(get_random_path()).to_string()
}

fn location(uri: impl Into<String>) -> ResourceLocation {
    ResourceLocation::resource_address(uri)
}

fn string_value(value: impl Into<String>) -> google::protobuf::Value {
    google::protobuf::Value {
        kind: Some(google::protobuf::value::Kind::StringValue(value.into())),
    }
}

fn get_entry(uri: &str, key: impl Into<String>) -> GetMetadataBatchRequestEntry {
    GetMetadataBatchRequestEntry {
        resource_location: Some(location(uri)),
        user_metadata_key: key.into(),
        namespace: None,
    }
}

fn get_success(request_index: u32, value: &str, etag: String) -> GetMetadataBatchResponseEntry {
    GetMetadataBatchResponseEntry {
        request_index,
        outcome: Some(get_metadata_batch_response_entry::Outcome::Success(UserMetadataValue {
            value: Some(string_value(value)),
            etag,
        })),
    }
}

fn update_entry(
    uri: &str,
    key: impl Into<String>,
    value: google::protobuf::Value,
    expected_etag: Option<String>,
) -> UpdateMetadataBatchRequestEntry {
    UpdateMetadataBatchRequestEntry {
        resource_location: Some(location(uri)),
        user_metadata_key: key.into(),
        user_metadata: Some(value),
        expected_etag,
        namespace: None,
    }
}
