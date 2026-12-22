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

use crate::common::clients::metadata::types::v1beta::{self as v1beta, ResourceLocationExt as _};
use crate::common::clients::metadata::types::v1beta2::{
    batch_error_entry, DeleteMetadataBatchRequestEntry, DeleteMetadataBatchResponseEntry, GetMetadataBatchRequestEntry,
    GetMetadataBatchResponse, GetMetadataBatchResponseEntry, QueryMetadataResponse, QueryMetadataResponseEntry,
    ResourceLocation, ResourceLocationExt, UpdateMetadataBatchRequestEntry, UpdateMetadataBatchResponse,
    UpdateMetadataBatchResponseEntry,
};
use crate::common::random::{get_random_alphanumeric_string, get_random_path};
use crate::common::service::Service as StorageService;
use crate::common::types::Interface;

const ALL_KINDS: [Kind; 5] = [
    Kind::ResourceAddress,
    Kind::ResourceAddressWithEtag,
    Kind::VersionedResourceAddress,
    Kind::VersionedResourceAddressWithEtag,
    Kind::FolderAddress,
];
/// The most entries a metadata batch request may hold.
const MAX_BATCH_SIZE: usize = 200;

#[fixture]
#[once]
fn storage_service() -> StorageService {
    StorageService::builder()
        .enable_s3(true)
        .enable_postgres_metadata()
        .start()
}

#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_content_at_resource_address_reads_metadata_written_through_v1beta_identity(
    storage_service: &StorageService,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::get_metadata_batch_response_entry::Outcome;
    use crate::common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    let v1beta_client = storage_service.metadata_v1beta_client(interface).await;
    let v1beta2_client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(storage_service);
    let content_etag = get_random_alphanumeric_string(16);
    let value = string_value("value");
    let etag = v1beta_client
        .set_metadata_value(
            v1beta::ResourceLocation::resource_identity(format!("{uri}?etag=%22{content_etag}%22")),
            "key",
            value.clone(),
        )
        .await
        .expect("set metadata through the v1beta identity failed");

    let response = v1beta2_client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![get_entry(
                ResourceLocation::content_at_resource_address(&uri, format!("\"{content_etag}\"")),
                "key",
            )],
        })
        .await
        .expect("get metadata batch failed");

    assert_matches!(
        &response.results[0].outcome,
        Some(Outcome::Success(entry)) if entry.value == Some(value) && entry.etag == etag
    );
}

#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_v1beta_identity_reads_metadata_written_through_content_at_resource_address(
    storage_service: &StorageService,
    #[case] interface: Interface,
) {
    use v1beta::get_metadata_batch_response_entry::Outcome;

    let v1beta_client = storage_service.metadata_v1beta_client(interface).await;
    let v1beta2_client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(storage_service);
    let content_etag = get_random_alphanumeric_string(16);
    let value = string_value("value");
    let etag = set_metadata(
        &v1beta2_client,
        ResourceLocation::content_at_resource_address(&uri, format!("\"{content_etag}\"")),
        "key",
        value.clone(),
    )
    .await;

    let response = v1beta_client
        .get_metadata_batch_sorted(v1beta::GetMetadataBatchRequest {
            requests: vec![v1beta::GetMetadataBatchRequestEntry {
                resource_location: Some(v1beta::ResourceLocation::resource_identity(format!(
                    "{uri}?etag=%22{content_etag}%22"
                ))),
                user_metadata_key: "key".into(),
                namespace: None,
            }],
        })
        .await
        .expect("get metadata batch failed");

    assert_matches!(
        &response.results[0].outcome,
        Some(Outcome::Success(entry)) if entry.value == Some(value) && entry.etag == etag
    );
}

#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_query_metadata_by_content_at_resource_address(
    storage_service: &StorageService,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{QueryMetadataRequest, UserMetadataValue};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(storage_service);
    let etag_a = set_metadata(
        &client,
        ResourceLocation::content_at_resource_address(&uri, "\"e1\""),
        "key-a",
        string_value("value-a"),
    )
    .await;
    let etag_b = set_metadata(
        &client,
        ResourceLocation::content_at_resource_address(&uri, "\"e1\""),
        "key-b",
        string_value("value-b"),
    )
    .await;

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(ResourceLocation::content_at_resource_address(&uri, "\"e1\"")),
            namespace: None,
        })
        .await
        .expect("query metadata failed");

    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![
                QueryMetadataResponseEntry {
                    user_metadata_key: "key-a".into(),
                    user_metadata: Some(UserMetadataValue {
                        value: Some(string_value("value-a")),
                        etag: etag_a,
                    }),
                },
                QueryMetadataResponseEntry {
                    user_metadata_key: "key-b".into(),
                    user_metadata: Some(UserMetadataValue {
                        value: Some(string_value("value-b")),
                        etag: etag_b,
                    }),
                },
            ],
        }
    );
}

#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_query_metadata_invalid_resource_etag_is_rejected(
    storage_service: &StorageService,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::QueryMetadataRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(storage_service);

    let status = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(ResourceLocation::content_at_resource_address(&uri, "W/\"e1\"")),
            namespace: None,
        })
        .await
        .expect_err("query metadata succeeded");

    assert_eq!(
        get_code_and_message(&status, interface),
        rejection(interface, "resource etag is not a valid strong entity tag")
    );
}

/// A batch with an entry whose resource etag or resource address is invalid is rejected as a whole, without writing
/// its other entries.
#[rstest]
#[case::empty_etag(|uri: &str| ResourceLocation::content_at_resource_address(uri, ""), "resource etag is not a valid strong entity tag")]
#[case::weak_etag(|uri: &str| ResourceLocation::content_at_resource_address(uri, "W/\"e1\""), "resource etag is not a valid strong entity tag")]
#[case::long_etag(
    |uri: &str| ResourceLocation::content_at_resource_address(uri, format!("\"{}\"", "e".repeat(1023))),
    "resource etag is not a valid strong entity tag"
)]
#[case::missing_address(|_: &str| ResourceLocation::content_at_resource_address("", "\"e1\""), "resource etag requires a resource address")]
#[case::weak_etag_of_a_version(
    |uri: &str| ResourceLocation::content_at_resource_address(format!("{uri}?version-id=v1"), "W/\"e1\""),
    "resource etag is not a valid strong entity tag"
)]
#[test_log::test(tokio::test)]
async fn test_update_batch_invalid_resource_etag_is_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[case] location: fn(&str) -> ResourceLocation,
    #[case] message: &str,
) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(storage_service);

    let status = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry(ResourceLocation::resource_address(&uri), "key"),
                update_entry(location(&uri), "key"),
            ],
        })
        .await
        .expect_err("update metadata batch succeeded");

    assert_eq!(get_code_and_message(&status, interface), rejection(interface, message));
    assert_eq!(read_resource_and_content_values(&client, &uri).await, [None, None]);
}

/// A delete batch with an entry whose resource etag is not a strong entity tag is rejected as a whole, without deleting
/// its other entries, as a write batch is.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_batch_resource_etag_that_is_not_a_strong_entity_tag_is_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values("e1", "W/\"e1\"")] etag: &str,
) {
    use crate::common::clients::metadata::types::v1beta2::DeleteMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(storage_service);
    set_metadata(
        &client,
        ResourceLocation::resource_address(&uri),
        "key",
        string_value("value"),
    )
    .await;

    let status = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                delete_entry(ResourceLocation::resource_address(&uri), "key", None),
                delete_entry(ResourceLocation::content_at_resource_address(&uri, etag), "key", None),
            ],
        })
        .await
        .expect_err("delete metadata batch succeeded");

    assert_eq!(
        get_code_and_message(&status, interface),
        rejection(interface, "resource etag is not a valid strong entity tag")
    );
    assert_eq!(
        read_resource_and_content_values(&client, &uri).await,
        [Some(string_value("value")), None]
    );
}

