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

//! The v1beta2 services route end to end through the storage-service stack. A layer that does not
//! override Copy or Move answers them with UNIMPLEMENTED. A metadata request reaches the metadata backend of the
//! endpoint of each of its locations, as the query counters of the backends show.

use async_stream::stream;
use futures::TryStreamExt;
use rstest::{fixture, rstest};
use serial_test::serial;
use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::{
    file_object_service_client::FileObjectServiceClient, read_response::ReplyType, write_request::WriteRequestType,
    write_response::WriteResponseType, Chunk, DownloadPreference, ReadRequest, ResourceInfo, StatRequest,
    UploadPreference, WriteParameters, WriteRequest,
};
use tonic::{transport::Channel, Code, Status};

use crate::common::{
    clients::{
        metadata::{types::v1beta2 as metadata_v1beta2, v1beta2::Client as MetadataV1beta2Client},
        utils::grpc::request_with_headers,
    },
    random::{get_random_bytes, get_random_path},
    service::Service,
    types::{Backend, Interface},
    url::UrlBuilder,
};

mod common;

const STALE_ETAG: &str = "\"deadbeef-not-the-etag\"";
/// The S3 endpoints of [`routed_service`], each bound to a metadata backend of its own.
const ROUTED_ENDPOINT_A: &str = "https://routed-a.example";
const ROUTED_ENDPOINT_B: &str = "https://routed-b.example";

#[fixture]
#[once]
fn service() -> Service {
    Service::builder()
        .enable_az(true)
        .enable_s3(true)
        .enable_postgres_metadata()
        .start()
}

