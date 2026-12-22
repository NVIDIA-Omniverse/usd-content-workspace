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

//! Compatibility of the PostgreSQL metadata backend with release 1.2.5 over the Metadata API v1beta2: the content at a
//! resource address keeps its metadata under the resource URI of the v1beta identity of that content, which the content
//! at every resource address of the path with the same resource etag shares, and a resource address that ends in a
//! slash shares the resource URI of the folder address of its path. Locations that share a resource URI read what one
//! of them writes until they are written themselves. This suite goes once that compatibility is dropped.

mod common;

use assert_matches::assert_matches;
use rstest::{fixture, rstest};
use storage_service_protos::google;

use crate::common::clients::metadata::types::v1beta::{self as v1beta, ResourceLocationExt as _};
use crate::common::clients::metadata::types::v1beta2::{
    GetMetadataBatchRequestEntry, GetMetadataBatchResponseEntry, QueryMetadataResponse, QueryMetadataResponseEntry,
    ResourceLocation, ResourceLocationExt, UpdateMetadataBatchRequestEntry, UpdateMetadataBatchResponseEntry,
};
use crate::common::random::{get_random_alphanumeric_string, get_random_path};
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

/// The content at a resource address keeps its metadata in the `metadata` table of release 1.2.5 under the resource
/// URI of the v1beta identity of that content: the canonical address without its query, followed by the resource etag
/// as the `etag` query parameter. Unlike release 1.2.5, `&` and `=` in the etag stay percent-encoded.
#[rstest]
#[case::quoted("", "\"e1\"", "?etag=%22e1%22")]
#[case::characters("", "\"a&b+c%=?/[]\\^`{|}#<>\"", "?etag=%22a%26b%2Bc%25%3D?/[]\\^`{|}%23%3C%3E%22")]
#[case::encoded_path_query_and_fragment(
    "/a%2fb+c%7E%7e/%C3%A9?download=1#s",
    "\"e1\"",
    "/a/b+c~~/%C3%A9?etag=%22e1%22"
)]
#[case::version_id("?version-id=v1", "\"e1\"", "?etag=%22e1%22")]
#[case::etag_form("?etag=%22e0%22", "\"e1\"", "?etag=%22e1%22")]
#[test_log::test(tokio::test)]
async fn test_content_at_resource_address_keeps_the_resource_uri_of_release_1_2_5(
    storage_service: &StorageService,
    #[case] suffix: &str,
    #[case] etag: &str,
    #[case] resource_uri_suffix: &str,
) {
    let client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    // The path has no characters that the canonical form would change, so that the URI is a prefix of the stored one.
    let uri = storage_service
        .s3_url_builder()
        .path(format!(
            "{}/{}",
            get_random_alphanumeric_string(24),
            get_random_alphanumeric_string(24)
        ))
        .to_string();

    set_metadata(
        &client,
        ResourceLocation::content_at_resource_address(format!("{uri}{suffix}"), etag),
        "key",
        string_value("value"),
    )
    .await;

    assert_eq!(stored_resource_uris(&uri), [format!("{uri}{resource_uri_suffix}")]);
}

/// The content at a resource address, at its versioned resource address and at its address in etag form share the
/// resource URI of release 1.2.5 when they share the resource etag, so that each reads what another one writes.
#[rstest]
#[case::address_read_through_the_versioned_address("", "?version-id=v1")]
#[case::versioned_address_read_through_the_address("?version-id=v1", "")]
#[case::etag_form_read_through_the_address("?etag=%22e1%22", "")]
#[case::address_read_through_the_etag_form("", "?etag=%22e1%22")]
#[test_log::test(tokio::test)]
async fn test_content_is_read_through_every_address_with_its_resource_etag(
    storage_service: &StorageService,
    #[case] written_suffix: &str,
    #[case] read_suffix: &str,
) {
    let client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);

    let etag = set_metadata(
        &client,
        ResourceLocation::content_at_resource_address(format!("{uri}{written_suffix}"), "\"e1\""),
        "key",
        string_value("value"),
    )
    .await;

    assert_eq!(
        get_metadata_values(
            &client,
            [ResourceLocation::content_at_resource_address(
                format!("{uri}{read_suffix}"),
                "\"e1\""
            )]
        )
        .await,
        [get_success(0, "value", etag)]
    );
}