/// A read batch with an entry whose resource location is invalid is rejected as a whole without reaching the metadata
/// backend, while a valid batch reaches it.
#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_with_an_invalid_entry_is_rejected(#[case] interface: Interface) {
    use crate::common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    // A service of its own, so that no other test calls the metadata backend between the scrapes.
    let storage_service = StorageService::builder()
        .enable_s3(true)
        .enable_postgres_metadata()
        .start();
    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(&storage_service);

    let status = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                get_entry(ResourceLocation::resource_address(&uri), "key"),
                get_entry(ResourceLocation::content_at_resource_address(&uri, "e1"), "key"),
                get_entry(ResourceLocation::content_at_resource_address(&uri, "\"e1\""), "key"),
            ],
        })
        .await
        .expect_err("get metadata batch succeeded");
    let calls_after_rejected_batch = get_metadata_batch_backend_calls(&storage_service).await;
    client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![get_entry(ResourceLocation::resource_address(&uri), "key")],
        })
        .await
        .expect("get metadata batch failed");
    let calls_after_valid_batch = get_metadata_batch_backend_calls(&storage_service).await;

    assert_eq!(
        get_code_and_message(&status, interface),
        rejection(interface, "resource etag is not a valid strong entity tag")
    );
    assert_eq!((calls_after_rejected_batch, calls_after_valid_batch), (0, 1));
}

/// A write batch with more entries than the limit is rejected as a whole and writes none of its entries, also when
/// some of them are invalid and the valid ones alone are within the limit.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_batch_over_the_size_limit_is_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(false, true)] with_invalid_entry: bool,
) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uris = random_uris(storage_service, MAX_BATCH_SIZE + 1);

    let status = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: over_limit_locations(&uris, with_invalid_entry)
                .map(|location| update_entry(location, "key"))
                .collect(),
        })
        .await
        .expect_err("update metadata batch succeeded");

    assert_eq!(status.code(), Code::InvalidArgument);
    assert_eq!(
        get_metadata_values(&client, resource_addresses(&uris[..MAX_BATCH_SIZE])).await,
        (0..MAX_BATCH_SIZE as u32).map(get_not_found).collect::<Vec<_>>()
    );
}

/// A delete batch with more entries than the limit is rejected as a whole and deletes none of its entries, also when
/// some of them are invalid and the valid ones alone are within the limit.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_batch_over_the_size_limit_is_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(false, true)] with_invalid_entry: bool,
) {
    use crate::common::clients::metadata::types::v1beta2::DeleteMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uris = random_uris(storage_service, MAX_BATCH_SIZE + 1);
    let etag = set_metadata(
        &client,
        ResourceLocation::resource_address(&uris[0]),
        "key",
        string_value("value"),
    )
    .await;

    let status = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: over_limit_locations(&uris, with_invalid_entry)
                .map(|location| delete_entry(location, "key", None))
                .collect(),
        })
        .await
        .expect_err("delete metadata batch succeeded");

    assert_eq!(status.code(), Code::InvalidArgument);
    assert_eq!(
        get_metadata_values(&client, [ResourceLocation::resource_address(&uris[0])]).await,
        [get_success(0, "value", etag)]
    );
}

/// A read batch with more entries than the limit is rejected as a whole, also when some of its entries are invalid
/// and the valid ones alone are within the limit.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_get_batch_over_the_size_limit_is_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(false, true)] with_invalid_entry: bool,
) {
    use crate::common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uris = random_uris(storage_service, MAX_BATCH_SIZE + 1);

    let status = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: over_limit_locations(&uris, with_invalid_entry)
                .map(|location| get_entry(location, "key"))
                .collect(),
        })
        .await
        .expect_err("get metadata batch succeeded");

    assert_eq!(status.code(), Code::InvalidArgument);
}

/// A write batch with as many entries as the limit writes every entry.
#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_update_batch_at_the_size_limit_is_written(
    storage_service: &StorageService,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uris = random_uris(storage_service, MAX_BATCH_SIZE);

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: resource_addresses(&uris)
                .map(|location| update_entry(location, "key"))
                .collect(),
        })
        .await
        .expect("update metadata batch failed");

    assert_eq!(update_error_codes(&response), vec![None; MAX_BATCH_SIZE]);
    assert_eq!(
        get_metadata_values(&client, resource_addresses(&uris)).await,
        get_successes(&response)
    );
}

/// A read batch with as many entries as the limit reads every entry.
#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_get_batch_at_the_size_limit_is_read(storage_service: &StorageService, #[case] interface: Interface) {
    use crate::common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uris = random_uris(storage_service, MAX_BATCH_SIZE);
    let written = set_metadata_at(&client, &uris).await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: resource_addresses(&uris)
                .map(|location| get_entry(location, "key"))
                .collect(),
        })
        .await
        .expect("get metadata batch failed");

    assert_eq!(response.results, get_successes(&written));
}

/// A delete batch with as many entries as the limit deletes every entry.
#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_delete_batch_at_the_size_limit_is_deleted(
    storage_service: &StorageService,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::DeleteMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uris = random_uris(storage_service, MAX_BATCH_SIZE);
    set_metadata_at(&client, &uris).await;

    let response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: resource_addresses(&uris)
                .map(|location| delete_entry(location, "key", None))
                .collect(),
        })
        .await
        .expect("delete metadata batch failed");

    assert_eq!(
        response.results,
        (0..MAX_BATCH_SIZE as u32).map(delete_success).collect::<Vec<_>>()
    );
    assert_eq!(
        get_metadata_values(&client, resource_addresses(&uris)).await,
        (0..MAX_BATCH_SIZE as u32).map(get_not_found).collect::<Vec<_>>()
    );
}

/// A write with a resource etag that is not a strong entity tag is rejected rather than repaired into one: a bare value,
/// and a quoted value with a character other than visible ASCII between its quotes.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_batch_resource_etag_that_is_not_a_strong_entity_tag_is_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values("e1", "\"e 1\"")] etag: &str,
) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(storage_service);

    let status = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![update_entry(
                ResourceLocation::content_at_resource_address(&uri, etag),
                "key",
            )],
        })
        .await
        .expect_err("update metadata batch succeeded");

    assert_eq!(
        get_code_and_message(&status, interface),
        rejection(interface, "resource etag is not a valid strong entity tag")
    );
}

/// A resource etag that is a strong entity tag of at most 1024 bytes, quotes included, with only visible ASCII
/// characters other than the quote between its quotes, is taken as received.
#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_update_batch_strong_entity_tags_are_taken_as_received(
    storage_service: &StorageService,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(storage_service);
    let valid = [
        "\"\"".to_owned(),
        "\"!#$%&'()*+,-./09:;<=>?@AZ_az~\"".to_owned(),
        format!("\"{}\"", "e".repeat(1022)),
    ];

    let update_response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry_with_value(
                    ResourceLocation::content_at_resource_address(&uri, &valid[0]),
                    "key",
                    "value-0",
                ),
                update_entry_with_value(
                    ResourceLocation::content_at_resource_address(&uri, &valid[1]),
                    "key",
                    "value-1",
                ),
                update_entry_with_value(
                    ResourceLocation::content_at_resource_address(&uri, &valid[2]),
                    "key",
                    "value-2",
                ),
            ],
        })
        .await
        .expect("update metadata batch failed");

    assert_eq!(
        get_metadata_values(
            &client,
            [
                ResourceLocation::content_at_resource_address(&uri, &valid[0]),
                ResourceLocation::content_at_resource_address(&uri, &valid[1]),
                ResourceLocation::content_at_resource_address(&uri, &valid[2]),
            ]
        )
        .await,
        [
            get_success(0, "value-0", update_success_etag(&update_response.results[0])),
            get_success(1, "value-1", update_success_etag(&update_response.results[1])),
            get_success(2, "value-2", update_success_etag(&update_response.results[2])),
        ]
    );
}

/// A resource etag with the characters that a URI query cannot hold is a valid strong entity tag, and a value written
/// through the content at a resource address with it is read back through that location.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_batch_resource_etag_with_characters_outside_the_uri_query_is_written(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = ResourceLocation::content_at_resource_address(random_uri(storage_service), "\"{}|\\^`[]\"");

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![update_entry(location.clone(), "key")],
        })
        .await
        .expect("update metadata batch failed");

    assert_eq!(
        get_metadata_values(&client, [location]).await,
        [get_success(0, "value", update_success_etag(&response.results[0]))]
    );
}

