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

// v1alpha and v1beta keep the resource identity surface, deprecated in favour of v1beta2.
#![allow(deprecated)]

use reqwest::StatusCode;
use rstest::{fixture, rstest};
use serde_json::{json, Value};
use tonic::Code;

use crate::common::{
    clients::{fileobject::types::v1alpha::ResourceInfo, utils::Request},
    random::{get_random_alphanumeric_string, get_random_path},
    service::Service,
    types::Interface,
};

mod common;

const GRPC_STAT_ENDPOINT: &str = "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/Stat";
const REST_STAT_ENDPOINT: &str = "HEAD /v1alpha/fileobject/by-address/{resource_address}";
const GRPC_WRITE_ENDPOINT: &str = "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/Write";
const REST_WRITE_ENDPOINT: &str = "PUT /v1alpha/fileobject/by-address/{resource_address}";
const GRPC_READ_ENDPOINT: &str = "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/ReadFromAddress";
const REST_READ_ENDPOINT: &str = "GET /v1alpha/fileobject/by-address/{resource_address}";
const GRPC_LIST_ENDPOINT: &str = "/nvidia.omniverse.storage.filefolder.v1alpha.FileFolderService/List";
const REST_LIST_ENDPOINT: &str = "GET /v1alpha/filefolder/list/{folder_address}";

#[fixture]
fn service() -> Service {
    Service::builder()
        .enable_s3(false)
        .enable_access_log()
        .enable_structured_logging()
        .start()
}

#[rstest]
#[case::grpc(Interface::Grpc, GRPC_STAT_ENDPOINT, expected_successful_grpc_stat_access_log)]
#[case::rest(Interface::Rest, REST_STAT_ENDPOINT, expected_successful_rest_stat_access_log)]
#[test_log::test(tokio::test)]
async fn test_stat_access_log(
    service: Service,
    #[case] interface: Interface,
    #[case] endpoint: &str,
    #[case] build_expected: impl FnOnce(&str, &ResourceInfo) -> Value,
) {
    use common::clients::fileobject::types::v1alpha::StatRequest;

    let address = service.s3_url_builder().path(get_random_path()).to_string();
    let client = service.fileobject_v1alpha_client(interface).await;
    client
        .write_random_object(&address, 32)
        .await
        .expect("object write failed");

    let response = client
        .stat(StatRequest {
            resource_address: address.clone(),
        })
        .await
        .expect("stat failed");

    let resource_info = response.resource_info.expect("resource info is missing");
    assert_eq!(
        read_access_log_entry(service, endpoint),
        build_expected(&address, &resource_info),
    );
}

#[rstest]
#[case::grpc(
    Interface::Grpc,
    GRPC_STAT_ENDPOINT,
    |address: &str| expected_grpc_stat_error_access_log(address, Code::NotFound as u32),
)]
#[case::rest(
    Interface::Rest,
    REST_STAT_ENDPOINT,
    |address: &str| expected_rest_stat_error_access_log(address, StatusCode::NOT_FOUND),
)]
#[test_log::test(tokio::test)]
async fn test_stat_access_log_missing_object(
    service: Service,
    #[case] interface: Interface,
    #[case] endpoint: &str,
    #[case] build_expected: impl FnOnce(&str) -> Value,
) {
    use common::clients::fileobject::types::v1alpha::StatRequest;

    let address = service.s3_url_builder().path(get_random_path()).to_string();
    let client = service.fileobject_v1alpha_client(interface).await;
    let error = client
        .stat(StatRequest {
            resource_address: address.clone(),
        })
        .await
        .expect_err("stat of a missing object should fail");

    assert_eq!(error.code(), Code::NotFound);
    assert_eq!(read_access_log_entry(service, endpoint), build_expected(&address),);
}

