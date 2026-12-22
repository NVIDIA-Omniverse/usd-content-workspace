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

//! The metadata cache of the PostgreSQL metadata backend, which writes in a mode compatible with release 1.2.5: the
//! locations that share a resource URI of release 1.2.5 read one row, so a write or a delete of one drops the cached
//! values of all of them. This suite goes once that compatibility is dropped.

mod common;

use std::time::Duration;

use assert_matches::assert_matches;
use rstest::{fixture, rstest};
use serial_test::serial;
use storage_service_protos::google::protobuf::Value;

use crate::common::{env::get_env, random::get_random_path, service::Service, types::Interface};

struct RedisCacheServiceSet {
    rd_service: Service,
    wr_service: Service,
}

#[fixture]
#[once]
fn postgres_cache_metadata_service() -> Service {
    Service::builder()
        .enable_s3(true)
        .enable_postgres_metadata()
        .enable_metadata_cache(false)
        .start()
}

#[fixture]
#[once]
fn postgres_redis_metadata_service() -> RedisCacheServiceSet {
    let create_service = || {
        Service::builder()
            .enable_s3(true)
            .enable_redis()
            .enable_postgres_metadata()
            .enable_metadata_cache(true)
            .start()
    };

    RedisCacheServiceSet {
        rd_service: create_service(),
        wr_service: create_service(),
    }
}

/// A write of a location drops the values that the metadata cache holds for every other location with the same
/// resource URI, which read the row of that resource URI. The cached value of a versioned resource address, which has no
/// resource URI, stays.
#[rstest]
#[serial(postgres_cache)]
#[test_log::test(tokio::test)]
async fn test_metadata_cache_write_invalidates_every_location_of_its_resource_uri(
    postgres_cache_metadata_service: &Service,
) {
    let service = postgres_cache_metadata_service;
    let locations = CacheGroup::new(&create_resource_uri());
    locations.seed(service).await;
    // Populate the cache.
    locations.read(service).await;
    let cached = locations.read(service).await;

    locations.write(service, "second").await;

    assert_eq!(cached, CacheGroup::read_from_cache("first"));
    assert_eq!(
        locations.read(service).await,
        CacheGroup {
            versioned_content: read_from_backend(Some("second")),
            resource_address_with_slash: read_from_backend(Some("second")),
            v1beta_identity: read_from_backend(Some("second")),
            content: read_from_backend(Some("second")),
            folder_address: read_from_backend(Some("second")),
            versioned_address: read_from_cache("own"),
        }
    );
}

/// A delete of a location drops the values that the metadata cache holds for every other location with the same
/// resource URI, which read the row of that resource URI that the delete deletes. The cached value of a versioned
/// resource address, which has no resource URI, stays.
#[rstest]
#[serial(postgres_cache)]
#[test_log::test(tokio::test)]
async fn test_metadata_cache_delete_invalidates_every_location_of_its_resource_uri(
    postgres_cache_metadata_service: &Service,
) {
    let service = postgres_cache_metadata_service;
    let locations = CacheGroup::new(&create_resource_uri());
    locations.seed(service).await;
    // Populate the cache.
    locations.read(service).await;
    let cached = locations.read(service).await;

    locations.delete(service).await;

    assert_eq!(cached, CacheGroup::read_from_cache("first"));
    assert_eq!(
        locations.read(service).await,
        CacheGroup {
            versioned_content: read_from_backend(None),
            resource_address_with_slash: read_from_backend(None),
            v1beta_identity: read_from_backend(None),
            content: read_from_backend(None),
            folder_address: read_from_backend(None),
            versioned_address: read_from_cache("own"),
        }
    );
}

/// A write of a location through one replica drops the values that the L2 cache and the L1 cache of another replica
/// hold for every other location with the same resource URI. The cached value of a versioned resource address, which
/// has no resource URI, stays.
#[rstest]
#[serial(redis_postgres)]
#[test_log::test(tokio::test)]
async fn test_redis_metadata_cache_write_invalidates_every_location_of_its_resource_uri(
    postgres_redis_metadata_service: &RedisCacheServiceSet,
) {
    let wr_service = &postgres_redis_metadata_service.wr_service;
    let rd_service = &postgres_redis_metadata_service.rd_service;
    let locations = CacheGroup::new(&create_resource_uri());
    locations.seed(wr_service).await;
    // Populate the caches.
    locations.read(rd_service).await;
    let cached = locations.read(rd_service).await;

    locations.write(wr_service, "second").await;
    // Wait a little for the invalidation message to arrive.
    tokio::time::sleep(Duration::from_secs(1)).await;

    assert_eq!(cached, CacheGroup::read_from_cache("first"));
    assert_eq!(
        locations.read(rd_service).await,
        CacheGroup {
            versioned_content: read_from_backend(Some("second")),
            resource_address_with_slash: read_from_backend(Some("second")),
            v1beta_identity: read_from_backend(Some("second")),
            content: read_from_backend(Some("second")),
            folder_address: read_from_backend(Some("second")),
            versioned_address: read_from_cache("own"),
        }
    );
}

