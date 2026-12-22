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

use std::time::{SystemTime, UNIX_EPOCH};

use async_stream::stream;
use futures::TryStreamExt;
use rstest::{fixture, rstest};
use storage_core_protos::nvidia::omniverse::storage::filefolder::v1beta2::{
    file_folder_service_client::FileFolderServiceClient, CreateFolderRequest, DeleteFolderRequest, FolderAddress,
};
use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::{
    file_object_service_client::FileObjectServiceClient, write_request::WriteRequestType,
    write_response::WriteResponseType, Chunk, UploadPreference, WriteParameters, WriteRequest,
};
use storage_service_protos::google::protobuf::value::Kind;
use tonic::transport::Channel;

use crate::common::clients::metadata::types::v1alpha::batch_error_entry::Code;
use crate::common::clients::metadata::types::v1alpha::get_metadata_batch_response_entry::Outcome;
use crate::common::clients::metadata::types::v1alpha::{
    GetMetadataBatchRequest, GetMetadataBatchRequestEntry, ResourceLocation, ResourceLocationExt,
};
use crate::common::clients::utils::{grpc::into_grpc_request, Request};
use crate::common::random::{get_random_bytes, get_random_path};
use crate::common::service::Service;
use crate::common::types::Interface;

const SYSTEM_NAMESPACE: &str = "system";
const CONTENT_SIZE: usize = 32;

/// The service under test, with the calls the scenarios share.
struct AttributedService(Service);

impl AttributedService {
    fn object_uri(&self) -> String {
        self.0
            .s3_url_builder()
            .path(format!("{}.usda", get_random_path()))
            .to_string()
    }

    /// A folder URI without a trailing slash. Requests and reads append the suffix they need.
    fn folder_uri(&self) -> String {
        self.0.s3_url_builder().path(get_random_path()).to_string()
    }

    async fn fileobject_client(&self) -> FileObjectServiceClient<Channel> {
        FileObjectServiceClient::new(self.0.grpc_channel().await)
    }

    async fn filefolder_client(&self) -> FileFolderServiceClient<Channel> {
        FileFolderServiceClient::new(self.0.grpc_channel().await)
    }

    /// The value stored under `key` in `namespace` for `uri`, or `None` if it is not found. Folder
    /// URIs (trailing slash) are keyed under a folder address, objects under a resource address.
    async fn read_value(&self, uri: &str, key: &str, namespace: Option<&str>) -> Option<Kind> {
        let resource_location = if uri.ends_with('/') {
            ResourceLocation::folder_address(uri)
        } else {
            ResourceLocation::resource_address(uri)
        };
        let response = self
            .0
            .metadata_v1alpha_client(Interface::Grpc)
            .await
            .get_metadata_batch_sorted(GetMetadataBatchRequest {
                requests: vec![GetMetadataBatchRequestEntry {
                    resource_location: Some(resource_location),
                    user_metadata_key: key.to_owned(),
                    namespace: namespace.map(str::to_owned),
                }],
            })
            .await
            .expect("get_metadata_batch failed");

        match response.results.into_iter().next().expect("one result entry").outcome {
            Some(Outcome::Success(entry)) => entry.value.and_then(|value| value.kind),
            Some(Outcome::Error(error)) if error.code == Code::NotFound as i32 => None,
            other => panic!("reading {key} failed: {other:?}"),
        }
    }

    async fn read_user(&self, uri: &str, key: &str) -> Option<String> {
        match self.read_value(uri, key, Some(SYSTEM_NAMESPACE)).await {
            Some(Kind::StringValue(user_id)) => Some(user_id),
            None => None,
            other => panic!("{key} is not a string: {other:?}"),
        }
    }

    async fn read_seconds(&self, uri: &str, key: &str, namespace: Option<&str>) -> Option<f64> {
        match self.read_value(uri, key, namespace).await {
            Some(Kind::NumberValue(seconds)) => Some(seconds),
            None => None,
            other => panic!("{key} is not a number: {other:?}"),
        }
    }

    async fn read_created_timestamp(&self, uri: &str) -> Option<f64> {
        self.read_seconds(uri, "created_timestamp", None).await
    }

    async fn read_modified_timestamp(&self, uri: &str) -> Option<f64> {
        self.read_seconds(uri, "modified_timestamp", Some(SYSTEM_NAMESPACE))
            .await
    }

    /// Write random content in the request body.
    async fn write(&self, request: Request<WriteParameters>) {
        let (params, headers) = request.into_parts();
        let content = get_random_bytes(CONTENT_SIZE);
        let requests = Box::pin(stream! {
            yield WriteRequest { write_request_type: Some(WriteRequestType::Params(params)) };
            yield WriteRequest { write_request_type: Some(WriteRequestType::Chunk(Chunk { chunk: content })) };
        });

        let mut responses = self
            .fileobject_client()
            .await
            .write(tonic::Request::from(
                Request::from_parts(requests, headers).with_default_headers(),
            ))
            .await
            .expect("write failed")
            .into_inner();
        while let Some(response) = responses.try_next().await.expect("write failed") {
            if let Some(WriteResponseType::ResourceInfo(_)) = response.write_response_type {
                return;
            }
        }

        panic!("write ended without a resource info");
    }