#[rstest]
#[case::grpc(Interface::Grpc, GRPC_STAT_ENDPOINT)]
#[case::rest(Interface::Rest, REST_STAT_ENDPOINT)]
#[test_log::test(tokio::test)]
async fn test_stat_access_log_captures_the_configured_header(#[case] interface: Interface, #[case] endpoint: &str) {
    use common::clients::fileobject::types::v1alpha::StatRequest;

    let service = Service::builder()
        .enable_s3(false)
        .with_access_log_config(json!({
            "enabled": true,
            "structured": true,
            "headers": { "client": "X-Client-Name" },
        }))
        .enable_structured_logging()
        .start();
    let address = service.s3_url_builder().path(get_random_path()).to_string();
    let client_name = get_random_alphanumeric_string(16);
    let client = service.fileobject_v1alpha_client(interface).await;

    client
        .stat(
            Request::from(StatRequest {
                resource_address: address,
            })
            .header("x-client-name", &client_name),
        )
        .await
        .expect_err("stat of a missing object should fail");

    assert_eq!(read_access_log_entry(service, endpoint)["client"], client_name.as_str());
}

#[rstest]
#[case::grpc(Interface::Grpc, expected_successful_grpc_write_access_log)]
#[case::rest(Interface::Rest, expected_successful_rest_write_access_log)]
#[test_log::test(tokio::test)]
async fn test_write_access_log(
    service: Service,
    #[case] interface: Interface,
    #[case] build_expected: impl FnOnce(&str, &ResourceInfo) -> Value,
) {
    let address = service.s3_url_builder().path(get_random_path()).to_string();
    let client = service.fileobject_v1alpha_client(interface).await;
    let (resource_info, _) = client
        .write_random_object(&address, 32)
        .await
        .expect("object write failed");

    assert_eq!(
        service.read_json_access_log_entries(),
        vec![build_expected(&address, &resource_info)],
    );
}

#[rstest]
#[case::grpc(
    Interface::Grpc,
    expected_successful_grpc_write_access_log,
    expected_successful_grpc_read_access_log
)]
#[case::rest(
    Interface::Rest,
    expected_successful_rest_write_access_log,
    expected_successful_rest_read_access_log
)]
#[test_log::test(tokio::test)]
async fn test_read_access_log(
    service: Service,
    #[case] interface: Interface,
    #[case] build_expected_write: impl FnOnce(&str, &ResourceInfo) -> Value,
    #[case] build_expected_read: impl FnOnce(&str, &ResourceInfo) -> Value,
) {
    let address = service.s3_url_builder().path(get_random_path()).to_string();
    let client = service.fileobject_v1alpha_client(interface).await;
    let (written_info, _) = client
        .write_random_object(&address, 32)
        .await
        .expect("object write failed");
    let (read_info, _) = client
        .read_object_from_address(&address)
        .await
        .expect("object read failed");

    assert_eq!(
        service.read_json_access_log_entries(),
        vec![
            build_expected_write(&address, &written_info),
            build_expected_read(&address, &read_info),
        ],
    );
}

#[rstest]
#[case::grpc(Interface::Grpc, expected_grpc_read_invalid_address_access_log)]
#[case::rest(Interface::Rest, expected_rest_read_invalid_address_access_log)]
#[test_log::test(tokio::test)]
async fn test_read_access_log_invalid_resource_address_is_rejected(
    service: Service,
    #[case] interface: Interface,
    #[case] build_expected: impl FnOnce(&str) -> Value,
) {
    let address = "invalid resource address";
    let client = service.fileobject_v1alpha_client(interface).await;
    let error = client
        .read_object_from_address(address)
        .await
        .expect_err("read of an invalid resource address should fail");

    assert_eq!(error.code(), Code::InvalidArgument);
    assert_eq!(service.read_json_access_log_entries(), vec![build_expected(address)]);
}