/// A value written through the content at a resource address is read through the v1beta resource identity of that
/// content. The identity of the content at a versioned resource address carries the version ID in either order with
/// the etag. The `download` query parameter is ignored, whether the address or the identity carries it.
#[rstest]
#[case::quoted("", "\"0x8DE9FEA52884898\"", "?etag=%220x8DE9FEA52884898%22")]
#[case::reserved_characters("", "\"a&b+c\"", "?etag=%22a%26b%2Bc%22")]
#[case::version_id_before_the_etag("?version-id=v1", "\"e1\"", "?version-id=v1&etag=%22e1%22")]
#[case::version_id_after_the_etag("?version-id=v1", "\"e1\"", "?etag=%22e1%22&version-id=v1")]
#[case::download_in_the_address("?download", "\"e1\"", "?etag=%22e1%22")]
#[case::download_in_the_identity("", "\"e1\"", "?download&etag=%22e1%22")]
#[test_log::test(tokio::test)]
async fn test_content_at_resource_address_is_read_through_the_v1beta_identity(
    storage_service: &StorageService,
    #[case] suffix: &str,
    #[case] etag: &str,
    #[case] identity_suffix: &str,
) {
    use v1beta::get_metadata_batch_response_entry::Outcome;

    let v1beta_client = storage_service.metadata_v1beta_client(Interface::Grpc).await;
    let v1beta2_client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);
    let written_etag = set_metadata(
        &v1beta2_client,
        ResourceLocation::content_at_resource_address(format!("{uri}{suffix}"), etag),
        "key",
        string_value("value"),
    )
    .await;

    let response = v1beta_client
        .get_metadata_batch_sorted(v1beta::GetMetadataBatchRequest {
            requests: vec![v1beta::GetMetadataBatchRequestEntry {
                resource_location: Some(v1beta::ResourceLocation::resource_identity(format!(
                    "{uri}{identity_suffix}"
                ))),
                user_metadata_key: "key".into(),
                namespace: None,
            }],
        })
        .await
        .expect("get metadata batch failed");

    assert_matches!(
        &response.results[0].outcome,
        Some(Outcome::Success(entry)) if entry.value == Some(string_value("value")) && entry.etag == written_etag
    );
}

/// A resource address that ends in a slash, literal or percent-encoded, stays a resource address with or without a
/// resource etag: a write through it leaves the value of the folder address of its path.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_resource_address_with_trailing_slash_is_kept_as_a_resource_address(
    storage_service: &StorageService,
    #[values(Kind::ResourceAddress, Kind::ResourceAddressWithEtag)] kind: Kind,
    #[values("/", "%2F")] slash: &str,
) {
    let client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);
    let location = kind.location(&format!("{uri}{slash}"));
    let folder = ResourceLocation::folder_address(&uri);
    let folder_etag = set_metadata(&client, folder.clone(), "key", string_value("folder")).await;

    let address_etag = set_metadata(&client, location.clone(), "key", string_value("address")).await;

    assert_eq!(
        get_metadata_values(&client, [location, folder]).await,
        [
            get_success(0, "address", address_etag),
            get_success(1, "folder", folder_etag)
        ]
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_set_get_metadata(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag,
        Kind::FolderAddress
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = kind.random_location(storage_service);
    let etag_a = set_metadata(&client, location.clone(), "key-a", string_value("value-a")).await;
    let etag_b = set_metadata(&client, location.clone(), "key-b", string_value("value-b")).await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![get_entry(location.clone(), "key-a"), get_entry(location, "key-b")],
        })
        .await
        .expect("get metadata batch failed");

    assert_eq!(
        response.results,
        [get_success(0, "value-a", etag_a), get_success(1, "value-b", etag_b)]
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_metadata_returns_all_entries(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag,
        Kind::FolderAddress
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::QueryMetadataRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = kind.random_location(storage_service);
    let etag_a = set_metadata(&client, location.clone(), "key-a", string_value("value-a")).await;
    let etag_b = set_metadata(&client, location.clone(), "key-b", string_value("value-b")).await;

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(location),
            namespace: None,
        })
        .await
        .expect("query metadata failed");

    assert_eq!(
        response.results,
        [
            query_entry("key-a", "value-a", etag_a),
            query_entry("key-b", "value-b", etag_b)
        ]
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_get_nonexistent_metadata_returns_not_found(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag,
        Kind::FolderAddress
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = kind.random_location(storage_service);

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![get_entry(location, "key")],
        })
        .await
        .expect("get metadata batch failed");

    assert_eq!(response.results, [get_not_found(0)]);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_get_metadata_after_set_retrieves_the_latest_value(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag,
        Kind::FolderAddress
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = kind.random_location(storage_service);
    set_metadata(&client, location.clone(), "key", string_value("value-1")).await;
    let etag = set_metadata(&client, location.clone(), "key", string_value("value-2")).await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![get_entry(location, "key")],
        })
        .await
        .expect("get metadata batch failed");

    assert_eq!(response.results, [get_success(0, "value-2", etag)]);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_set_metadata_conditionally(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag,
        Kind::FolderAddress
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = kind.random_location(storage_service);
    set_metadata(&client, location.clone(), "key", string_value("value-1")).await;
    let etag = set_metadata(&client, location.clone(), "key", string_value("value-2")).await;

    let update_response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![update_entry_with(location.clone(), "key", "value-3", Some(etag))],
        })
        .await
        .expect("update metadata batch failed");

    let etag = update_success_etag(&update_response.results[0]);
    assert_eq!(
        get_metadata_values(&client, [location]).await,
        [get_success(0, "value-3", etag)]
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_set_metadata_conditionally_with_outdated_etag_returns_failed_precondition(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag,
        Kind::FolderAddress
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = kind.random_location(storage_service);
    let outdated_etag = set_metadata(&client, location.clone(), "key", string_value("value-1")).await;
    let etag = set_metadata(&client, location.clone(), "key", string_value("value-2")).await;

    let update_response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![update_entry_with(
                location.clone(),
                "key",
                "value-3",
                Some(outdated_etag),
            )],
        })
        .await
        .expect("update metadata batch failed");

    assert_eq!(update_response.results, [update_failed_precondition(0)]);
    assert_eq!(
        get_metadata_values(&client, [location]).await,
        [get_success(0, "value-2", etag)]
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_metadata(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag,
        Kind::FolderAddress
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::DeleteMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = kind.random_location(storage_service);
    set_metadata(&client, location.clone(), "key", string_value("value")).await;

    let delete_response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![delete_entry(location.clone(), "key", None)],
        })
        .await
        .expect("delete metadata batch failed");

    assert_eq!(delete_response.results, [delete_success(0)]);
    assert_eq!(get_metadata_values(&client, [location]).await, [get_not_found(0)]);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_nonexistent_metadata_succeeds(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag,
        Kind::FolderAddress
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::DeleteMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = kind.random_location(storage_service);

    let response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![delete_entry(location, "key", None)],
        })
        .await
        .expect("delete metadata batch failed");

    assert_eq!(response.results, [delete_success(0)]);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_conditionally(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag,
        Kind::FolderAddress
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::DeleteMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = kind.random_location(storage_service);
    let etag = set_metadata(&client, location.clone(), "key", string_value("value")).await;

    let delete_response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![delete_entry(location.clone(), "key", Some(etag))],
        })
        .await
        .expect("delete metadata batch failed");

    assert_eq!(delete_response.results, [delete_success(0)]);
    assert_eq!(get_metadata_values(&client, [location]).await, [get_not_found(0)]);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_conditionally_with_outdated_etag_returns_failed_precondition(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag,
        Kind::FolderAddress
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::DeleteMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = kind.random_location(storage_service);
    let outdated_etag = set_metadata(&client, location.clone(), "key", string_value("value-1")).await;
    let etag = set_metadata(&client, location.clone(), "key", string_value("value-2")).await;

    let delete_response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![delete_entry(location.clone(), "key", Some(outdated_etag))],
        })
        .await
        .expect("delete metadata batch failed");

    assert_eq!(delete_response.results, [delete_failed_precondition(0)]);
    assert_eq!(
        get_metadata_values(&client, [location]).await,
        [get_success(0, "value-2", etag)]
    );
}