/// The locations of a path whose cached values a write or a delete drops, or a value of each of them. The first two
/// locations are the ones that writes and deletes go through, one for each resource URI of release 1.2.5.
#[derive(Debug, PartialEq)]
struct CacheGroup<T> {
    /// The content at the versioned resource address `<path>?version-id=v1` with the resource etag `"e1"`.
    versioned_content: T,
    /// The resource address of the path that ends in a slash.
    resource_address_with_slash: T,
    /// The v1beta identity of the version `v2` with the etag `"e1"`, which shares the resource URI of
    /// `versioned_content`.
    v1beta_identity: T,
    /// The content at the resource address of the path with the resource etag `"e1"`, which shares the resource URI of
    /// `versioned_content`.
    content: T,
    /// The folder address of the path, which shares the resource URI of `resource_address_with_slash`.
    folder_address: T,
    /// The versioned resource address `<path>?version-id=v1`, which has no resource URI.
    versioned_address: T,
}

impl CacheGroup<CacheGroupLocation> {
    fn new(address: &str) -> Self {
        use crate::common::clients::metadata::types::{
            v1beta::{self, ResourceLocationExt as _},
            v1beta2::{self, ResourceLocationExt as _},
        };

        Self {
            versioned_content: CacheGroupLocation::V1beta2(v1beta2::ResourceLocation::content_at_resource_address(
                format!("{address}?version-id=v1"),
                "\"e1\"",
            )),
            resource_address_with_slash: CacheGroupLocation::V1beta2(v1beta2::ResourceLocation::resource_address(
                format!("{address}/"),
            )),
            v1beta_identity: CacheGroupLocation::V1beta(v1beta::ResourceLocation::resource_identity(format!(
                "{address}?version-id=v2&etag=%22e1%22"
            ))),
            content: CacheGroupLocation::V1beta2(v1beta2::ResourceLocation::content_at_resource_address(
                address, "\"e1\"",
            )),
            folder_address: CacheGroupLocation::V1beta2(v1beta2::ResourceLocation::folder_address(address)),
            versioned_address: CacheGroupLocation::V1beta2(v1beta2::ResourceLocation::resource_address(format!(
                "{address}?version-id=v1"
            ))),
        }
    }

    /// Writes `first` through the locations that writes go through and `own` through the versioned resource address.
    async fn seed(&self, service: &Service) {
        self.write(service, "first").await;
        self.versioned_address.write(service, "own").await;
    }

    /// Writes `value` through the locations that writes go through.
    async fn write(&self, service: &Service, value: &str) {
        self.versioned_content.write(service, value).await;
        self.resource_address_with_slash.write(service, value).await;
    }

    /// Deletes the value of the locations that deletes go through.
    async fn delete(&self, service: &Service) {
        self.versioned_content.delete(service).await;
        self.resource_address_with_slash.delete(service).await;
    }

    /// Reads each location in a request of its own, as the backend reads the entries of one request together.
    async fn read(&self, service: &Service) -> CacheGroup<CacheGroupRead> {
        CacheGroup {
            versioned_content: self.versioned_content.read(service).await,
            resource_address_with_slash: self.resource_address_with_slash.read(service).await,
            v1beta_identity: self.v1beta_identity.read(service).await,
            content: self.content.read(service).await,
            folder_address: self.folder_address.read(service).await,
            versioned_address: self.versioned_address.read(service).await,
        }
    }
}

impl CacheGroup<CacheGroupRead> {
    /// The reads that the metadata cache serves after [`CacheGroup::seed`] wrote `value`.
    fn read_from_cache(value: &str) -> Self {
        Self {
            versioned_content: read_from_cache(value),
            resource_address_with_slash: read_from_cache(value),
            v1beta_identity: read_from_cache(value),
            content: read_from_cache(value),
            folder_address: read_from_cache(value),
            versioned_address: read_from_cache("own"),
        }
    }
}

/// A resource location of either Metadata API version.
enum CacheGroupLocation {
    V1beta(crate::common::clients::metadata::types::v1beta::ResourceLocation),
    V1beta2(crate::common::clients::metadata::types::v1beta2::ResourceLocation),
}

impl CacheGroupLocation {
    fn v1beta2(&self) -> &crate::common::clients::metadata::types::v1beta2::ResourceLocation {
        let Self::V1beta2(location) = self else {
            panic!("only v1beta2 locations are written");
        };

        location
    }