#[rstest]
#[case::grpc(
    Interface::Grpc,
    expected_successful_grpc_write_access_log,
    expected_successful_grpc_list_access_logs
)]
#[case::rest(
    Interface::Rest,
    expected_successful_rest_write_access_log,
    expected_successful_rest_list_access_logs
)]
#[test_log::test(tokio::test)]
async fn test_list_access_log(
    service: Service,
    #[case] interface: Interface,
    #[case] build_expected_write: impl Fn(&str, &ResourceInfo) -> Value,
    #[case] build_expected_list: impl FnOnce(&str) -> Vec<Value>,
) {
    use common::{
        clients::filefolder::types::v1alpha::{FolderAddress, ListRequest},
        random::get_random_alphanumeric_string,
    };

    let folder_path = format!("{}/", get_random_alphanumeric_string(24));
    let object_path_1 = format!("{folder_path}first.txt");
    let object_path_2 = format!("{folder_path}second.txt");
    let folder_address = service.s3_url_builder().path(&folder_path).to_string();
    let object_address_1 = service.s3_url_builder().path(&object_path_1).to_string();
    let object_address_2 = service.s3_url_builder().path(&object_path_2).to_string();
    let fileobject_client = service.fileobject_v1alpha_client(interface).await;
    let (first_info, _) = fileobject_client
        .write_random_object(&object_address_1, 32)
        .await
        .expect("first object write failed");
    let (second_info, _) = fileobject_client
        .write_random_object(&object_address_2, 32)
        .await
        .expect("second object write failed");

    let filefolder_client = service.filefolder_v1alpha_client(interface).await;
    filefolder_client
        .list_collect(ListRequest {
            folder: Some(FolderAddress {
                uri: folder_address.clone(),
            }),
        })
        .await
        .expect("folder list failed");

    assert_eq!(
        service.read_json_access_log_entries(),
        [
            build_expected_write(&object_address_1, &first_info),
            build_expected_write(&object_address_2, &second_info),
        ]
        .into_iter()
        .chain(build_expected_list(&folder_address))
        .collect::<Vec<_>>(),
    );
}

#[rstest]
#[case::grpc(Interface::Grpc, expected_grpc_list_invalid_address_access_logs)]
#[case::rest(Interface::Rest, expected_rest_list_invalid_address_access_logs)]
#[test_log::test(tokio::test)]
async fn test_list_access_log_invalid_resource_address_is_rejected(
    service: Service,
    #[case] interface: Interface,
    #[case] build_expected: impl FnOnce(&str) -> Vec<Value>,
) {
    use common::clients::filefolder::types::v1alpha::{FolderAddress, ListRequest};

    let folder_address = "invalid resource address";
    let client = service.filefolder_v1alpha_client(interface).await;
    client
        .list_collect(ListRequest {
            folder: Some(FolderAddress {
                uri: folder_address.into(),
            }),
        })
        .await
        .expect_err("list of an invalid resource address should fail");

    assert_eq!(service.read_json_access_log_entries(), build_expected(folder_address));
}

#[rstest]
#[case::grpc(Interface::Grpc)]
#[case::rest(Interface::Rest)]
#[test_log::test(tokio::test)]
async fn test_redirect_urls_are_redacted_in_access_log(service: Service, #[case] interface: Interface) {
    use common::clients::fileobject::types::v1alpha::{
        DownloadPreference, ReadFromAddressRequest, ReadFromAddressResponse, UploadPreference, WriteParameters,
        WriteResponse,
    };

    let object_address = service.s3_url_builder().path(get_random_path()).to_string();
    let client = service.fileobject_v1alpha_client(interface).await;
    let write_response = client
        .write(
            WriteParameters {
                destination_resource_address: object_address.clone(),
                data_object_size: 32,
                upload_preference: Some(UploadPreference::Redirect as i32),
                ..Default::default()
            },
            bytes::Bytes::new(),
        )
        .await
        .expect("write redirect failed");
    let WriteResponse::Redirect(write_redirect) = write_response else {
        panic!("write redirect is missing");
    };
    client
        .write_random_object(&object_address, 32)
        .await
        .expect("object write failed");
    let read_response = client
        .read_from_address(ReadFromAddressRequest {
            resource_address: object_address,
            download_preference: Some(DownloadPreference::Redirect as i32),
        })
        .await
        .expect("read redirect failed");
    let ReadFromAddressResponse::Redirect(_, read_redirect) = read_response else {
        panic!("read redirect is missing");
    };
    let write_url = write_redirect.redirect_target_url;
    let read_url = read_redirect.redirect_target_url;
    let entries = service.read_json_access_log_entries();

    assert_eq!(
        vec![
            &entries[0]["response"]["detail"]["write_redirect"]["redirect_target_url"],
            &entries[2]["response"]["detail"]["redirect"]["redirect_target_url"],
        ],
        vec![
            &json!(format!(
                "{}?<redacted>",
                write_url.split_once('?').expect("write URL is not presigned").0
            )),
            &json!(format!(
                "{}?<redacted>",
                read_url.split_once('?').expect("read URL is not presigned").0
            )),
        ],
    );
}