#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_update_batch_all_success(storage_service: &StorageService, #[case] interface: Interface) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let locations = ALL_KINDS.map(|kind| kind.random_location(storage_service));

    let update_response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry_with(locations[0].clone(), "key", "value-0", None),
                update_entry_with(locations[1].clone(), "key", "value-1", None),
                update_entry_with(locations[2].clone(), "key", "value-2", None),
                update_entry_with(locations[3].clone(), "key", "value-3", None),
                update_entry_with(locations[4].clone(), "key", "value-4", None),
            ],
        })
        .await
        .expect("update metadata batch failed");

    assert_eq!(
        get_metadata_values(&client, locations).await,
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
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_update_batch_all_error(storage_service: &StorageService, #[case] interface: Interface) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let locations = ALL_KINDS.map(|kind| kind.random_location(storage_service));

    let update_response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: locations
                .clone()
                .map(|location| update_entry_with(location, "key", "value", Some("does-not-match".into())))
                .into(),
        })
        .await
        .expect("update metadata batch failed");

    assert_eq!(
        update_response.results,
        [
            update_failed_precondition(0),
            update_failed_precondition(1),
            update_failed_precondition(2),
            update_failed_precondition(3),
            update_failed_precondition(4),
        ]
    );
    assert_eq!(
        get_metadata_values(&client, locations).await,
        [
            get_not_found(0),
            get_not_found(1),
            get_not_found(2),
            get_not_found(3),
            get_not_found(4)
        ]
    );
}

#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_update_batch_mixed(storage_service: &StorageService, #[case] interface: Interface) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let locations = ALL_KINDS.map(|kind| kind.random_location(storage_service));

    let update_response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry_with(locations[0].clone(), "key", "value-0", None),
                update_entry_with(locations[1].clone(), "key", "value-1", Some("does-not-match".into())),
                update_entry_with(locations[2].clone(), "key", "value-2", None),
                update_entry_with(locations[3].clone(), "key", "value-3", Some("does-not-match".into())),
                update_entry_with(locations[4].clone(), "key", "value-4", None),
            ],
        })
        .await
        .expect("update metadata batch failed");

    assert_eq!(update_response.results[1], update_failed_precondition(1));
    assert_eq!(update_response.results[3], update_failed_precondition(3));
    assert_eq!(
        get_metadata_values(&client, locations).await,
        [
            get_success(0, "value-0", update_success_etag(&update_response.results[0])),
            get_not_found(1),
            get_success(2, "value-2", update_success_etag(&update_response.results[2])),
            get_not_found(3),
            get_success(4, "value-4", update_success_etag(&update_response.results[4])),
        ]
    );
}

#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_partial_success(storage_service: &StorageService, #[case] interface: Interface) {
    use crate::common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let locations = ALL_KINDS.map(|kind| kind.random_location(storage_service));
    let etag_0 = set_metadata(&client, locations[0].clone(), "key", string_value("value-0")).await;
    let etag_2 = set_metadata(&client, locations[2].clone(), "key", string_value("value-2")).await;
    let etag_4 = set_metadata(&client, locations[4].clone(), "key", string_value("value-4")).await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                get_entry(locations[0].clone(), "key"),
                get_entry(locations[0].clone(), "absent"),
                get_entry(locations[1].clone(), "key"),
                get_entry(locations[2].clone(), "key"),
                get_entry(locations[3].clone(), "key"),
                get_entry(locations[4].clone(), "key"),
            ],
        })
        .await
        .expect("get metadata batch failed");

    assert_eq!(
        response.results,
        [
            get_success(0, "value-0", etag_0),
            get_not_found(1),
            get_not_found(2),
            get_success(3, "value-2", etag_2),
            get_not_found(4),
            get_success(5, "value-4", etag_4),
        ]
    );
}

#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_update_metadata_batch_duplicate_entries_are_rejected(
    storage_service: &StorageService,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(storage_service);
    let other_uri = random_uri(storage_service);

    let update_response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry_with(
                    ResourceLocation::content_at_resource_address(&uri, "\"e1\""),
                    "key",
                    "value-0",
                    None,
                ),
                update_entry_with(ResourceLocation::resource_address(&other_uri), "key", "value-1", None),
                update_entry_with(
                    ResourceLocation::content_at_resource_address(&uri, "\"e1\""),
                    "key",
                    "value-2",
                    None,
                ),
                update_entry_with(ResourceLocation::resource_address(&uri), "key", "value-3", None),
                update_entry_with(
                    ResourceLocation::content_at_resource_address(format!("{uri}?download=1"), "\"e2\""),
                    "key",
                    "value-4",
                    None,
                ),
                update_entry_with(
                    ResourceLocation::content_at_resource_address(&uri, "\"e2\""),
                    "key",
                    "value-5",
                    None,
                ),
            ],
        })
        .await
        .expect("update metadata batch failed");

    assert_eq!(update_response.results[0], update_duplicate(0));
    assert_eq!(update_response.results[2], update_duplicate(2));
    assert_eq!(update_response.results[4], update_duplicate(4));
    assert_eq!(update_response.results[5], update_duplicate(5));
    assert_eq!(
        get_metadata_values(
            &client,
            [
                ResourceLocation::content_at_resource_address(&uri, "\"e1\""),
                ResourceLocation::resource_address(&other_uri),
                ResourceLocation::resource_address(&uri),
                ResourceLocation::content_at_resource_address(&uri, "\"e2\"")
            ]
        )
        .await,
        [
            get_not_found(0),
            get_success(1, "value-1", update_success_etag(&update_response.results[1])),
            get_success(2, "value-3", update_success_etag(&update_response.results[3])),
            get_not_found(3),
        ]
    );
}

#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_batch_duplicate_entries_are_rejected(
    storage_service: &StorageService,
    #[case] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::DeleteMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(storage_service);
    let by_etag = set_metadata(
        &client,
        ResourceLocation::content_at_resource_address(&uri, "\"e1\""),
        "key",
        string_value("value-0"),
    )
    .await;
    set_metadata(
        &client,
        ResourceLocation::resource_address(&uri),
        "key",
        string_value("value-1"),
    )
    .await;

    let delete_response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                delete_entry(
                    ResourceLocation::content_at_resource_address(&uri, "\"e1\""),
                    "key",
                    None,
                ),
                delete_entry(ResourceLocation::resource_address(&uri), "key", None),
                delete_entry(
                    ResourceLocation::content_at_resource_address(&uri, "\"e1\""),
                    "key",
                    None,
                ),
            ],
        })
        .await
        .expect("delete metadata batch failed");

    assert_eq!(
        delete_response.results,
        [delete_duplicate(0), delete_success(1), delete_duplicate(2)]
    );
    assert_eq!(
        get_metadata_values(
            &client,
            [
                ResourceLocation::content_at_resource_address(&uri, "\"e1\""),
                ResourceLocation::resource_address(&uri)
            ]
        )
        .await,
        [get_success(0, "value-0", by_etag), get_not_found(1)]
    );
}

