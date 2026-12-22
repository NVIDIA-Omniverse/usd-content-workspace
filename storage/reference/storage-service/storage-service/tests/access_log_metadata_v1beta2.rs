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

use reqwest::StatusCode;
use rstest::{fixture, rstest};
use serde_json::{json, Value};
use tonic::Code;

use crate::common::{random::get_random_path, service::Service, types::Interface};

mod common;

const GRPC_GET_METADATA_BATCH_ENDPOINT: &str = "/nvidia.omniverse.metadata.v1beta2.MetadataService/GetMetadataBatch";
const REST_GET_METADATA_BATCH_ENDPOINT: &str = "POST /v1beta2/metadata";

#[fixture]
fn service() -> Service {
    Service::builder()
        .enable_s3(true)
        .enable_postgres_metadata()
        .enable_access_log()
        .enable_structured_logging()
        .start()
}

/// The access log records each entry of a batch with its resource location, which it tags with its kind as the only key
/// of an object, and with the outcome of the entry.
#[rstest]
#[case::grpc(
    Interface::Grpc,
    GRPC_GET_METADATA_BATCH_ENDPOINT,
    expected_successful_grpc_get_metadata_batch_access_log
)]
#[case::rest(
    Interface::Rest,
    REST_GET_METADATA_BATCH_ENDPOINT,
    expected_successful_rest_get_metadata_batch_access_log
)]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_access_log(
    service: Service,
    #[case] interface: Interface,
    #[case] endpoint: &str,
    #[case] build_expected: impl Fn(Value, &str, usize) -> Value,
) {
    use common::clients::metadata::types::v1beta2::{
        GetMetadataBatchRequest, GetMetadataBatchRequestEntry, ResourceLocation, ResourceLocationExt,
    };

    let object_address = service.s3_url_builder().path(get_random_path()).to_string();
    let folder_address = format!("{object_address}/");
    let client = service.metadata_v1beta2_client(interface).await;
    let entries = [
        (
            ResourceLocation::resource_address(&object_address),
            &object_address,
            json!({ "resource_address": object_address }),
            "first",
        ),
        (
            ResourceLocation::content_at_resource_address(&object_address, "\"e1\""),
            &object_address,
            json!({ "content_at_resource_address": { "resource_address": object_address, "resource_etag": "\"e1\"" } }),
            "second",
        ),
        (
            ResourceLocation::folder_address(&folder_address),
            &folder_address,
            json!({ "folder_address": folder_address }),
            "third",
        ),
    ];
    let mut etags = Vec::new();
    for (location, _, _, key) in &entries {
        etags.push(set_metadata(&client, location.clone(), key).await);
    }
    client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: entries
                .iter()
                .map(|(location, _, _, key)| GetMetadataBatchRequestEntry {
                    resource_location: Some(location.clone()),
                    user_metadata_key: (*key).into(),
                    namespace: None,
                })
                .collect(),
        })
        .await
        .expect("get metadata batch failed");

    let mut logged = service
        .read_json_access_log_entries()
        .into_iter()
        .filter(|entry| entry["endpoint"] == endpoint)
        .collect::<Vec<_>>();
    logged.sort_unstable_by_key(|entry| entry["request"]["index"].as_u64());

    assert_eq!(
        logged,
        entries
            .iter()
            .zip(&etags)
            .enumerate()
            .map(|(index, ((_, resource, resource_location, key), etag))| {
                build_expected(
                    json!({
                        "resource": resource,
                        "resource_location": resource_location,
                        "user_metadata_key": key,
                        "namespace": null,
                    }),
                    etag,
                    index,
                )
            })
            .collect::<Vec<_>>(),
    );
}