fn expected_successful_grpc_stat_access_log(address: &str, resource_info: &ResourceInfo) -> Value {
    json!({
        "transport": "GRPC",
        "endpoint": GRPC_STAT_ENDPOINT,
        "operation": "file_object.stat",
        "request": { "params": { "resource": address, "resource_address": address } },
        "response": {
            "status": Code::Ok as u32,
            "detail": expected_resource_info_response_detail(resource_info),
        },
    })
}

fn expected_grpc_stat_error_access_log(address: &str, status: u32) -> Value {
    json!({
        "transport": "GRPC",
        "endpoint": GRPC_STAT_ENDPOINT,
        "operation": "file_object.stat",
        "request": { "params": { "resource": address, "resource_address": address } },
        "response": { "status": status },
    })
}

fn expected_successful_rest_stat_access_log(address: &str, resource_info: &ResourceInfo) -> Value {
    json!({
        "transport": "REST",
        "endpoint": REST_STAT_ENDPOINT,
        "operation": "file_object.stat",
        "request": { "params": { "resource": address, "resource_address": address } },
        "response": {
            "status": StatusCode::NO_CONTENT.as_u16(),
            "detail": expected_resource_info_response_detail(resource_info),
        },
    })
}

fn expected_rest_stat_error_access_log(address: &str, status: StatusCode) -> Value {
    json!({
        "transport": "REST",
        "endpoint": REST_STAT_ENDPOINT,
        "operation": "file_object.stat",
        "request": { "params": { "resource": address, "resource_address": address } },
        "response": { "status": status.as_u16() },
    })
}

fn expected_successful_grpc_write_access_log(address: &str, resource_info: &ResourceInfo) -> Value {
    json!({
        "transport": "GRPC",
        "endpoint": GRPC_WRITE_ENDPOINT,
        "operation": "file_object.write",
        "request": { "params": expected_write_request_params(address) },
        "response": {
            "status": Code::Ok as u32,
            "detail": expected_resource_info_response_detail(resource_info),
        },
    })
}

fn expected_successful_rest_write_access_log(address: &str, resource_info: &ResourceInfo) -> Value {
    json!({
        "transport": "REST",
        "endpoint": REST_WRITE_ENDPOINT,
        "operation": "file_object.write",
        "request": { "params": expected_write_request_params(address) },
        "response": {
            "status": StatusCode::CREATED.as_u16(),
            "detail": expected_resource_info_response_detail(resource_info),
        },
    })
}

fn expected_successful_grpc_read_access_log(address: &str, resource_info: &ResourceInfo) -> Value {
    json!({
        "transport": "GRPC",
        "endpoint": GRPC_READ_ENDPOINT,
        "operation": "file_object.read_from_address",
        "request": { "params": expected_read_request_params(address) },
        "response": {
            "status": Code::Ok as u32,
            "detail": expected_resource_info_response_detail(resource_info),
        },
    })
}

fn expected_successful_rest_read_access_log(address: &str, resource_info: &ResourceInfo) -> Value {
    json!({
        "transport": "REST",
        "endpoint": REST_READ_ENDPOINT,
        "operation": "file_object.read_from_address",
        "request": { "params": expected_read_request_params(address) },
        "response": {
            "status": StatusCode::OK.as_u16(),
            "detail": expected_resource_info_response_detail(resource_info),
        },
    })
}

fn expected_grpc_read_invalid_address_access_log(address: &str) -> Value {
    json!({
        "transport": "GRPC",
        "endpoint": GRPC_READ_ENDPOINT,
        "operation": "file_object.read_from_address",
        "request": { "params": expected_read_request_params(address) },
        "response": { "status": Code::InvalidArgument as u32 },
    })
}

fn expected_rest_read_invalid_address_access_log(address: &str) -> Value {
    json!({
        "transport": "REST",
        "endpoint": REST_READ_ENDPOINT,
        "operation": "file_object.read_from_address",
        "request": { "params": expected_read_request_params(address) },
        "response": { "status": StatusCode::BAD_REQUEST.as_u16() },
    })
}