#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_batch_mixed(storage_service: &StorageService, #[case] interface: Interface) {
    use crate::common::clients::metadata::types::v1beta2::DeleteMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let locations = ALL_KINDS.map(|kind| kind.random_location(storage_service));
    let etag_0 = set_metadata(&client, locations[0].clone(), "key", string_value("value-0")).await;
    let etag_1 = set_metadata(&client, locations[1].clone(), "key", string_value("value-1")).await;
    set_metadata(&client, locations[2].clone(), "key", string_value("value-2")).await;
    let etag_3 = set_metadata(&client, locations[3].clone(), "key", string_value("value-3")).await;
    set_metadata(&client, locations[4].clone(), "key", string_value("value-4")).await;

    let delete_response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                delete_entry(locations[0].clone(), "key", Some(etag_0)),
                delete_entry(locations[1].clone(), "key", Some("does-not-match".into())),
                delete_entry(locations[2].clone(), "key", None),
                delete_entry(locations[3].clone(), "key", Some("does-not-match".into())),
                delete_entry(locations[4].clone(), "key", None),
            ],
        })
        .await
        .expect("delete metadata batch failed");

    assert_eq!(
        delete_response.results,
        [
            delete_success(0),
            delete_failed_precondition(1),
            delete_success(2),
            delete_failed_precondition(3),
            delete_success(4),
        ]
    );
    assert_eq!(
        get_metadata_values(&client, locations).await,
        [
            get_not_found(0),
            get_success(1, "value-1", etag_1),
            get_not_found(2),
            get_success(3, "value-3", etag_3),
            get_not_found(4),
        ]
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_get_metadata_respects_namespace(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag,
        Kind::FolderAddress
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::{
        GetMetadataBatchRequestEntry, UpdateMetadataBatchRequest, UpdateMetadataBatchRequestEntry,
    };

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = kind.random_location(storage_service);

    let update_response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry_with(location.clone(), "duplicate", "value-0", None),
                UpdateMetadataBatchRequestEntry {
                    namespace: Some("default".into()),
                    ..update_entry_with(location.clone(), "duplicate", "value-1", None)
                },
                update_entry_with(location.clone(), "key", "value-2", None),
                UpdateMetadataBatchRequestEntry {
                    namespace: Some("custom".into()),
                    ..update_entry_with(location.clone(), "key", "value-3", None)
                },
            ],
        })
        .await
        .expect("update metadata batch failed");

    assert_eq!(update_response.results[0], update_duplicate(0));
    assert_eq!(update_response.results[1], update_duplicate(1));
    assert_eq!(
        get_metadata_entries(
            &client,
            vec![
                get_entry(location.clone(), "duplicate"),
                get_entry(location.clone(), "key"),
                GetMetadataBatchRequestEntry {
                    namespace: Some("default".into()),
                    ..get_entry(location.clone(), "key")
                },
                GetMetadataBatchRequestEntry {
                    namespace: Some("custom".into()),
                    ..get_entry(location, "key")
                },
            ]
        )
        .await,
        [
            get_not_found(0),
            get_success(1, "value-2", update_success_etag(&update_response.results[2])),
            get_success(2, "value-2", update_success_etag(&update_response.results[2])),
            get_success(3, "value-3", update_success_etag(&update_response.results[3])),
        ]
    );
}

#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_query_metadata_respects_namespace(storage_service: &StorageService, #[case] interface: Interface) {
    use crate::common::clients::metadata::types::v1beta2::{QueryMetadataRequest, UpdateMetadataBatchRequestEntry};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = Kind::ResourceAddressWithEtag.random_location(storage_service);
    let default_etag = set_metadata(&client, location.clone(), "key", string_value("value-default")).await;
    let custom_etag = set_metadata_entry(
        &client,
        UpdateMetadataBatchRequestEntry {
            namespace: Some("custom".into()),
            ..update_entry_with(location.clone(), "key", "value-custom", None)
        },
    )
    .await;

    let without_namespace = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(location.clone()),
            namespace: None,
        })
        .await
        .expect("query metadata failed");
    let default_namespace = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(location.clone()),
            namespace: Some("default".into()),
        })
        .await
        .expect("query metadata failed");
    let custom_namespace = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(location),
            namespace: Some("custom".into()),
        })
        .await
        .expect("query metadata failed");

    assert_eq!(
        without_namespace.results,
        [query_entry("key", "value-default", default_etag.clone())]
    );
    assert_eq!(
        default_namespace.results,
        [query_entry("key", "value-default", default_etag)]
    );
    assert_eq!(
        custom_namespace.results,
        [query_entry("key", "value-custom", custom_etag)]
    );
}

#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_respects_namespace(storage_service: &StorageService, #[case] interface: Interface) {
    use crate::common::clients::metadata::types::v1beta2::{
        DeleteMetadataBatchRequest, DeleteMetadataBatchRequestEntry, GetMetadataBatchRequestEntry,
        UpdateMetadataBatchRequestEntry,
    };

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = Kind::ResourceAddressWithEtag.random_location(storage_service);
    let default_etag = set_metadata(&client, location.clone(), "key", string_value("value-default")).await;
    set_metadata_entry(
        &client,
        UpdateMetadataBatchRequestEntry {
            namespace: Some("custom".into()),
            ..update_entry_with(location.clone(), "key", "value-custom", None)
        },
    )
    .await;

    let delete_response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![DeleteMetadataBatchRequestEntry {
                namespace: Some("custom".into()),
                ..delete_entry(location.clone(), "key", None)
            }],
        })
        .await
        .expect("delete metadata batch failed");

    assert_eq!(delete_response.results, [delete_success(0)]);
    assert_eq!(
        get_metadata_entries(
            &client,
            vec![
                get_entry(location.clone(), "key"),
                GetMetadataBatchRequestEntry {
                    namespace: Some("custom".into()),
                    ..get_entry(location, "key")
                },
            ]
        )
        .await,
        [get_success(0, "value-default", default_etag), get_not_found(1)]
    );
}

#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_update_metadata_batch_too_large_value_is_rejected(#[case] interface: Interface) {
    use serde_json::json;

    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    const MAX_METADATA_VALUE_SIZE: usize = 32;

    let postgres_env = common::env::get_env().unwrap_postgres();
    let s3_env = common::env::get_env().unwrap_s3();
    let service = StorageService::start_with_config(json!({
        "storage": {
            "s3": {
                "endpoints": {
                    format!("http://{}:{}/{}", s3_env.host, s3_env.port, s3_env.bucket): {
                        "credentials": {
                            "access_key": {
                                "access_key_id": &s3_env.access_key_id,
                                "secret_access_key": &s3_env.secret_access_key,
                            },
                        },
                        "endpoint_url": s3_env.endpoint_url(),
                        "addressing_style": "path",
                        "metadata_backend": "default",
                    },
                },
            },
        },
        "metadata": {
            "default": {
                "postgres": {
                    "host": &postgres_env.host,
                    "port": postgres_env.port,
                    "credentials": {
                        "password": {
                            "user": &postgres_env.user,
                            "password": &postgres_env.password,
                        },
                    },
                    "dbname": &postgres_env.dbname,
                    "connection_pool_size": 1,
                    "max_metadata_value_size": format!("{MAX_METADATA_VALUE_SIZE}B"),
                },
            },
        },
        "rest": {
            "addr": "0.0.0.0",
            "port": 0,
        },
        "grpc": {
            "addr": "0.0.0.0",
            "port": 0,
        },
    }));
    let client = service.metadata_v1beta2_client(interface).await;
    let location = Kind::ResourceAddressWithEtag.location(&s3_env.resource_url(get_random_path()));
    let long_value = "x".repeat(MAX_METADATA_VALUE_SIZE + 1);

    let update_response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry_with(location.clone(), "short", "short value", None),
                update_entry_with(location.clone(), "long", &long_value, None),
            ],
        })
        .await
        .expect("update metadata batch failed");

    assert_eq!(
        update_response.results[1],
        invalid_argument(
            1,
            &format!(
                "metadata value is too large (actual {}, limit {MAX_METADATA_VALUE_SIZE})",
                MAX_METADATA_VALUE_SIZE + 3
            )
        )
    );
    assert_eq!(
        get_metadata_entries(
            &client,
            vec![get_entry(location.clone(), "short"), get_entry(location, "long")]
        )
        .await,
        [
            get_success(0, "short value", update_success_etag(&update_response.results[0])),
            get_not_found(1),
        ]
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_unsupported_uri_is_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag,
        Kind::FolderAddress
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::{
        get_metadata_batch_response_entry, GetMetadataBatchRequest,
    };

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = kind.location("https://myhost.mydomain/object");

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![get_entry(location, "key")],
        })
        .await
        .expect("get metadata batch failed");

    assert_matches!(
        &response.results[0].outcome,
        Some(get_metadata_batch_response_entry::Outcome::Error(error))
            if error.code == batch_error_entry::Code::InvalidArgument as i32
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_metadata_invalid_resource_uri_is_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag,
        Kind::FolderAddress
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::QueryMetadataRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let location = kind.location("not a uri");

    let status = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(location),
            namespace: None,
        })
        .await
        .expect_err("query metadata succeeded");

    assert_eq!(status.code(), Code::InvalidArgument);
}