    async fn create_folder(&self, request: Request<CreateFolderRequest>) {
        self.filefolder_client()
            .await
            .create_folder(into_grpc_request(request))
            .await
            .expect("create_folder failed");
    }

    async fn delete_folder(&self, request: Request<DeleteFolderRequest>) {
        self.filefolder_client()
            .await
            .delete_folder(into_grpc_request(request))
            .await
            .expect("delete_folder failed");
    }
}

#[fixture]
#[once]
fn service() -> AttributedService {
    AttributedService(
        Service::builder()
            .enable_s3(true)
            .enable_postgres_metadata()
            .enable_resource_attribution()
            .start(),
    )
}

#[fixture]
#[once]
fn unattributed_service() -> AttributedService {
    AttributedService(Service::builder().enable_s3(true).enable_postgres_metadata().start())
}

fn now_seconds() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .expect("clock before epoch")
        .as_secs_f64()
}

fn assert_recent(timestamp: f64, not_before: f64) {
    let upper = now_seconds();
    assert!(
        timestamp >= not_before && timestamp <= upper,
        "timestamp {timestamp} is not within [{not_before}, {upper}]"
    );
}

fn write_parameters(uri: &str) -> Request<WriteParameters> {
    Request::from(WriteParameters {
        destination_resource_address: uri.to_owned(),
        data_object_size: CONTENT_SIZE as u64,
        upload_preference: Some(UploadPreference::Body.into()),
        ..Default::default()
    })
}

