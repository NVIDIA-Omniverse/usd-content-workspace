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

use rstest::{fixture, rstest};
use serde_json::{json, Value};
use storage_core_protos::nvidia::omniverse::storage::{
    filefolder::v1beta2::file_folder_service_client::FileFolderServiceClient,
    fileobject::v1beta2::file_object_service_client::FileObjectServiceClient,
};
use tonic::transport::Channel;

use crate::common::{
    clients::utils::{get_headers, grpc::request_with_headers, rest::encode_path_segment},
    random::{get_random_alphanumeric_string, get_random_path},
    service::Service,
    types::Interface,
};

mod common;

const GRPC_STAT_ENDPOINT: &str = "/nvidia.omniverse.storage.fileobject.v1beta2.FileObjectService/Stat";
const REST_STAT_ENDPOINT: &str = "HEAD /v1beta2/fileobject/{resource_address}";
const GRPC_COPY_ENDPOINT: &str = "/nvidia.omniverse.storage.fileobject.v1beta2.FileObjectService/Copy";
const GRPC_LIST_ENDPOINT: &str = "/nvidia.omniverse.storage.filefolder.v1beta2.FileFolderService/List";
const REST_LIST_ENDPOINT: &str = "GET /v1beta2/filefolder/{folder_address}/list";

#[fixture]
fn service() -> Service {
    Service::builder()
        .enable_s3(false)
        .enable_access_log()
        .enable_structured_logging()
        .start()
}

#[rstest]
#[case::grpc(Interface::Grpc, GRPC_STAT_ENDPOINT)]
#[case::rest(Interface::Rest, REST_STAT_ENDPOINT)]
#[test_log::test(tokio::test)]
async fn test_stat_access_log_reports_the_resource(
    service: Service,
    #[case] interface: Interface,
    #[case] endpoint: &str,
) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::StatRequest;

    let address = service.s3_url_builder().path(get_random_path()).to_string();
    match interface {
        Interface::Grpc => {
            fileobject_client(&service)
                .await
                .stat(request_with_headers(StatRequest {
                    resource_address: address.clone(),
                }))
                .await
                .expect_err("stat of a missing object should fail");
        },
        Interface::Rest => {
            let response = reqwest::Client::new()
                .head(format!(
                    "{}/v1beta2/fileobject/{}",
                    service.rest_endpoint(),
                    encode_path_segment(&address)
                ))
                .headers(get_headers())
                .send()
                .await
                .expect("stat request failed");
            assert!(
                response.status().is_client_error(),
                "stat of a missing object should fail"
            );
        },
    }

    let entry = read_access_log_entry(service, endpoint);
    assert_eq!(entry["operation"], "file_object.stat");
    assert_eq!(
        entry["request"]["params"],
        json!({ "resource": address, "resource_address": address })
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_copy_access_log_reports_the_destination_as_the_resource(service: Service) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::CopyRequest;

    let source = service.s3_url_builder().path(get_random_path()).to_string();
    let destination = service.s3_url_builder().path(get_random_path()).to_string();
    fileobject_client(&service)
        .await
        .copy(request_with_headers(CopyRequest {
            source_resource_address: source.clone(),
            destination_resource_address: destination.clone(),
            ..Default::default()
        }))
        .await
        .expect_err("copy of a missing object should fail");

    let entry = read_access_log_entry(service, GRPC_COPY_ENDPOINT);
    assert_eq!(entry["operation"], "file_object.copy");
    assert_eq!(entry["request"]["params"]["resource"], json!(destination));
    assert_eq!(entry["request"]["params"]["source_resource_address"], json!(source));
}

#[rstest]
#[case::grpc(Interface::Grpc, GRPC_LIST_ENDPOINT)]
#[case::rest(Interface::Rest, REST_LIST_ENDPOINT)]
#[test_log::test(tokio::test)]
async fn test_list_access_log_reports_the_folder_as_the_resource(
    service: Service,
    #[case] interface: Interface,
    #[case] endpoint: &str,
) {
    use futures::TryStreamExt;
    use storage_core_protos::nvidia::omniverse::storage::filefolder::v1beta2::{FolderAddress, ListRequest};

    let folder_path = format!("{}/", get_random_alphanumeric_string(24));
    let folder = service.s3_url_builder().path(&folder_path).to_string();
    let object = service
        .s3_url_builder()
        .path(format!("{folder_path}object.txt"))
        .to_string();
    service
        .fileobject_v1beta_client(Interface::Grpc)
        .await
        .write_random_object(&object, 32)
        .await
        .expect("object write failed");
    match interface {
        Interface::Grpc => {
            let mut responses = FileFolderServiceClient::new(service.grpc_channel().await)
                .list(request_with_headers(ListRequest {
                    folder: Some(FolderAddress { uri: folder.clone() }),
                }))
                .await
                .expect("folder list failed")
                .into_inner();
            while responses.try_next().await.expect("folder list failed").is_some() {}
        },
        Interface::Rest => {
            reqwest::Client::new()
                .get(format!(
                    "{}/v1beta2/filefolder/{}/list",
                    service.rest_endpoint(),
                    encode_path_segment(&folder)
                ))
                .headers(get_headers())
                .send()
                .await
                .expect("folder list failed")
                .error_for_status()
                .expect("folder list failed");
        },
    }

    let entries: Vec<Value> = service
        .read_json_access_log_entries()
        .into_iter()
        .filter(|entry| entry["endpoint"] == endpoint)
        .collect();
    assert!(!entries.is_empty(), "expected a list access record");
    for entry in entries {
        assert_eq!(entry["operation"], "file_folder.list");
        assert_eq!(
            entry["request"]["params"],
            json!({ "resource": folder, "folder": folder })
        );
    }
}

async fn fileobject_client(service: &Service) -> FileObjectServiceClient<Channel> {
    FileObjectServiceClient::new(service.grpc_channel().await)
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

#[rstest]
#[case::exclude(json!({ "exclude": ["file_object.stat"] }))]
#[case::include(json!({ "include": ["file_object.copy"] }))]
#[test_log::test(tokio::test)]
async fn test_operation_filter_drops_the_unlisted_calls(#[case] operations: Value) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::{CopyRequest, StatRequest};

    let service = Service::builder()
        .enable_s3(false)
        .with_access_log_config(json!({ "enabled": true, "structured": true, "operations": operations }))
        .enable_structured_logging()
        .start();
    let address = service.s3_url_builder().path(get_random_path()).to_string();
    let mut client = fileobject_client(&service).await;

    client
        .stat(request_with_headers(StatRequest {
            resource_address: address.clone(),
        }))
        .await
        .expect_err("stat of a missing object should fail");
    client
        .copy(request_with_headers(CopyRequest {
            source_resource_address: address.clone(),
            destination_resource_address: address,
            ..Default::default()
        }))
        .await
        .expect_err("copy of a missing object should fail");

    let operations: Vec<_> = service
        .read_json_access_log_entries()
        .into_iter()
        .map(|entry| entry["operation"].clone())
        .collect();
    assert_eq!(operations, [json!("file_object.copy")]);
}