#[rstest]
#[case::percent_encoded_path("/su%66fix", "/suffix")]
#[case::percent_encoded_slash("/sub%2Ffolder", "/sub/folder")]
#[case::lowercase_hex_digits("/k%3fe%3Fy", "/k%3Fe%3fy")]
#[case::plus_is_not_a_space("/a+b", "/a%2Bb")]
#[test_log::test(tokio::test)]
async fn test_metadata_uses_consistent_path_encoding(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag,
        Kind::FolderAddress
    )]
    kind: Kind,
    #[case] written_suffix: &str,
    #[case] read_suffix: &str,
) {
    use crate::common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(storage_service);
    let etag = set_metadata(
        &client,
        kind.location(&format!("{uri}{written_suffix}")),
        "key",
        string_value("value"),
    )
    .await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![get_entry(kind.location(&format!("{uri}{read_suffix}")), "key")],
        })
        .await
        .expect("get metadata batch failed");

    assert_eq!(response.results, [get_success(0, "value", etag)]);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_metadata_ignores_scheme_and_host_casing(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag,
        Kind::FolderAddress
    )]
    kind: Kind,
) {
    use crate::common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(storage_service);
    let (scheme, rest) = uri.split_once("://").expect("scheme is missing");
    let (host, path) = rest.split_once('/').expect("path is missing");
    let uppercase = format!("{}://{}/{path}", scheme.to_uppercase(), host.to_uppercase());
    let etag = set_metadata(&client, kind.location(&uri), "key", string_value("value")).await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![get_entry(kind.location(&uppercase), "key")],
        })
        .await
        .expect("get metadata batch failed");

    assert_eq!(response.results, [get_success(0, "value", etag)]);
}

/// A folder address names the same folder with or without its trailing slash, literal or percent-encoded, and
/// whatever its query.
#[rstest]
#[case::trailing_slash("", "/")]
#[case::no_trailing_slash("/", "")]
#[case::encoded_trailing_slash("", "%2F")]
#[case::no_encoded_trailing_slash("%2f", "")]
#[case::query("", "?a=b")]
#[case::no_query("?a=b", "")]
#[case::trailing_slash_and_query("", "/?a=b&c=d")]
#[case::other_query("/?etag=%22e1%22", "?version-id=v1")]
#[test_log::test(tokio::test)]
async fn test_folder_address_is_the_same_with_or_without_trailing_slash_and_query(
    storage_service: &StorageService,
    #[case] written_suffix: &str,
    #[case] read_suffix: &str,
) {
    use crate::common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);
    let etag = set_metadata(
        &client,
        ResourceLocation::folder_address(format!("{uri}{written_suffix}")),
        "key",
        string_value("value"),
    )
    .await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![get_entry(
                ResourceLocation::folder_address(format!("{uri}{read_suffix}")),
                "key",
            )],
        })
        .await
        .expect("get metadata batch failed");

    assert_eq!(response.results, [get_success(0, "value", etag)]);
}

/// The resource address of a path, the content at it, the versioned resource address, the content at that and the
/// folder address of the path are five keyspaces: a write through one of them leaves the values of the other four.
#[rstest]
#[case::resource_address(
    Kind::ResourceAddress,
    [Kind::ResourceAddressWithEtag, Kind::VersionedResourceAddress, Kind::VersionedResourceAddressWithEtag, Kind::FolderAddress]
)]
#[case::resource_address_with_etag(
    Kind::ResourceAddressWithEtag,
    [Kind::ResourceAddress, Kind::VersionedResourceAddress, Kind::VersionedResourceAddressWithEtag, Kind::FolderAddress]
)]
#[case::versioned_resource_address(
    Kind::VersionedResourceAddress,
    [Kind::ResourceAddress, Kind::ResourceAddressWithEtag, Kind::VersionedResourceAddressWithEtag, Kind::FolderAddress]
)]
#[case::versioned_resource_address_with_etag(
    Kind::VersionedResourceAddressWithEtag,
    [Kind::ResourceAddress, Kind::ResourceAddressWithEtag, Kind::VersionedResourceAddress, Kind::FolderAddress]
)]
#[case::folder_address(
    Kind::FolderAddress,
    [Kind::ResourceAddress, Kind::ResourceAddressWithEtag, Kind::VersionedResourceAddress, Kind::VersionedResourceAddressWithEtag]
)]
#[test_log::test(tokio::test)]
async fn test_locations_of_a_path_keep_metadata_apart(
    storage_service: &StorageService,
    #[case] write_kind: Kind,
    #[case] read_kinds: [Kind; 4],
) {
    let client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);
    let other_etags = [
        set_metadata(&client, read_kinds[0].location(&uri), "key", string_value("other")).await,
        set_metadata(&client, read_kinds[1].location(&uri), "key", string_value("other")).await,
        set_metadata(&client, read_kinds[2].location(&uri), "key", string_value("other")).await,
        set_metadata(&client, read_kinds[3].location(&uri), "key", string_value("other")).await,
    ];

    let written_etag = set_metadata(&client, write_kind.location(&uri), "key", string_value("written")).await;

    assert_eq!(
        get_metadata_values(&client, [write_kind.location(&uri)]).await,
        [get_success(0, "written", written_etag)]
    );
    assert_eq!(
        get_metadata_values(&client, read_kinds.map(|kind| kind.location(&uri))).await,
        [
            get_success(0, "other", other_etags[0].clone()),
            get_success(1, "other", other_etags[1].clone()),
            get_success(2, "other", other_etags[2].clone()),
            get_success(3, "other", other_etags[3].clone()),
        ]
    );
}

/// A query parameter other than the version ID of a resource address is ignored, whatever the location kind: the S3
/// `versionId` parameter and the `resource-etag` parameter, which names no resource etag, alike.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_unknown_query_parameters_of_resource_addresses_are_ignored(
    storage_service: &StorageService,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag
    )]
    kind: Kind,
    #[values("versionId=v0", "resource-etag=%22e0%22")] parameter: &str,
) {
    let client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);
    let instance = Instance {
        address: uri.clone(),
        version: format!("{uri}?version-id=v1"),
        content_etag: "\"e1\"".to_owned(),
    };
    let with_parameter = Instance {
        address: format!("{uri}?{parameter}"),
        version: format!("{uri}?version-id=v1&{parameter}"),
        content_etag: "\"e1\"".to_owned(),
    };

    let etag = set_metadata(&client, kind.location_of(&with_parameter), "key", string_value("value")).await;

    assert_eq!(
        get_metadata_values(&client, [kind.location_of(&instance)]).await,
        [get_success(0, "value", etag)]
    );
}

/// A batch with an entry without a resource location is rejected as a whole, without writing its other entries.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_batch_missing_resource_location_is_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(None, Some(ResourceLocation { location: None }))] resource_location: Option<ResourceLocation>,
) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(storage_service);

    let status = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry(ResourceLocation::resource_address(&uri), "key"),
                UpdateMetadataBatchRequestEntry {
                    resource_location,
                    ..update_entry(ResourceLocation::resource_address(&uri), "key")
                },
            ],
        })
        .await
        .expect_err("update metadata batch succeeded");

    assert_eq!(status.code(), Code::InvalidArgument);
    assert_eq!(read_resource_and_content_values(&client, &uri).await, [None, None]);
}

