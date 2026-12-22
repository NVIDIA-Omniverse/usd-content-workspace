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

const GRPC_GET_METADATA_BATCH_ENDPOINT: &str =
    "/nvidia.omniverse.storage.metadata.v1alpha.MetadataService/GetMetadataBatch";
const REST_GET_METADATA_BATCH_ENDPOINT: &str = "POST /v1alpha/metadata/get";

#[fixture]
fn service() -> Service {
    Service::builder()
        .enable_s3(true)
        .enable_postgres_metadata()
        .enable_access_log()
        .enable_structured_logging()
        .start()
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
async fn test_get_metadata_batch_access_log(
    service: Service,
    #[case] interface: Interface,
    #[case] endpoint: &str,
    #[case] build_expected: impl Fn(&str, &str, &str, usize) -> Value,
) {
    use common::clients::metadata::types::v1alpha::{
        GetMetadataBatchRequest, GetMetadataBatchRequestEntry, ResourceLocation, ResourceLocationExt,
    };
    use storage_service_protos::google::protobuf::{value::Kind, Value as MetadataValue};

    let folder_path = get_random_path();
    let object_path_1 = format!("{folder_path}/first.txt");
    let object_path_2 = format!("{folder_path}/second.txt");
    let object_address_1 = service.s3_url_builder().path(&object_path_1).to_string();
    let object_address_2 = service.s3_url_builder().path(&object_path_2).to_string();
    let client = service.metadata_v1alpha_client(interface).await;
    let etag_1 = client
        .set_metadata_value(
            ResourceLocation::resource_address(&object_address_1),
            "first",
            MetadataValue {
                kind: Some(Kind::StringValue("first value".into())),
            },
        )
        .await
        .expect("first metadata creation failed");
    let etag_2 = client
        .set_metadata_value(
            ResourceLocation::resource_address(&object_address_2),
            "second",
            MetadataValue {
                kind: Some(Kind::StringValue("second value".into())),
            },
        )
        .await
        .expect("second metadata creation failed");
    client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                GetMetadataBatchRequestEntry {
                    resource_location: Some(ResourceLocation::resource_address(&object_address_1)),
                    user_metadata_key: "first".into(),
                    namespace: None,
                },
                GetMetadataBatchRequestEntry {
                    resource_location: Some(ResourceLocation::resource_address(&object_address_2)),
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
            build_expected(&object_address_1, "first", &etag_1, 0),
            build_expected(&object_address_2, "second", &etag_2, 1),
        ],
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
    use common::clients::metadata::types::v1alpha::GetMetadataBatchRequest;

    let client = service.metadata_v1alpha_client(interface).await;
    client
        .get_metadata_batch_sorted(GetMetadataBatchRequest { requests: vec![] })
        .await
        .expect("empty get metadata batch failed");

    assert_eq!(service.read_json_access_log_entries(), vec![build_expected()]);
}

/// The access log tags every resource location with its kind as the only key of an object.
#[rstest]
#[case::grpc(Interface::Grpc, GRPC_GET_METADATA_BATCH_ENDPOINT)]
#[case::rest(Interface::Rest, REST_GET_METADATA_BATCH_ENDPOINT)]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_access_log_tags_the_resource_location_with_its_kind(
    service: Service,
    #[case] interface: Interface,
    #[case] endpoint: &str,
) {
    use common::clients::metadata::types::v1alpha::{
        GetMetadataBatchRequest, GetMetadataBatchRequestEntry, ResourceLocation, ResourceLocationExt,
    };

    let object_address = service.s3_url_builder().path(get_random_path()).to_string();
    let resource_identity = format!("{object_address}?version-id=v1");
    let folder_address = format!("{object_address}/");
    let client = service.metadata_v1alpha_client(interface).await;
    client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: [
                ResourceLocation::resource_address(&object_address),
                ResourceLocation::resource_identity(&resource_identity),
                ResourceLocation::folder_address(&folder_address),
            ]
            .into_iter()
            .map(|location| GetMetadataBatchRequestEntry {
                resource_location: Some(location),
                user_metadata_key: "key".into(),
                namespace: None,
            })
            .collect(),
        })
        .await
        .expect("get metadata batch failed");

    let mut entries = service
        .read_json_access_log_entries()
        .into_iter()
        .filter(|entry| entry["endpoint"] == endpoint)
        .collect::<Vec<_>>();
    entries.sort_unstable_by_key(|entry| entry["request"]["index"].as_u64());

    assert_eq!(
        entries
            .iter()
            .map(|entry| entry["request"]["params"]["resource_location"].clone())
            .collect::<Vec<_>>(),
        vec![
            json!({ "resource_address": object_address }),
            json!({ "resource_identity": resource_identity }),
            json!({ "folder_address": folder_address }),
        ],
    );
}

fn expected_successful_grpc_get_metadata_batch_access_log(
    object_address: &str,
    key: &str,
    etag: &str,
    index: usize,
) -> Value {
    json!({
        "transport": "GRPC",
        "endpoint": GRPC_GET_METADATA_BATCH_ENDPOINT,
        "operation": "metadata.get_metadata_batch",
        "request": {
            "params": expected_get_metadata_batch_request_params(object_address, key),
            "index": index,
        },
        "response": {
            "status": Code::Ok as u32,
            "detail": { "outcome": { "success": { "etag": etag } } },
        },
    })
}

fn expected_successful_rest_get_metadata_batch_access_log(
    object_address: &str,
    key: &str,
    etag: &str,
    index: usize,
) -> Value {
    json!({
        "transport": "REST",
        "endpoint": REST_GET_METADATA_BATCH_ENDPOINT,
        "operation": "metadata.get_metadata_batch",
        "request": {
            "params": expected_get_metadata_batch_request_params(object_address, key),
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

fn expected_get_metadata_batch_request_params(object_address: &str, key: &str) -> Value {
    json!({
        "resource": object_address,
        "resource_location": { "resource_address": object_address },
        "user_metadata_key": key,
        "namespace": null,
    })
}