#[rstest]
#[case::grpc(Interface::Grpc, expected_empty_grpc_get_metadata_batch_access_log)]
#[case::rest(Interface::Rest, expected_empty_rest_get_metadata_batch_access_log)]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_access_log_empty_batch(
    service: Service,
    #[case] interface: Interface,
    #[case] build_expected: impl FnOnce() -> Value,
) {
    use common::clients::metadata::types::v1beta2::GetMetadataBatchRequest;

    let client = service.metadata_v1beta2_client(interface).await;
    client
        .get_metadata_batch_sorted(GetMetadataBatchRequest { requests: vec![] })
        .await
        .expect("empty get metadata batch failed");

    assert_eq!(service.read_json_access_log_entries(), vec![build_expected()]);
}

#[rstest]
#[case::grpc(
    Interface::Grpc,
    GRPC_GET_METADATA_BATCH_ENDPOINT,
    expected_successful_grpc_get_metadata_batch_access_log
)]
#[case::rest(
    Interface::Rest,
    REST_GET_METADATA_BATCH_ENDPOINT,
    expected_successful_rest_get_metadata_batch_access_log
)]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_access_log_resource_etag(
    service: Service,
    #[case] interface: Interface,
    #[case] endpoint: &str,
    #[case] build_expected: impl Fn(Value, &str, usize) -> Value,
) {
    use common::clients::metadata::types::v1beta2::{
        GetMetadataBatchRequest, GetMetadataBatchRequestEntry, ResourceLocation, ResourceLocationExt,
    };

    let object_address = service.s3_url_builder().path(get_random_path()).to_string();
    let version_address = format!("{object_address}?version-id=v1");
    let client = service.metadata_v1beta2_client(interface).await;
    let etag_1 = set_metadata(
        &client,
        ResourceLocation::content_at_resource_address(&object_address, "\"e1\""),
        "first",
    )
    .await;
    let etag_2 = set_metadata(
        &client,
        ResourceLocation::content_at_resource_address(&version_address, "\"e1\""),
        "second",
    )
    .await;
    client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                GetMetadataBatchRequestEntry {
                    resource_location: Some(ResourceLocation::content_at_resource_address(&object_address, "\"e1\"")),
                    user_metadata_key: "first".into(),
                    namespace: None,
                },
                GetMetadataBatchRequestEntry {
                    resource_location: Some(ResourceLocation::content_at_resource_address(
                        &version_address,
                        "\"e1\"",
                    )),
                    user_metadata_key: "second".into(),
                    namespace: None,
                },
            ],
        })
        .await
        .expect("get metadata batch failed");

    assert_eq!(
        service
            .read_json_access_log_entries()
            .into_iter()
            .filter(|entry| entry["endpoint"] == endpoint)
            .collect::<Vec<_>>(),
        vec![
            build_expected(
                expected_request_params(&object_address, Some("\"e1\""), "first"),
                &etag_1,
                0
            ),
            build_expected(
                expected_request_params(&version_address, Some("\"e1\""), "second"),
                &etag_2,
                1
            ),
        ],
    );
}

/// A batch with an invalid resource etag is rejected as a whole before any of its requests reaches the metadata
/// backend, so that the access log records the rejected call without any request.
#[rstest]
#[case::grpc(Interface::Grpc, GRPC_GET_METADATA_BATCH_ENDPOINT, Code::InvalidArgument as u32)]
#[case::rest(Interface::Rest, REST_GET_METADATA_BATCH_ENDPOINT, StatusCode::BAD_REQUEST.as_u16().into())]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_access_log_with_invalid_resource_etag_is_rejected(
    service: Service,
    #[case] interface: Interface,
    #[case] endpoint: &str,
    #[case] response_status: u32,
) {
    use common::clients::metadata::types::v1beta2::{
        GetMetadataBatchRequest, GetMetadataBatchRequestEntry, ResourceLocation, ResourceLocationExt,
    };

    let object_address = service.s3_url_builder().path(get_random_path()).to_string();
    let client = service.metadata_v1beta2_client(interface).await;
    let status = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                GetMetadataBatchRequestEntry {
                    resource_location: Some(ResourceLocation::resource_address(&object_address)),
                    user_metadata_key: "first".into(),
                    namespace: None,
                },
                GetMetadataBatchRequestEntry {
                    resource_location: Some(ResourceLocation::content_at_resource_address(
                        &object_address,
                        "W/\"e1\"",
                    )),
                    user_metadata_key: "second".into(),
                    namespace: None,
                },
                GetMetadataBatchRequestEntry {
                    resource_location: Some(ResourceLocation::resource_address(&object_address)),
                    user_metadata_key: "third".into(),
                    namespace: None,
                },
            ],
        })
        .await
        .expect_err("get metadata batch succeeded");

    assert_eq!(status.code(), Code::InvalidArgument);
    assert_eq!(
        service
            .read_json_access_log_entries()
            .into_iter()
            .filter(|entry| entry["endpoint"] == endpoint)
            .map(|entry| (
                entry["operation"].clone(),
                entry["request"].clone(),
                entry["response"].clone()
            ))
            .collect::<Vec<_>>(),
        [(
            json!("metadata.get_metadata_batch"),
            Value::Null,
            json!({ "status": response_status })
        )],
    );
}