/// The user metadata value of an update can only be missing over gRPC, where it is an optional message.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_batch_missing_user_metadata_is_rejected(storage_service: &StorageService) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);

    let status = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry(ResourceLocation::resource_address(&uri), "key"),
                UpdateMetadataBatchRequestEntry {
                    user_metadata: None,
                    ..update_entry(ResourceLocation::content_at_resource_address(&uri, "\"e1\""), "key")
                },
            ],
        })
        .await
        .expect_err("update metadata batch succeeded");

    assert_eq!(status.code(), Code::InvalidArgument);
    assert_eq!(read_resource_and_content_values(&client, &uri).await, [None, None]);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_missing_resource_location_is_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(None, Some(ResourceLocation { location: None }))] resource_location: Option<ResourceLocation>,
) {
    use crate::common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(storage_service);

    let status = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                get_entry(ResourceLocation::resource_address(&uri), "key"),
                GetMetadataBatchRequestEntry {
                    resource_location,
                    ..get_entry(ResourceLocation::resource_address(&uri), "key")
                },
            ],
        })
        .await
        .expect_err("get metadata batch succeeded");

    assert_eq!(status.code(), Code::InvalidArgument);
}

/// A batch with an entry without a resource location is rejected as a whole, without deleting its other entries.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_batch_missing_resource_location_is_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(None, Some(ResourceLocation { location: None }))] resource_location: Option<ResourceLocation>,
) {
    use crate::common::clients::metadata::types::v1beta2::DeleteMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let uri = random_uri(storage_service);
    set_metadata(
        &client,
        ResourceLocation::resource_address(&uri),
        "key",
        string_value("value"),
    )
    .await;

    let status = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                delete_entry(ResourceLocation::resource_address(&uri), "key", None),
                DeleteMetadataBatchRequestEntry {
                    resource_location,
                    ..delete_entry(ResourceLocation::resource_address(&uri), "key", None)
                },
            ],
        })
        .await
        .expect_err("delete metadata batch succeeded");

    assert_eq!(status.code(), Code::InvalidArgument);
    assert_eq!(
        read_resource_and_content_values(&client, &uri).await,
        [Some(string_value("value")), None]
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_metadata_missing_resource_location_is_rejected(
    storage_service: &StorageService,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(None, Some(ResourceLocation { location: None }))] resource_location: Option<ResourceLocation>,
) {
    use crate::common::clients::metadata::types::v1beta2::QueryMetadataRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;

    let status = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location,
            namespace: None,
        })
        .await
        .expect_err("query metadata succeeded");

    assert_eq!(status.code(), Code::InvalidArgument);
}

/// A resource address that ends in a slash is a resource address of its own, apart from the address without the
/// slash.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_batch_resource_address_with_trailing_slash_is_accepted(
    storage_service: &StorageService,
    #[values(
        Kind::ResourceAddress,
        Kind::ResourceAddressWithEtag,
        Kind::VersionedResourceAddress,
        Kind::VersionedResourceAddressWithEtag
    )]
    kind: Kind,
    #[values("/", "%2F")] slash: &str,
) {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);
    let slashed_uri = format!("{uri}{slash}");

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry_with_value(kind.location(&uri), "key", "plain"),
                update_entry_with_value(kind.location(&slashed_uri), "key", "slashed"),
            ],
        })
        .await
        .expect("update metadata batch failed");

    assert_eq!(
        get_metadata_values(&client, [kind.location(&uri), kind.location(&slashed_uri)]).await,
        [
            get_success(0, "plain", update_success_etag(&response.results[0])),
            get_success(1, "slashed", update_success_etag(&response.results[1])),
        ]
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_metadata_resource_address_with_trailing_slash_is_accepted(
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
    let uri = format!("{}/", random_uri(storage_service));
    let etag = set_metadata(&client, kind.location(&uri), "key", string_value("value")).await;

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(kind.location(&uri)),
            namespace: None,
        })
        .await
        .expect("query metadata failed");

    assert_eq!(response.results, [query_entry("key", "value", etag)]);
}

/// A resource address that does not end in a slash keys the same metadata through the Metadata API v1beta and
/// v1beta2: a write through v1beta is read through v1beta2.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_resource_address_reads_metadata_written_through_the_v1beta_resource_address(
    storage_service: &StorageService,
) {
    let v1beta_client = storage_service.metadata_v1beta_client(Interface::Grpc).await;
    let v1beta2_client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);

    let etag = v1beta_client
        .set_metadata_value(
            v1beta::ResourceLocation::resource_address(&uri),
            "key",
            string_value("value"),
        )
        .await
        .expect("set metadata through v1beta failed");

    assert_eq!(
        get_metadata_values(&v1beta2_client, [ResourceLocation::resource_address(&uri)]).await,
        [get_success(0, "value", etag)]
    );
}

/// A resource address that does not end in a slash keys the same metadata through the Metadata API v1beta and
/// v1beta2: a write through v1beta2 is read through v1beta.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_v1beta_resource_address_reads_metadata_written_through_the_resource_address(
    storage_service: &StorageService,
) {
    use v1beta::get_metadata_batch_response_entry::Outcome;

    let v1beta_client = storage_service.metadata_v1beta_client(Interface::Grpc).await;
    let v1beta2_client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let uri = random_uri(storage_service);

    let etag = set_metadata(
        &v1beta2_client,
        ResourceLocation::resource_address(&uri),
        "key",
        string_value("value"),
    )
    .await;

    assert_matches!(
        &v1beta_client
            .get_metadata_batch_sorted(v1beta::GetMetadataBatchRequest {
                requests: vec![v1beta::GetMetadataBatchRequestEntry {
                    resource_location: Some(v1beta::ResourceLocation::resource_address(&uri)),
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

/// The addresses of an instance of a resource: its resource address, its versioned resource address, which carries a
/// version ID, and the etag of its content. The backend never looks the instance up, so the addresses are made up.
#[derive(Debug, Clone)]
struct Instance {
    address: String,
    version: String,
    content_etag: String,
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
        self.location_of(&Instance {
            address: address.to_owned(),
            version: format!("{address}?version-id=v1"),
            content_etag: "\"e1\"".to_owned(),
        })
    }

    fn location_of(self, instance: &Instance) -> ResourceLocation {
        match self {
            Self::ResourceAddress => ResourceLocation::resource_address(&instance.address),
            Self::ResourceAddressWithEtag => {
                ResourceLocation::content_at_resource_address(&instance.address, &instance.content_etag)
            },
            Self::VersionedResourceAddress => ResourceLocation::resource_address(&instance.version),
            Self::VersionedResourceAddressWithEtag => {
                ResourceLocation::content_at_resource_address(&instance.version, &instance.content_etag)
            },
            Self::FolderAddress => ResourceLocation::folder_address(&instance.address),
        }
    }

    fn random_location(self, storage_service: &StorageService) -> ResourceLocation {
        self.location(&random_uri(storage_service))
    }
}

fn random_uri(storage_service: &StorageService) -> String {
    storage_service.s3_url_builder().path(get_random_path()).to_string()
}

fn random_uris(storage_service: &StorageService, count: usize) -> Vec<String> {
    (0..count).map(|_| random_uri(storage_service)).collect()
}

fn resource_addresses(uris: &[String]) -> impl Iterator<Item = ResourceLocation> + '_ {
    uris.iter().map(ResourceLocation::resource_address)
}

/// Writes the value `value` to the key `key` of the resource address of each of `uris` in one batch.
async fn set_metadata_at(
    client: &crate::common::clients::metadata::v1beta2::Client,
    uris: &[String],
) -> UpdateMetadataBatchResponse {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: resource_addresses(uris)
                .map(|location| update_entry(location, "key"))
                .collect(),
        })
        .await
        .expect("update metadata batch failed")
}

/// Returns the get response entries that read back the value `value` of each successful entry of a write response.
fn get_successes(response: &UpdateMetadataBatchResponse) -> Vec<GetMetadataBatchResponseEntry> {
    response
        .results
        .iter()
        .map(|entry| get_success(entry.request_index, "value", update_success_etag(entry)))
        .collect()
}

/// Returns a resource address for each of `uris`, all valid, or with the last one replaced by the content at it with
/// a resource etag that is not a strong entity tag, so that the valid locations alone are one fewer.
fn over_limit_locations(uris: &[String], with_invalid_entry: bool) -> impl Iterator<Item = ResourceLocation> + '_ {
    let last = uris.len() - 1;
    uris.iter().enumerate().map(move |(index, uri)| {
        if with_invalid_entry && index == last {
            ResourceLocation::content_at_resource_address(uri, "e1")
        } else {
            ResourceLocation::resource_address(uri)
        }
    })
}

fn string_value(value: impl Into<String>) -> google::protobuf::Value {
    google::protobuf::Value {
        kind: Some(google::protobuf::value::Kind::StringValue(value.into())),
    }
}

fn get_entry(location: ResourceLocation, key: impl Into<String>) -> GetMetadataBatchRequestEntry {
    GetMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: key.into(),
        namespace: None,
    }
}