/// A query of the content at a resource address lists what the content at the versioned resource address with the same
/// resource etag wrote, and the other way around.
#[rstest]
#[case::address_queried_through_the_versioned_address("", "?version-id=v1")]
#[case::versioned_address_queried_through_the_address("?version-id=v1", "")]
#[test_log::test(tokio::test)]
async fn test_query_of_the_content_lists_what_every_address_with_its_resource_etag_wrote(
    storage_service: &StorageService,
    #[case] written_suffix: &str,
    #[case] queried_suffix: &str,
) {
    use crate::common::clients::metadata::types::v1beta2::{QueryMetadataRequest, UserMetadataValue};

    let client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);

    let etag = set_metadata(
        &client,
        ResourceLocation::content_at_resource_address(format!("{uri}{written_suffix}"), "\"e1\""),
        "key",
        string_value("value"),
    )
    .await;

    assert_eq!(
        client
            .query_metadata_sorted(QueryMetadataRequest {
                resource_location: Some(ResourceLocation::content_at_resource_address(
                    format!("{uri}{queried_suffix}"),
                    "\"e1\""
                )),
                namespace: None,
            })
            .await
            .expect("query metadata failed"),
        QueryMetadataResponse {
            results: vec![QueryMetadataResponseEntry {
                user_metadata_key: "key".into(),
                user_metadata: Some(UserMetadataValue {
                    value: Some(string_value("value")),
                    etag,
                }),
            }],
        }
    );
}

/// The resource address in etag form `<address>?etag=<etag>` is the resource URI that the content at `<address>` with
/// the resource etag `<etag>` keeps in the `metadata` table, but not a location of that content: a batch writes both.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_batch_writes_the_address_in_etag_form_apart_from_the_content_at_the_address(
    storage_service: &StorageService,
) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);
    let content = ResourceLocation::content_at_resource_address(&uri, "\"e1\"");
    let etag_form = ResourceLocation::resource_address(format!("{uri}?etag=%22e1%22"));

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry(content.clone(), "content"),
                update_entry(etag_form.clone(), "etag-form"),
            ],
        })
        .await
        .expect("update metadata batch failed");

    assert_eq!(
        get_metadata_values(&client, [content, etag_form]).await,
        [
            get_success(0, "content", update_success_etag(&response.results[0])),
            get_success(1, "etag-form", update_success_etag(&response.results[1]))
        ]
    );
}

/// The folder address of a path reads what the resource address of the path with a trailing slash, literal or
/// percent-encoded, writes, with or without a trailing slash of its own.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_folder_address_reads_metadata_written_through_the_resource_address_with_trailing_slash(
    storage_service: &StorageService,
    #[values("/", "%2F")] slash: &str,
    #[values("/", "")] folder_slash: &str,
) {
    let client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);

    let etag = set_metadata(
        &client,
        ResourceLocation::resource_address(format!("{uri}{slash}")),
        "key",
        string_value("value"),
    )
    .await;

    assert_eq!(
        get_metadata_values(
            &client,
            [ResourceLocation::folder_address(format!("{uri}{folder_slash}"))]
        )
        .await,
        [get_success(0, "value", etag)]
    );
}

/// The resource address of a path with a trailing slash, literal or percent-encoded, reads what the folder address of
/// the path writes.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_resource_address_with_trailing_slash_reads_metadata_written_through_the_folder_address(
    storage_service: &StorageService,
    #[values("/", "%2F")] slash: &str,
) {
    let client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);

    let etag = set_metadata(
        &client,
        ResourceLocation::folder_address(&uri),
        "key",
        string_value("value"),
    )
    .await;

    assert_eq!(
        get_metadata_values(&client, [ResourceLocation::resource_address(format!("{uri}{slash}"))]).await,
        [get_success(0, "value", etag)]
    );
}

/// The folder address of a path reads what a resource address of the Metadata API v1beta that ends in a slash writes,
/// and that resource address reads what the folder address writes.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_folder_address_reads_metadata_written_through_the_v1beta_resource_address_with_trailing_slash(
    storage_service: &StorageService,
    #[values("/", "%2F")] slash: &str,
) {
    let v1beta_client = storage_service.metadata_v1beta_client(Interface::Grpc).await;
    let v1beta2_client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);

    let etag = v1beta_client
        .set_metadata_value(
            v1beta::ResourceLocation::resource_address(format!("{uri}{slash}")),
            "key",
            string_value("value"),
        )
        .await
        .expect("set metadata through v1beta failed");

    assert_eq!(
        get_metadata_values(&v1beta2_client, [ResourceLocation::folder_address(&uri)]).await,
        [get_success(0, "value", etag)]
    );
}