/// A service with two S3 endpoints, each bound to a metadata backend of its own on a schema of its own.
#[fixture]
#[once]
fn routed_service() -> Service {
    use serde_json::json;

    use crate::common::env::get_env;

    let pg_env = get_env().unwrap_postgres();
    let s3_env = get_env().unwrap_s3();
    pg_env.create_schema("router_v1beta2_a");
    pg_env.create_schema("router_v1beta2_b");
    let endpoint = |metadata_backend: &str| {
        json!({
            "credentials": {
                "access_key": {
                    "access_key_id": &s3_env.access_key_id,
                    "secret_access_key": &s3_env.secret_access_key,
                },
            },
            "endpoint_url": s3_env.endpoint_url(),
            "addressing_style": "path",
            "metadata_backend": metadata_backend,
        })
    };
    let metadata_backend = |schema: &str| {
        json!({
            "postgres": {
                "host": pg_env.host,
                "port": pg_env.port,
                "dbname": pg_env.dbname,
                "schema": schema,
                "credentials": {
                    "password": {
                        "user": pg_env.user,
                        "password": pg_env.password,
                    },
                },
            },
        })
    };

    Service::start_with_config(json!({
        "rest": {
            "addr": "0.0.0.0",
            "port": 0,
        },
        "grpc": {
            "addr": "0.0.0.0",
            "port": 0,
        },
        "storage": {
            "s3": {
                "endpoints": {
                    ROUTED_ENDPOINT_A: endpoint("metadata-a"),
                    ROUTED_ENDPOINT_B: endpoint("metadata-b"),
                },
            },
        },
        "metadata": {
            "metadata-a": metadata_backend("router_v1beta2_a"),
            "metadata-b": metadata_backend("router_v1beta2_b"),
        },
    }))
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_write_reports_address_and_etag(
    service: &Service,
    #[values(Backend::Azure, Backend::S3)] backend: Backend,
) {
    let mut client = fileobject_client(service).await;
    let address = service.url_builder(backend).path(get_random_path()).to_string();

    let written = write_random(&mut client, &address).await;

    assert_eq!(written.resource_address, address);
    assert!(!written.etag.is_empty());
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_stat_reports_address_and_etag(
    service: &Service,
    #[values(Backend::Azure, Backend::S3)] backend: Backend,
) {
    let mut client = fileobject_client(service).await;
    let address = service.url_builder(backend).path(get_random_path()).to_string();
    let written = write_random(&mut client, &address).await;

    let statted = stat(&mut client, &address).await.expect("stat failed");

    assert_eq!(statted.resource_address, address);
    assert_eq!(statted.etag, written.etag);
    assert_eq!(
        statted.metadata.expect("metadata is missing").data_object_size,
        Some(32)
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_read_with_the_current_etag(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    let mut client = fileobject_client(service).await;
    let address = service.url_builder(backend).path(get_random_path()).to_string();
    let written = write_random(&mut client, &address).await;

    let info = read(&mut client, &address, &written.etag)
        .await
        .expect("a read with the current etag failed");

    assert_eq!(info.resource_address, address);
    assert_eq!(info.etag, written.etag);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_read_stale_etag_is_rejected(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    let mut client = fileobject_client(service).await;
    let address = service.url_builder(backend).path(get_random_path()).to_string();
    write_random(&mut client, &address).await;

    let status = read(&mut client, &address, STALE_ETAG)
        .await
        .expect_err("a read with a stale etag must fail");

    assert_eq!(status.code(), Code::FailedPrecondition);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_list_stat_reports_the_stat_address_and_etag(
    service: &Service,
    #[values(Backend::Azure, Backend::S3)] backend: Backend,
) {
    use storage_core_protos::nvidia::omniverse::storage::filefolder::v1beta2::{
        file_folder_service_client::FileFolderServiceClient, FolderAddress, ListStatRequest,
    };

    let mut client = fileobject_client(service).await;
    let mut folders = FileFolderServiceClient::new(service.grpc_channel().await);
    let folder = get_random_path();
    let address = service
        .url_builder(backend)
        .path(format!("{folder}/object"))
        .to_string();
    let written = write_random(&mut client, &address).await;
    let request = request_with_headers(ListStatRequest {
        folder: Some(FolderAddress {
            uri: service.url_builder(backend).path(&folder).to_string(),
        }),
    });

    let pages: Vec<_> = folders
        .list_stat(request)
        .await
        .expect("list stat failed")
        .into_inner()
        .try_collect()
        .await
        .expect("list stat failed");

    let entries: Vec<_> = pages.into_iter().flat_map(|page| page.entries).collect();
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0].resource_address, address);
    let info = entries[0].resource_info.as_ref().expect("resource info is missing");
    assert_eq!(info.resource_address, address);
    assert_eq!(info.etag, written.etag);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_copy(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::CopyRequest;

    let mut client = fileobject_client(service).await;
    let source = service.url_builder(backend).path(get_random_path()).to_string();
    let destination = service.url_builder(backend).path(get_random_path()).to_string();
    let written = write_random(&mut client, &source).await;
    let request = request_with_headers(CopyRequest {
        source_resource_address: source.clone(),
        destination_resource_address: destination.clone(),
        if_match_source_etag: Some(written.etag),
        destination_precondition: None,
    });

    let copied = client
        .copy(request)
        .await
        .expect("copy from address failed")
        .into_inner()
        .resource_info
        .expect("resource info is missing");

    assert_eq!(copied.resource_address, destination);
    let statted = stat(&mut client, &destination).await.expect("stat of the copy failed");
    assert_eq!(statted.etag, copied.etag);
    stat(&mut client, &source)
        .await
        .expect("stat of the copy source failed");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_move(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::MoveRequest;

    let mut client = fileobject_client(service).await;
    let source = service.url_builder(backend).path(get_random_path()).to_string();
    let destination = service.url_builder(backend).path(get_random_path()).to_string();
    write_random(&mut client, &source).await;
    let request = request_with_headers(MoveRequest {
        source_resource_address: source.clone(),
        destination_resource_address: destination.clone(),
        if_match_source_etag: None,
        destination_precondition: None,
    });

    let moved = client
        .r#move(request)
        .await
        .expect("move from address failed")
        .into_inner()
        .resource_info
        .expect("resource info is missing");

    assert_eq!(moved.resource_address, destination);
    let statted = stat(&mut client, &destination)
        .await
        .expect("stat of the move target failed");
    assert_eq!(statted.etag, moved.etag);
    let status = stat(&mut client, &source)
        .await
        .expect_err("the move source must be gone");
    assert_eq!(status.code(), Code::NotFound);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_copy_unknown_address_is_rejected(service: &Service) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::CopyRequest;

    let mut client = fileobject_client(service).await;
    let request = request_with_headers(CopyRequest {
        source_resource_address: "https://unknown/source".into(),
        destination_resource_address: "https://unknown/destination".into(),
        ..Default::default()
    });

    let status = client
        .copy(request)
        .await
        .expect_err("a copy between unknown addresses must fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_move_unknown_address_is_rejected(service: &Service) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::MoveRequest;

    let mut client = fileobject_client(service).await;
    let request = request_with_headers(MoveRequest {
        source_resource_address: "https://unknown/source".into(),
        destination_resource_address: "https://unknown/destination".into(),
        ..Default::default()
    });

    let status = client
        .r#move(request)
        .await
        .expect_err("a move between unknown addresses must fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_copy_across_backends_is_rejected(service: &Service) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::CopyRequest;

    let mut client = fileobject_client(service).await;
    let request = request_with_headers(CopyRequest {
        source_resource_address: service.url_builder(Backend::Azure).path(get_random_path()).to_string(),
        destination_resource_address: service.url_builder(Backend::S3).path(get_random_path()).to_string(),
        ..Default::default()
    });

    let status = client
        .copy(request)
        .await
        .expect_err("a copy across backends must fail");

    assert_eq!(status.code(), Code::Unimplemented);
    assert!(status.message().contains("copy between different storage backends"));
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_move_across_backends_is_rejected(service: &Service) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::MoveRequest;

    let mut client = fileobject_client(service).await;
    let request = request_with_headers(MoveRequest {
        source_resource_address: service.url_builder(Backend::Azure).path(get_random_path()).to_string(),
        destination_resource_address: service.url_builder(Backend::S3).path(get_random_path()).to_string(),
        ..Default::default()
    });

    let status = client
        .r#move(request)
        .await
        .expect_err("a move across backends must fail");

    assert_eq!(status.code(), Code::Unimplemented);
    assert!(status.message().contains("move between different storage backends"));
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_enumerate_versions_reports_addresses(
    service: &Service,
    #[values(Backend::Azure, Backend::S3)] backend: Backend,
) {
    use storage_core_protos::nvidia::omniverse::storage::versioning::v1beta2::{
        versioning_service_client::VersioningServiceClient, EnumerateVersionsRequest,
    };

    let mut client = fileobject_client(service).await;
    let mut versioning = VersioningServiceClient::new(service.grpc_channel().await);
    let address = service.url_builder(backend).path(get_random_path()).to_string();
    write_random(&mut client, &address).await;
    let request = request_with_headers(EnumerateVersionsRequest {
        resource_address: address.clone(),
    });

    let pages: Vec<_> = versioning
        .enumerate_versions(request)
        .await
        .expect("enumerate versions failed")
        .into_inner()
        .try_collect()
        .await
        .expect("enumerate versions failed");

    let versions: Vec<_> = pages
        .into_iter()
        .flat_map(|page| page.items)
        .map(|version| version.resource_info.expect("resource info is missing"))
        .collect();
    assert!(versions.iter().all(|version| version.resource_address == address));
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_create_folder_get_folder_mode_and_delete_folder(service: &Service) {
    use storage_core_protos::nvidia::omniverse::storage::filefolder::v1beta2::{
        file_folder_service_client::FileFolderServiceClient, CreateFolderRequest, DeleteFolderRequest, FolderAddress,
        FolderMode, GetFolderModeRequest,
    };

    let mut folders = FileFolderServiceClient::new(service.grpc_channel().await);
    let folder = || {
        Some(FolderAddress {
            uri: service
                .s3_url_builder()
                .path(format!("{}/", get_random_path()))
                .to_string(),
        })
    };
    let created = folder();

    folders
        .create_folder(request_with_headers(CreateFolderRequest {
            folder: created.clone(),
        }))
        .await
        .expect("create folder failed");
    let folder_mode = folders
        .get_folder_mode(request_with_headers(GetFolderModeRequest {
            folder: created.clone(),
        }))
        .await
        .expect("get folder mode failed")
        .into_inner()
        .folder_mode;
    folders
        .delete_folder(request_with_headers(DeleteFolderRequest { folder: created }))
        .await
        .expect("delete folder failed");

    assert_ne!(folder_mode, FolderMode::Unspecified as i32);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_create_folder_without_folder_is_rejected(service: &Service) {
    use storage_core_protos::nvidia::omniverse::storage::filefolder::v1beta2::{
        file_folder_service_client::FileFolderServiceClient, CreateFolderRequest,
    };

    let status = FileFolderServiceClient::new(service.grpc_channel().await)
        .create_folder(request_with_headers(CreateFolderRequest { folder: None }))
        .await
        .expect_err("create folder without a folder must fail");

    assert_eq!(status.code(), Code::InvalidArgument);
}

/// A get of metadata reaches the metadata backend of the endpoint of its locations, whatever their kind, and no other.
#[rstest]
#[case::endpoint_a(ROUTED_ENDPOINT_A, RoutedBackendCalls { metadata_a: 1, metadata_b: 0 })]
#[case::endpoint_b(ROUTED_ENDPOINT_B, RoutedBackendCalls { metadata_a: 0, metadata_b: 1 })]
#[serial(routed_service)]
#[test_log::test(tokio::test)]
async fn test_metadata_v1beta2_get_reaches_the_metadata_backend_of_its_endpoint(
    routed_service: &Service,
    #[case] endpoint: &str,
    #[case] expected_calls: RoutedBackendCalls,
) {
    let client = routed_service.metadata_v1beta2_client(Interface::Grpc).await;
    let calls_before = RoutedBackendCalls::scrape(routed_service, "query_metadata_batch").await;

    get_metadata_v1beta2(&client, "key", routed_locations(endpoint).into()).await;

    assert_eq!(
        RoutedBackendCalls::scrape(routed_service, "query_metadata_batch").await,
        calls_before.plus(expected_calls)
    );
}

/// A write of metadata reaches the metadata backend of the endpoint of its locations, whatever their kind, and no
/// other.
#[rstest]
#[case::endpoint_a(ROUTED_ENDPOINT_A, RoutedBackendCalls { metadata_a: 1, metadata_b: 0 })]
#[case::endpoint_b(ROUTED_ENDPOINT_B, RoutedBackendCalls { metadata_a: 0, metadata_b: 1 })]
#[serial(routed_service)]
#[test_log::test(tokio::test)]
async fn test_metadata_v1beta2_update_reaches_the_metadata_backend_of_its_endpoint(
    routed_service: &Service,
    #[case] endpoint: &str,
    #[case] expected_calls: RoutedBackendCalls,
) {
    let client = routed_service.metadata_v1beta2_client(Interface::Grpc).await;
    let [resource, content, folder] = routed_locations(endpoint);
    let calls_before = RoutedBackendCalls::scrape(routed_service, "write_entry").await;

    update_metadata_v1beta2(
        &client,
        vec![
            (resource, "key", "value"),
            (content, "key", "value"),
            (folder, "key", "value"),
        ],
    )
    .await;

    assert_eq!(
        RoutedBackendCalls::scrape(routed_service, "write_entry").await,
        calls_before.plus(expected_calls)
    );
}

/// A delete of metadata reaches the metadata backend of the endpoint of its locations, whatever their kind, and no
/// other.
#[rstest]
#[case::endpoint_a(ROUTED_ENDPOINT_A, RoutedBackendCalls { metadata_a: 1, metadata_b: 0 })]
#[case::endpoint_b(ROUTED_ENDPOINT_B, RoutedBackendCalls { metadata_a: 0, metadata_b: 1 })]
#[serial(routed_service)]
#[test_log::test(tokio::test)]
async fn test_metadata_v1beta2_delete_reaches_the_metadata_backend_of_its_endpoint(
    routed_service: &Service,
    #[case] endpoint: &str,
    #[case] expected_calls: RoutedBackendCalls,
) {
    let client = routed_service.metadata_v1beta2_client(Interface::Grpc).await;
    let calls_before = RoutedBackendCalls::scrape(routed_service, "delete_entry").await;

    delete_metadata_v1beta2(&client, "key", routed_locations(endpoint).into()).await;

    assert_eq!(
        RoutedBackendCalls::scrape(routed_service, "delete_entry").await,
        calls_before.plus(expected_calls)
    );
}

/// A query of metadata reaches the metadata backend of the endpoint of its location and no other.
#[rstest]
#[case::endpoint_a(ROUTED_ENDPOINT_A, RoutedBackendCalls { metadata_a: 1, metadata_b: 0 })]
#[case::endpoint_b(ROUTED_ENDPOINT_B, RoutedBackendCalls { metadata_a: 0, metadata_b: 1 })]
#[serial(routed_service)]
#[test_log::test(tokio::test)]
async fn test_metadata_v1beta2_query_reaches_the_metadata_backend_of_its_endpoint(
    routed_service: &Service,
    #[case] endpoint: &str,
    #[case] expected_calls: RoutedBackendCalls,
) {
    use crate::common::clients::metadata::types::v1beta2::{ResourceLocation, ResourceLocationExt as _};

    let client = routed_service.metadata_v1beta2_client(Interface::Grpc).await;
    let location = ResourceLocation::content_at_resource_address(
        format!("{endpoint}/{}?version-id=v1", get_random_path()),
        "\"e1\"",
    );
    let calls_before = RoutedBackendCalls::scrape(routed_service, "query_all_metadata_for_resource").await;

    query_metadata_v1beta2(&client, location).await;

    assert_eq!(
        RoutedBackendCalls::scrape(routed_service, "query_all_metadata_for_resource").await,
        calls_before.plus(expected_calls)
    );
}

/// A get of a batch whose entries are at the endpoints of both metadata backends reaches each backend once, whatever
/// the kind of the locations of its entries.
#[rstest]
#[serial(routed_service)]
#[test_log::test(tokio::test)]
async fn test_metadata_v1beta2_get_batch_reaches_the_metadata_backend_of_each_entry(routed_service: &Service) {
    let client = routed_service.metadata_v1beta2_client(Interface::Grpc).await;
    let [resource_a, content_a, folder_a] = routed_locations(ROUTED_ENDPOINT_A);
    let [resource_b, content_b, folder_b] = routed_locations(ROUTED_ENDPOINT_B);
    let calls_before = RoutedBackendCalls::scrape(routed_service, "query_metadata_batch").await;

    get_metadata_v1beta2(
        &client,
        "key",
        vec![resource_a, resource_b, content_a, content_b, folder_a, folder_b],
    )
    .await;

    assert_eq!(
        RoutedBackendCalls::scrape(routed_service, "query_metadata_batch").await,
        calls_before.plus(RoutedBackendCalls {
            metadata_a: 1,
            metadata_b: 1,
        })
    );
}

/// A write of a batch whose entries are at the endpoints of both metadata backends reaches each backend once, whatever
/// the kind of the locations of its entries.
#[rstest]
#[serial(routed_service)]
#[test_log::test(tokio::test)]
async fn test_metadata_v1beta2_update_batch_reaches_the_metadata_backend_of_each_entry(routed_service: &Service) {
    let client = routed_service.metadata_v1beta2_client(Interface::Grpc).await;
    let [resource_a, content_a, folder_a] = routed_locations(ROUTED_ENDPOINT_A);
    let [resource_b, content_b, folder_b] = routed_locations(ROUTED_ENDPOINT_B);
    let calls_before = RoutedBackendCalls::scrape(routed_service, "write_entry").await;

    update_metadata_v1beta2(
        &client,
        vec![
            (resource_a, "key", "a"),
            (resource_b, "key", "b"),
            (content_a, "key", "a"),
            (content_b, "key", "b"),
            (folder_a, "key", "a"),
            (folder_b, "key", "b"),
        ],
    )
    .await;

    assert_eq!(
        RoutedBackendCalls::scrape(routed_service, "write_entry").await,
        calls_before.plus(RoutedBackendCalls {
            metadata_a: 1,
            metadata_b: 1,
        })
    );
}

/// A delete of a batch whose entries are at the endpoints of both metadata backends reaches each backend once,
/// whatever the kind of the locations of its entries.
#[rstest]
#[serial(routed_service)]
#[test_log::test(tokio::test)]
async fn test_metadata_v1beta2_delete_batch_reaches_the_metadata_backend_of_each_entry(routed_service: &Service) {
    let client = routed_service.metadata_v1beta2_client(Interface::Grpc).await;
    let [resource_a, content_a, folder_a] = routed_locations(ROUTED_ENDPOINT_A);
    let [resource_b, content_b, folder_b] = routed_locations(ROUTED_ENDPOINT_B);
    let calls_before = RoutedBackendCalls::scrape(routed_service, "delete_entry").await;

    delete_metadata_v1beta2(
        &client,
        "key",
        vec![resource_a, resource_b, content_a, content_b, folder_a, folder_b],
    )
    .await;

    assert_eq!(
        RoutedBackendCalls::scrape(routed_service, "delete_entry").await,
        calls_before.plus(RoutedBackendCalls {
            metadata_a: 1,
            metadata_b: 1,
        })
    );
}

impl Service {
    pub fn url_builder(&self, backend: Backend) -> UrlBuilder {
        match backend {
            Backend::Azure => self.az_url_builder(),
            Backend::S3 => self.s3_url_builder(),
        }
    }
}

async fn fileobject_client(service: &Service) -> FileObjectServiceClient<Channel> {
    FileObjectServiceClient::new(service.grpc_channel().await)
}

async fn write_random(client: &mut FileObjectServiceClient<Channel>, address: &str) -> ResourceInfo {
    write_content(client, address, get_random_bytes(32)).await
}

async fn write_content(
    client: &mut FileObjectServiceClient<Channel>,
    address: &str,
    content: bytes::Bytes,
) -> ResourceInfo {
    let params = WriteParameters {
        destination_resource_address: address.to_owned(),
        data_object_size: content.len() as u64,
        upload_preference: Some(UploadPreference::Body.into()),
        ..Default::default()
    };
    let requests = Box::pin(stream! {
        yield WriteRequest { write_request_type: Some(WriteRequestType::Params(params)) };
        yield WriteRequest { write_request_type: Some(WriteRequestType::Chunk(Chunk { chunk: content })) };
    });

    let mut responses = client
        .write(request_with_headers(requests))
        .await
        .expect("object write failed")
        .into_inner();
    while let Some(response) = responses.try_next().await.expect("object write failed") {
        if let Some(WriteResponseType::ResourceInfo(resource_info)) = response.write_response_type {
            return resource_info;
        }
    }

    panic!("resource info is missing from the write response");
}

async fn stat(client: &mut FileObjectServiceClient<Channel>, address: &str) -> Result<ResourceInfo, Status> {
    let response = client
        .stat(request_with_headers(StatRequest {
            resource_address: address.to_owned(),
        }))
        .await?;

    Ok(response.into_inner().resource_info.expect("resource info is missing"))
}

/// Reads `address` conditionally on `if_match_etag` and returns the resource info the read starts with.
async fn read(
    client: &mut FileObjectServiceClient<Channel>,
    address: &str,
    if_match_etag: &str,
) -> Result<ResourceInfo, Status> {
    let mut responses = client
        .read(request_with_headers(ReadRequest {
            resource_address: address.to_owned(),
            download_preference: Some(DownloadPreference::Body.into()),
            if_match_etag: Some(if_match_etag.to_owned()),
        }))
        .await?
        .into_inner();
    let first = responses.try_next().await?.expect("the read returned no message");
    let Some(ReplyType::ResourceInfo(resource_info)) = first.reply_type else {
        panic!("the read must start with the resource info");
    };

    Ok(resource_info)
}

/// Writes each of `entries`, a location with a key and a value, through metadata v1beta2 in one batch and returns the
/// etag of each written value, in request order.
async fn update_metadata_v1beta2(
    client: &MetadataV1beta2Client,
    entries: Vec<(metadata_v1beta2::ResourceLocation, &str, &str)>,
) -> Vec<String> {
    use metadata_v1beta2::{
        update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest, UpdateMetadataBatchRequestEntry,
    };

    client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: entries
                .into_iter()
                .map(|(location, key, value)| UpdateMetadataBatchRequestEntry {
                    resource_location: Some(location),
                    user_metadata_key: key.into(),
                    user_metadata: Some(string_value(value)),
                    expected_etag: None,
                    namespace: None,
                })
                .collect(),
        })
        .await
        .expect("update metadata failed")
        .results
        .into_iter()
        .map(|entry| match entry.outcome {
            Some(Outcome::Success(success)) => success.etag,
            outcome => panic!("update metadata failed: {outcome:?}"),
        })
        .collect()
}

/// Gets `key` of each of `locations` through metadata v1beta2, in request order.
async fn get_metadata_v1beta2(
    client: &MetadataV1beta2Client,
    key: &str,
    locations: Vec<metadata_v1beta2::ResourceLocation>,
) -> Vec<metadata_v1beta2::GetMetadataBatchResponseEntry> {
    use metadata_v1beta2::{GetMetadataBatchRequest, GetMetadataBatchRequestEntry};

    client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: locations
                .into_iter()
                .map(|location| GetMetadataBatchRequestEntry {
                    resource_location: Some(location),
                    user_metadata_key: key.into(),
                    namespace: None,
                })
                .collect(),
        })
        .await
        .expect("get metadata failed")
        .results
}

/// Queries the metadata of `location` through metadata v1beta2, sorted by key.
async fn query_metadata_v1beta2(
    client: &MetadataV1beta2Client,
    location: metadata_v1beta2::ResourceLocation,
) -> Vec<metadata_v1beta2::QueryMetadataResponseEntry> {
    use metadata_v1beta2::QueryMetadataRequest;

    client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(location),
            namespace: None,
        })
        .await
        .expect("query metadata failed")
        .results
}

/// A resource address, the content at a versioned resource address and a folder address at `endpoint`.
fn routed_locations(endpoint: &str) -> [metadata_v1beta2::ResourceLocation; 3] {
    use metadata_v1beta2::{ResourceLocation, ResourceLocationExt as _};

    [
        ResourceLocation::resource_address(format!("{endpoint}/{}", get_random_path())),
        ResourceLocation::content_at_resource_address(
            format!("{endpoint}/{}?version-id=v1", get_random_path()),
            "\"e1\"",
        ),
        ResourceLocation::folder_address(format!("{endpoint}/{}/", get_random_path())),
    ]
}

/// How many times the metadata backends of [`routed_service`] ran a query.
#[derive(Debug, PartialEq)]
struct RoutedBackendCalls {
    /// The calls of `metadata-a`, the metadata backend of [`ROUTED_ENDPOINT_A`].
    metadata_a: u64,
    /// The calls of `metadata-b`, the metadata backend of [`ROUTED_ENDPOINT_B`].
    metadata_b: u64,
}

impl RoutedBackendCalls {
    /// Returns how many times the metadata backends of `service` ran `query`.
    async fn scrape(service: &Service, query: &str) -> Self {
        use crate::common::metrics::UnwrapValueExt as _;

        let samples = service.metrics_client().scrape().await.samples;
        let calls = |backend: &str| {
            samples
                .iter()
                .filter(|sample| {
                    sample.metric == "storage_postgres_metadata_query_latency_count"
                        && sample.labels.get("query") == Some(query)
                        && sample.labels.get("backend") == Some(backend)
                })
                .map(|sample| sample.unwrap_value())
                .sum()
        };

        Self {
            metadata_a: calls("metadata-a"),
            metadata_b: calls("metadata-b"),
        }
    }

    /// Returns these calls with `calls` more of each backend: the counts of calls never decrease.
    fn plus(&self, calls: Self) -> Self {
        Self {
            metadata_a: self.metadata_a + calls.metadata_a,
            metadata_b: self.metadata_b + calls.metadata_b,
        }
    }
}

/// Deletes `key` of each of `locations` through metadata v1beta2, in request order.
async fn delete_metadata_v1beta2(
    client: &MetadataV1beta2Client,
    key: &str,
    locations: Vec<metadata_v1beta2::ResourceLocation>,
) -> Vec<metadata_v1beta2::DeleteMetadataBatchResponseEntry> {
    use metadata_v1beta2::{DeleteMetadataBatchRequest, DeleteMetadataBatchRequestEntry};

    client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: locations
                .into_iter()
                .map(|location| DeleteMetadataBatchRequestEntry {
                    resource_location: Some(location),
                    user_metadata_key: key.into(),
                    expected_etag: None,
                    namespace: None,
                })
                .collect(),
        })
        .await
        .expect("delete metadata failed")
        .results
}

#[track_caller]
fn assert_unsupported_address_status(status: Status) {
    assert_eq!(status.code(), Code::InvalidArgument);
    assert!(status.message().contains("resource address is not supported"));
}

fn string_value(value: impl Into<String>) -> storage_service_protos::google::protobuf::Value {
    use storage_service_protos::google::protobuf::{value::Kind, Value};

    Value {
        kind: Some(Kind::StringValue(value.into())),
    }
}