    async fn write(&self, service: &Service, value: &str) {
        use crate::common::clients::metadata::types::v1beta2::{
            update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest, UpdateMetadataBatchRequestEntry,
        };

        let response = service
            .metadata_v1beta2_client(Interface::Grpc)
            .await
            .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
                requests: vec![UpdateMetadataBatchRequestEntry {
                    resource_location: Some(self.v1beta2().clone()),
                    user_metadata_key: "key".into(),
                    user_metadata: Some(create_string_value(value)),
                    expected_etag: None,
                    namespace: None,
                }],
            })
            .await
            .expect("update metadata batch failed");

        assert_matches!(response.results[0].outcome, Some(Outcome::Success(_)));
    }

    async fn delete(&self, service: &Service) {
        use crate::common::clients::metadata::types::v1beta2::{
            delete_metadata_batch_response_entry::Outcome, DeleteMetadataBatchRequest, DeleteMetadataBatchRequestEntry,
        };

        let response = service
            .metadata_v1beta2_client(Interface::Grpc)
            .await
            .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
                requests: vec![DeleteMetadataBatchRequestEntry {
                    resource_location: Some(self.v1beta2().clone()),
                    user_metadata_key: "key".into(),
                    expected_etag: None,
                    namespace: None,
                }],
            })
            .await
            .expect("delete metadata batch failed");

        assert_matches!(response.results[0].outcome, Some(Outcome::Success(_)));
    }

    /// Reads `key` of the location, counting the accesses and misses of the metadata cache and the queries of the
    /// metadata backend that the read adds.
    async fn read(&self, service: &Service) -> CacheGroupRead {
        use crate::common::clients::metadata::types::{v1beta, v1beta2};

        let metrics = service.metrics_client();
        let cache_before = metrics.get_metadata_cache_metrics().await;
        let backend_before = metrics.get_postgres_metadata_backend_metrics().await;
        let value = match self {
            Self::V1beta(location) => {
                match service
                    .metadata_v1beta_client(Interface::Grpc)
                    .await
                    .get_metadata_batch_sorted(v1beta::GetMetadataBatchRequest {
                        requests: vec![v1beta::GetMetadataBatchRequestEntry {
                            resource_location: Some(location.clone()),
                            user_metadata_key: "key".into(),
                            namespace: None,
                        }],
                    })
                    .await
                    .expect("get metadata batch failed")
                    .results
                    .remove(0)
                    .outcome
                {
                    Some(v1beta::get_metadata_batch_response_entry::Outcome::Success(value)) => value.value,
                    _ => None,
                }
            },
            Self::V1beta2(location) => {
                match service
                    .metadata_v1beta2_client(Interface::Grpc)
                    .await
                    .get_metadata_batch_sorted(v1beta2::GetMetadataBatchRequest {
                        requests: vec![v1beta2::GetMetadataBatchRequestEntry {
                            resource_location: Some(location.clone()),
                            user_metadata_key: "key".into(),
                            namespace: None,
                        }],
                    })
                    .await
                    .expect("get metadata batch failed")
                    .results
                    .remove(0)
                    .outcome
                {
                    Some(v1beta2::get_metadata_batch_response_entry::Outcome::Success(value)) => value.value,
                    _ => None,
                }
            },
        };
        let cache_after = metrics.get_metadata_cache_metrics().await;
        let backend_after = metrics.get_postgres_metadata_backend_metrics().await;

        CacheGroupRead {
            value,
            added_cache_accesses: increase(cache_before.cache_access, cache_after.cache_access),
            added_cache_misses: increase(cache_before.cache_miss, cache_after.cache_miss),
            added_backend_queries: increase(
                backend_before.query_metadata_batch_count,
                backend_after.query_metadata_batch_count,
            ),
        }
    }
}

/// What a read of a location returned, and how many accesses and misses of the metadata cache and queries of the
/// metadata backend it added.
#[derive(Debug, PartialEq)]
struct CacheGroupRead {
    value: Option<Value>,
    added_cache_accesses: u64,
    added_cache_misses: u64,
    added_backend_queries: u64,
}

/// A read of `value` that the metadata cache serves.
fn read_from_cache(value: &str) -> CacheGroupRead {
    CacheGroupRead {
        value: Some(create_string_value(value)),
        added_cache_accesses: 1,
        added_cache_misses: 0,
        added_backend_queries: 0,
    }
}

/// A read of `value`, none for a missing one, that misses the metadata cache and queries the metadata backend. The
/// cache looks up the key of the location and then the cached query of the location, and both miss.
fn read_from_backend(value: Option<&str>) -> CacheGroupRead {
    CacheGroupRead {
        value: value.map(create_string_value),
        added_cache_accesses: 2,
        added_cache_misses: 2,
        added_backend_queries: 1,
    }
}

/// Returns how much a counter increased from `before` to `after`; a counter never decreases.
#[track_caller]
fn increase(before: u64, after: u64) -> u64 {
    after.checked_sub(before).expect("a counter decreased")
}

fn create_string_value(value: impl Into<String>) -> Value {
    use storage_service_protos::google::protobuf::value::Kind;

    Value {
        kind: Some(Kind::StringValue(value.into())),
    }
}

fn create_resource_uri() -> String {
    get_env().unwrap_s3().resource_url(get_random_path())
}