fn expected_successful_grpc_list_access_logs(folder: &str) -> Vec<Value> {
    vec![
        json!({
            "transport": "GRPC",
            "endpoint": GRPC_LIST_ENDPOINT,
            "operation": "file_folder.list",
            "request": { "params": { "resource": folder, "folder": folder } },
            "response": {
                "status": Code::Ok as u32,
                "detail": expected_list_response_detail(),
                "index": 0,
            },
        }),
        json!({
            "transport": "GRPC",
            "endpoint": GRPC_LIST_ENDPOINT,
            "operation": "file_folder.list",
            "request": { "params": { "resource": folder, "folder": folder } },
            "response": {
                "status": Code::Ok as u32,
                "index": 1,
                "final": true,
            },
        }),
    ]
}

fn expected_successful_rest_list_access_logs(folder: &str) -> Vec<Value> {
    vec![json!({
        "transport": "REST",
        "endpoint": REST_LIST_ENDPOINT,
        "operation": "file_folder.list",
        "request": { "params": { "resource": folder, "folder": folder } },
        "response": {
            "status": StatusCode::OK.as_u16(),
            "detail": expected_list_response_detail(),
        },
    })]
}

fn expected_grpc_list_invalid_address_access_logs(folder_address: &str) -> Vec<Value> {
    vec![json!({
        "transport": "GRPC",
        "endpoint": GRPC_LIST_ENDPOINT,
        "operation": "file_folder.list",
        "request": { "params": { "resource": folder_address, "folder": folder_address } },
        "response": {
            "status": Code::InvalidArgument as u32,
            "index": 0,
            "final": true,
        },
    })]
}

fn expected_rest_list_invalid_address_access_logs(folder_address: &str) -> Vec<Value> {
    vec![json!({
        "transport": "REST",
        "endpoint": REST_LIST_ENDPOINT,
        "operation": "file_folder.list",
        "request": { "params": { "resource": folder_address, "folder": folder_address } },
        "response": { "status": StatusCode::BAD_REQUEST.as_u16() },
    })]
}

fn expected_list_response_detail() -> Value {
    json!({
        "subfolder_addresses_len": 0,
        "sub_resource_addresses_len": 2,
    })
}

fn expected_read_request_params(address: &str) -> Value {
    json!({
        "resource": address,
        "resource_address": address,
        "download_preference": null,
    })
}

fn expected_write_request_params(address: &str) -> Value {
    json!({
        "resource": address,
        "destination_resource_address": address,
        "previous_version": null,
        "data_object_size": 32,
        "upload_preference": null,
        "fail_if_exists": null,
        "native_metadata_len": 0,
    })
}

fn expected_resource_info_response_detail(resource_info: &ResourceInfo) -> Value {
    let identity = resource_info
        .resource_identity
        .as_ref()
        .expect("resource identity is missing");
    let metadata = resource_info.metadata.as_ref().expect("metadata is missing");

    json!({
        "resource_info": {
            "resource_identity": identity.encoded_identity,
            "metadata": {
                "data_object_size": metadata.data_object_size,
                "last_modified_timestamp": metadata.last_modified_timestamp.as_ref().map(|timestamp| {
                    time::OffsetDateTime::from_unix_timestamp_nanos(
                        i128::from(timestamp.seconds) * 1_000_000_000 + i128::from(timestamp.nanos),
                    )
                    .unwrap()
                    .format(time::macros::format_description!(
                        "[year]-[month]-[day]T[hour]:[minute]:[second].[subsecond digits:9]Z"
                    ))
                    .unwrap()
                }),
                "native_metadata_len": metadata.native_metadata.len(),
            },
        },
    })
}

fn read_access_log_entry(service: Service, endpoint: &str) -> Value {
    let mut entries: Vec<_> = service
        .read_json_access_log_entries()
        .into_iter()
        .filter(|entry| entry["endpoint"] == endpoint)
        .collect();
    assert_eq!(entries.len(), 1, "expected exactly one access record: {entries:?}");

    entries.pop().unwrap()
}