/// A resource address of the Metadata API v1beta that ends in a slash reads what the folder address of its path
/// writes.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_v1beta_resource_address_with_trailing_slash_reads_metadata_written_through_the_folder_address(
    storage_service: &StorageService,
    #[values("/", "%2F")] slash: &str,
) {
    use v1beta::get_metadata_batch_response_entry::Outcome;

    let v1beta_client = storage_service.metadata_v1beta_client(Interface::Grpc).await;
    let v1beta2_client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);

    let etag = set_metadata(
        &v1beta2_client,
        ResourceLocation::folder_address(&uri),
        "key",
        string_value("value"),
    )
    .await;

    assert_matches!(
        &v1beta_client
            .get_metadata_batch_sorted(v1beta::GetMetadataBatchRequest {
                requests: vec![v1beta::GetMetadataBatchRequestEntry {
                    resource_location: Some(v1beta::ResourceLocation::resource_address(format!("{uri}{slash}"))),
                    user_metadata_key: "key".into(),
                    namespace: None,
                }],
            })
            .await
            .expect("get metadata batch failed")
            .results[0]
            .outcome,
        Some(Outcome::Success(entry)) if entry.value == Some(string_value("value")) && entry.etag == etag
    );
}

fn random_uri(storage_service: &StorageService) -> String {
    storage_service.s3_url_builder().path(get_random_path()).to_string()
}

fn string_value(value: impl Into<String>) -> google::protobuf::Value {
    google::protobuf::Value {
        kind: Some(google::protobuf::value::Kind::StringValue(value.into())),
    }
}

/// An entry that writes `value` as the value of `key`.
fn update_entry(location: ResourceLocation, value: &str) -> UpdateMetadataBatchRequestEntry {
    UpdateMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: "key".into(),
        user_metadata: Some(string_value(value)),
        expected_etag: None,
        namespace: None,
    }
}

/// Writes `value` as `key` through `location` and returns the etag of the entry.
async fn set_metadata(
    client: &crate::common::clients::metadata::v1beta2::Client,
    location: ResourceLocation,
    key: &str,
    value: google::protobuf::Value,
) -> String {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![UpdateMetadataBatchRequestEntry {
                resource_location: Some(location),
                user_metadata_key: key.into(),
                user_metadata: Some(value),
                expected_etag: None,
                namespace: None,
            }],
        })
        .await
        .expect("update metadata batch failed");

    update_success_etag(&response.results[0])
}

fn update_success_etag(entry: &UpdateMetadataBatchResponseEntry) -> String {
    use crate::common::clients::metadata::types::v1beta2::update_metadata_batch_response_entry::Outcome;

    match &entry.outcome {
        Some(Outcome::Success(success)) => success.etag.clone(),
        outcome => panic!("success outcome expected, got {outcome:?}"),
    }
}

/// Reads `key` through each of `locations` in one batch.
async fn get_metadata_values(
    client: &crate::common::clients::metadata::v1beta2::Client,
    locations: impl IntoIterator<Item = ResourceLocation>,
) -> Vec<GetMetadataBatchResponseEntry> {
    use crate::common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: locations
                .into_iter()
                .map(|location| GetMetadataBatchRequestEntry {
                    resource_location: Some(location),
                    user_metadata_key: "key".into(),
                    namespace: None,
                })
                .collect(),
        })
        .await
        .expect("get metadata batch failed")
        .results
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

/// Returns the resource URIs of the rows of `key` in the `metadata` table that start with `uri`.
fn stored_resource_uris(uri: &str) -> Vec<String> {
    let pattern = format!("{uri}%");
    common::env::get_env().unwrap_postgres().with_client(move |client| {
        client
            .query(
                "SELECT resource_uri FROM public.metadata WHERE resource_uri LIKE $1 AND metadata_key = 'key'",
                &[&pattern],
            )
            .expect("failed to read the rows")
            .into_iter()
            .map(|row| row.get::<_, String>(0))
            .collect()
    })
}