fn folder_address(uri: String) -> Option<FolderAddress> {
    Some(FolderAddress { uri })
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_write_records_creator_and_modifier(service: &AttributedService) {
    let uri = service.object_uri();
    let before = now_seconds();

    service.write(write_parameters(&uri).user_id("alice")).await;

    assert_eq!(service.read_user(&uri, "created_by").await.as_deref(), Some("alice"));
    assert_eq!(service.read_user(&uri, "modified_by").await.as_deref(), Some("alice"));
    assert_recent(
        service.read_modified_timestamp(&uri).await.expect("modified_timestamp"),
        before,
    );
    assert_recent(
        service.read_created_timestamp(&uri).await.expect("created_timestamp"),
        before,
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_overwrite_keeps_creator_and_updates_modifier(service: &AttributedService) {
    let uri = service.object_uri();
    service.write(write_parameters(&uri).user_id("alice")).await;
    let created = service.read_created_timestamp(&uri).await.expect("created_timestamp");
    let before = now_seconds();

    service.write(write_parameters(&uri).user_id("bob")).await;

    assert_eq!(service.read_user(&uri, "created_by").await.as_deref(), Some("alice"));
    assert_eq!(service.read_user(&uri, "modified_by").await.as_deref(), Some("bob"));
    assert_eq!(service.read_created_timestamp(&uri).await, Some(created));
    assert_recent(
        service.read_modified_timestamp(&uri).await.expect("modified_timestamp"),
        before,
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_write_without_user_id_removes_modifier(service: &AttributedService) {
    let uri = service.object_uri();
    service.write(write_parameters(&uri).user_id("alice")).await;
    let before = now_seconds();

    service.write(write_parameters(&uri)).await;

    assert_eq!(service.read_user(&uri, "created_by").await.as_deref(), Some("alice"));
    assert_eq!(service.read_user(&uri, "modified_by").await, None);
    assert_recent(
        service.read_modified_timestamp(&uri).await.expect("modified_timestamp"),
        before,
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_copy_records_attribution_on_destination(service: &AttributedService) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::CopyRequest;

    let source = service.object_uri();
    let destination = service.object_uri();
    service.write(write_parameters(&source).user_id("alice")).await;
    let before = now_seconds();

    service
        .fileobject_client()
        .await
        .copy(into_grpc_request(
            Request::from(CopyRequest {
                source_resource_address: source.clone(),
                destination_resource_address: destination.clone(),
                ..Default::default()
            })
            .user_id("bob"),
        ))
        .await
        .expect("copy failed");

    assert_eq!(
        service.read_user(&destination, "created_by").await.as_deref(),
        Some("bob")
    );
    assert_eq!(
        service.read_user(&destination, "modified_by").await.as_deref(),
        Some("bob")
    );
    assert_eq!(
        service.read_user(&source, "modified_by").await.as_deref(),
        Some("alice")
    );
    assert_recent(
        service
            .read_created_timestamp(&destination)
            .await
            .expect("created_timestamp"),
        before,
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_move_records_attribution_on_destination(service: &AttributedService) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::MoveRequest;

    let source = service.object_uri();
    let destination = service.object_uri();
    service.write(write_parameters(&source).user_id("alice")).await;
    let before = now_seconds();

    service
        .fileobject_client()
        .await
        .r#move(into_grpc_request(
            Request::from(MoveRequest {
                source_resource_address: source.clone(),
                destination_resource_address: destination.clone(),
                ..Default::default()
            })
            .user_id("bob"),
        ))
        .await
        .expect("move failed");

    assert_eq!(
        service.read_user(&destination, "created_by").await.as_deref(),
        Some("bob")
    );
    assert_eq!(
        service.read_user(&destination, "modified_by").await.as_deref(),
        Some("bob")
    );
    assert_eq!(service.read_user(&source, "created_by").await, None);
    assert_eq!(service.read_user(&source, "modified_by").await, None);
    assert_eq!(service.read_created_timestamp(&source).await, None);
    assert_recent(
        service
            .read_created_timestamp(&destination)
            .await
            .expect("created_timestamp"),
        before,
    );
}

#[rstest]
#[case::without_trailing_slash("")]
#[case::with_trailing_slash("/")]
#[test_log::test(tokio::test)]
async fn test_create_folder_records_creator_and_modifier(
    service: &AttributedService,
    #[case] maybe_trailing_slash: &str,
) {
    let folder_uri = service.folder_uri();
    let uri = format!("{folder_uri}/");
    let request_uri = format!("{folder_uri}{maybe_trailing_slash}");
    let before = now_seconds();

    service
        .create_folder(
            Request::from(CreateFolderRequest {
                folder: folder_address(request_uri),
            })
            .user_id("alice"),
        )
        .await;

    assert_eq!(service.read_user(&uri, "created_by").await.as_deref(), Some("alice"));
    assert_eq!(service.read_user(&uri, "modified_by").await.as_deref(), Some("alice"));
    assert_recent(
        service.read_modified_timestamp(&uri).await.expect("modified_timestamp"),
        before,
    );
    assert_recent(
        service.read_created_timestamp(&uri).await.expect("created_timestamp"),
        before,
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_removes_attribution(service: &AttributedService) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::DeleteRequest;

    let uri = service.object_uri();
    service.write(write_parameters(&uri).user_id("alice")).await;
    assert_eq!(service.read_user(&uri, "created_by").await.as_deref(), Some("alice"));
    assert!(service.read_modified_timestamp(&uri).await.is_some());

    service
        .fileobject_client()
        .await
        .delete(into_grpc_request(DeleteRequest {
            resource_address: uri.clone(),
            ..Default::default()
        }))
        .await
        .expect("delete failed");

    assert_eq!(service.read_user(&uri, "created_by").await, None);
    assert_eq!(service.read_user(&uri, "modified_by").await, None);
    assert_eq!(service.read_modified_timestamp(&uri).await, None);
    assert_eq!(service.read_created_timestamp(&uri).await, None);
}

#[rstest]
#[case::without_trailing_slash("")]
#[case::with_trailing_slash("/")]
#[test_log::test(tokio::test)]
async fn test_delete_folder_removes_attribution(service: &AttributedService, #[case] maybe_trailing_slash: &str) {
    let folder_uri = service.folder_uri();
    let uri = format!("{folder_uri}/");
    let request_uri = format!("{folder_uri}{maybe_trailing_slash}");
    service
        .create_folder(
            Request::from(CreateFolderRequest {
                folder: folder_address(uri.clone()),
            })
            .user_id("alice"),
        )
        .await;
    assert_eq!(service.read_user(&uri, "created_by").await.as_deref(), Some("alice"));
    assert!(service.read_modified_timestamp(&uri).await.is_some());

    service
        .delete_folder(Request::from(DeleteFolderRequest {
            folder: folder_address(request_uri),
        }))
        .await;

    assert_eq!(service.read_user(&uri, "created_by").await, None);
    assert_eq!(service.read_user(&uri, "modified_by").await, None);
    assert_eq!(service.read_modified_timestamp(&uri).await, None);
    assert_eq!(service.read_created_timestamp(&uri).await, None);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_nothing_is_recorded_when_attribution_is_disabled(unattributed_service: &AttributedService) {
    let service = unattributed_service;
    let uri = service.object_uri();

    service.write(write_parameters(&uri).user_id("alice")).await;

    assert_eq!(service.read_user(&uri, "created_by").await, None);
    assert_eq!(service.read_user(&uri, "modified_by").await, None);
    assert_eq!(service.read_modified_timestamp(&uri).await, None);
    assert_eq!(service.read_created_timestamp(&uri).await, None);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_enabling_attribution_records_first_overwriter_as_creator(
    service: &AttributedService,
    unattributed_service: &AttributedService,
) {
    let uri = service.object_uri();
    unattributed_service
        .write(write_parameters(&uri).user_id("alice"))
        .await;
    assert_eq!(service.read_created_timestamp(&uri).await, None);
    let before = now_seconds();

    service.write(write_parameters(&uri).user_id("bob")).await;

    assert_eq!(service.read_user(&uri, "created_by").await.as_deref(), Some("bob"));
    assert_eq!(service.read_user(&uri, "modified_by").await.as_deref(), Some("bob"));
    assert_recent(
        service.read_created_timestamp(&uri).await.expect("created_timestamp"),
        before,
    );
}