fn expected_successful_grpc_get_metadata_batch_access_log(params: Value, etag: &str, index: usize) -> Value {
    json!({
        "transport": "GRPC",
        "endpoint": GRPC_GET_METADATA_BATCH_ENDPOINT,
        "operation": "metadata.get_metadata_batch",
        "request": {
            "params": params,
            "index": index,
        },
        "response": {
            "status": Code::Ok as u32,
            "detail": { "outcome": { "success": { "etag": etag } } },
        },
    })
}

fn expected_successful_rest_get_metadata_batch_access_log(params: Value, etag: &str, index: usize) -> Value {
    json!({
        "transport": "REST",
        "endpoint": REST_GET_METADATA_BATCH_ENDPOINT,
        "operation": "metadata.get_metadata_batch",
        "request": {
            "params": params,
            "index": index,
        },
        "response": {
            "status": StatusCode::OK.as_u16(),
            "detail": { "outcome": { "success": { "etag": etag } } },
        },
    })
}

fn expected_empty_grpc_get_metadata_batch_access_log() -> Value {
    json!({
        "transport": "GRPC",
        "endpoint": GRPC_GET_METADATA_BATCH_ENDPOINT,
        "operation": "metadata.get_metadata_batch",
        "response": { "status": Code::Ok as u32 },
    })
}

fn expected_empty_rest_get_metadata_batch_access_log() -> Value {
    json!({
        "transport": "REST",
        "endpoint": REST_GET_METADATA_BATCH_ENDPOINT,
        "operation": "metadata.get_metadata_batch",
        "response": { "status": StatusCode::OK.as_u16() },
    })
}

fn expected_request_params(resource_address: &str, resource_etag: Option<&str>, key: &str) -> Value {
    let resource_location = match resource_etag {
        Some(resource_etag) => json!({
            "content_at_resource_address": { "resource_address": resource_address, "resource_etag": resource_etag },
        }),
        None => json!({ "resource_address": resource_address }),
    };

    json!({
        "resource": resource_address,
        "resource_location": resource_location,
        "user_metadata_key": key,
        "namespace": null,
    })
}

async fn set_metadata(
    client: &common::clients::metadata::v1beta2::Client,
    location: common::clients::metadata::types::v1beta2::ResourceLocation,
    key: &str,
) -> String {
    use common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest, UpdateMetadataBatchRequestEntry,
    };
    use storage_service_protos::google::protobuf::{value::Kind, Value as MetadataValue};

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![UpdateMetadataBatchRequestEntry {
                resource_location: Some(location),
                user_metadata_key: key.into(),
                user_metadata: Some(MetadataValue {
                    kind: Some(Kind::StringValue(format!("{key} value"))),
                }),
                expected_etag: None,
                namespace: None,
            }],
        })
        .await
        .expect("metadata creation failed");

    match response.results.into_iter().next().and_then(|entry| entry.outcome) {
        Some(Outcome::Success(success)) => success.etag,
        outcome => panic!("success outcome expected, got {outcome:?}"),
    }
}