fn update_entry(location: ResourceLocation, key: impl Into<String>) -> UpdateMetadataBatchRequestEntry {
    UpdateMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: key.into(),
        user_metadata: Some(string_value("value")),
        expected_etag: None,
        namespace: None,
    }
}

fn invalid_argument(request_index: u32, message: &str) -> UpdateMetadataBatchResponseEntry {
    update_error(request_index, batch_error_entry::Code::InvalidArgument, message)
}

async fn set_metadata(
    client: &crate::common::clients::metadata::v1beta2::Client,
    location: ResourceLocation,
    key: &str,
    value: google::protobuf::Value,
) -> String {
    set_metadata_entry(
        client,
        UpdateMetadataBatchRequestEntry {
            resource_location: Some(location),
            user_metadata_key: key.into(),
            user_metadata: Some(value),
            expected_etag: None,
            namespace: None,
        },
    )
    .await
}

fn update_entry_with_value(location: ResourceLocation, key: &str, value: &str) -> UpdateMetadataBatchRequestEntry {
    UpdateMetadataBatchRequestEntry {
        user_metadata: Some(string_value(value)),
        ..update_entry(location, key)
    }
}

/// Returns the error code of each entry of an update response, `None` for a success.
fn update_error_codes(response: &UpdateMetadataBatchResponse) -> Vec<Option<i32>> {
    use crate::common::clients::metadata::types::v1beta2::update_metadata_batch_response_entry::Outcome;

    response
        .results
        .iter()
        .map(|entry| match &entry.outcome {
            Some(Outcome::Success(_)) => None,
            Some(Outcome::Error(error)) => Some(error.code),
            None => panic!("outcome is missing"),
        })
        .collect()
}

/// Returns the value of each entry of a get response, `None` for a key that is not found.
fn get_values(response: GetMetadataBatchResponse) -> Vec<Option<google::protobuf::Value>> {
    use crate::common::clients::metadata::types::v1beta2::get_metadata_batch_response_entry::Outcome;

    response
        .results
        .into_iter()
        .map(|entry| match entry.outcome {
            Some(Outcome::Success(value)) => value.value,
            Some(Outcome::Error(error)) if error.code == batch_error_entry::Code::NotFound as i32 => None,
            other => panic!("unexpected get outcome: {other:?}"),
        })
        .collect()
}

fn update_entry_with(
    location: ResourceLocation,
    key: &str,
    value: &str,
    expected_etag: Option<String>,
) -> UpdateMetadataBatchRequestEntry {
    UpdateMetadataBatchRequestEntry {
        user_metadata: Some(string_value(value)),
        expected_etag,
        ..update_entry(location, key)
    }
}

fn delete_entry(
    location: ResourceLocation,
    key: &str,
    expected_etag: Option<String>,
) -> DeleteMetadataBatchRequestEntry {
    DeleteMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: key.into(),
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

fn get_not_found(request_index: u32) -> GetMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::{get_metadata_batch_response_entry, BatchErrorEntry};

    GetMetadataBatchResponseEntry {
        request_index,
        outcome: Some(get_metadata_batch_response_entry::Outcome::Error(BatchErrorEntry {
            code: batch_error_entry::Code::NotFound as i32,
            message: "metadata key not found".into(),
        })),
    }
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

fn update_duplicate(request_index: u32) -> UpdateMetadataBatchResponseEntry {
    update_error(
        request_index,
        batch_error_entry::Code::InvalidArgument,
        "duplicate batch entry",
    )
}

fn update_success_etag(entry: &UpdateMetadataBatchResponseEntry) -> String {
    use crate::common::clients::metadata::types::v1beta2::update_metadata_batch_response_entry;

    match &entry.outcome {
        Some(update_metadata_batch_response_entry::Outcome::Success(success)) => success.etag.clone(),
        outcome => panic!("success outcome expected, got {outcome:?}"),
    }
}

fn delete_error(request_index: u32, code: batch_error_entry::Code, message: &str) -> DeleteMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::{delete_metadata_batch_response_entry, BatchErrorEntry};

    DeleteMetadataBatchResponseEntry {
        request_index,
        outcome: Some(delete_metadata_batch_response_entry::Outcome::Error(BatchErrorEntry {
            code: code as i32,
            message: message.into(),
        })),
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

fn delete_failed_precondition(request_index: u32) -> DeleteMetadataBatchResponseEntry {
    delete_error(
        request_index,
        batch_error_entry::Code::FailedPrecondition,
        "metadata was modified",
    )
}

fn delete_duplicate(request_index: u32) -> DeleteMetadataBatchResponseEntry {
    delete_error(
        request_index,
        batch_error_entry::Code::InvalidArgument,
        "duplicate batch entry",
    )
}

async fn set_metadata_entry(
    client: &crate::common::clients::metadata::v1beta2::Client,
    entry: UpdateMetadataBatchRequestEntry,
) -> String {
    use crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequest;

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest { requests: vec![entry] })
        .await
        .expect("update metadata batch failed");

    update_success_etag(&response.results[0])
}

/// Returns how many get metadata batch calls reached the metadata backend stack of any API version.
async fn get_metadata_batch_backend_calls(storage_service: &StorageService) -> u64 {
    use crate::common::metrics::UnwrapValueExt;

    storage_service
        .metrics_client()
        .scrape()
        .await
        .samples
        .iter()
        .filter(|sample| {
            sample.metric == "storage_requests_total"
                && sample.labels.get("method") == Some("batch_get_metadata")
                && sample.labels.get("storage_backend") == Some("metadata")
        })
        .map(|sample| sample.value.unwrap_value())
        .sum()
}

/// Returns the code of a status and, over gRPC, its message; a REST response carries the HTTP status alone.
fn get_code_and_message(status: &tonic::Status, interface: Interface) -> (Code, Option<String>) {
    match interface {
        Interface::Grpc => (status.code(), Some(status.message().to_owned())),
        Interface::Rest => (status.code(), None),
    }
}

/// Returns the code and the message of a request that is rejected for an invalid argument, see
/// [`get_code_and_message`].
fn rejection(interface: Interface, message: &str) -> (Code, Option<String>) {
    match interface {
        Interface::Grpc => (Code::InvalidArgument, Some(message.to_owned())),
        Interface::Rest => (Code::InvalidArgument, None),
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
                .map(|location| get_entry(location, "key"))
                .collect(),
        })
        .await
        .expect("get metadata batch failed")
        .results
}

/// Reads the entries of a get batch request.
async fn get_metadata_entries(
    client: &crate::common::clients::metadata::v1beta2::Client,
    requests: Vec<GetMetadataBatchRequestEntry>,
) -> Vec<GetMetadataBatchResponseEntry> {
    use crate::common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    client
        .get_metadata_batch_sorted(GetMetadataBatchRequest { requests })
        .await
        .expect("get metadata batch failed")
        .results
}

/// Returns the values of the key `key` of a resource address and of the content with the etag `"e1"` at it.
async fn read_resource_and_content_values(
    client: &crate::common::clients::metadata::v1beta2::Client,
    uri: &str,
) -> Vec<Option<google::protobuf::Value>> {
    use crate::common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    get_values(
        client
            .get_metadata_batch_sorted(GetMetadataBatchRequest {
                requests: vec![
                    get_entry(ResourceLocation::resource_address(uri), "key"),
                    get_entry(ResourceLocation::content_at_resource_address(uri, "\"e1\""), "key"),
                ],
            })
            .await
            .expect("get metadata batch failed"),
    )
}
