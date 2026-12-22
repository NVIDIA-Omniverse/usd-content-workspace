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

use std::future::Future;

use futures::{Stream, TryStreamExt};
use rstest::{fixture, rstest};
use tonic::{Code, Status};

use crate::common::{
    clients::fileobject::types::v1alpha::UnwrapIdentityExt,
    random::{get_random_bytes, get_random_path},
    service::Service,
    types::{Backend, Interface},
    url::UrlBuilder,
};

mod common;

#[fixture]
#[once]
fn service() -> Service {
    Service::builder()
        .enable_az(true)
        .enable_s3(true)
        .enable_postgres_metadata()
        .start()
}

const VISIBLE_ENDPOINT: &str = "https://visible.s3.us-west-2.amazonaws.com";
const UNLISTED_ENDPOINT: &str = "https://unlisted.s3.us-west-2.amazonaws.com";
const HIDDEN_ENDPOINT: &str = "https://hidden.s3.us-west-2.amazonaws.com";

/// Start a service with three fictional endpoints exercising every visibility
/// flag. The buckets are never accessed: the listings only reflect the
/// configuration.
fn start_visibility_service() -> Service {
    use serde_json::json;

    let credentials = json!({
        "access_key": {
            "access_key_id": "unused",
            "secret_access_key": "unused",
        },
    });

    Service::start_with_config(json!({
        "storage": {
            "azure_blob": { "enabled": false },
            "s3": {
                "endpoints": {
                    VISIBLE_ENDPOINT: { "credentials": &credentials },
                    UNLISTED_ENDPOINT: {
                        "credentials": &credentials,
                        "list_in_top_level_addresses": false,
                    },
                    HIDDEN_ENDPOINT: {
                        "credentials": &credentials,
                        "list_in_routes": false,
                    },
                },
            },
        },
        "rest": { "addr": "0.0.0.0", "port": 0 },
        "grpc": { "addr": "0.0.0.0", "port": 0 },
    }))
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_stat(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    use common::clients::fileobject::types::v1alpha::StatRequest;

    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;
    let address = service.url_builder(backend).path(&path).to_string();

    // Create an object.
    fileobject_client
        .write_random_object(&address, 32)
        .await
        .expect("object write failed");

    // Stat the object. The returned identity must belong to the object created above.
    let stat_response = fileobject_client
        .stat(StatRequest {
            resource_address: address.clone(),
        })
        .await
        .expect("stat failed");
    let resource_info = stat_response.resource_info.expect("resource info is missing");

    let resource_identity = resource_info
        .resource_identity
        .expect("resource identity is missing")
        .encoded_identity;
    assert_identity_belongs_to_address(resource_identity, address);

    let metadata = resource_info.metadata.expect("metadata is missing");
    assert_eq!(metadata.data_object_size, Some(32));
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_stat_unknown(service: &Service) {
    use common::clients::fileobject::types::v1alpha::StatRequest;

    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;
    let status = fileobject_client
        .stat(StatRequest {
            resource_address: "https://unknown".into(),
        })
        .await
        .expect_err("stat is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_read(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    // Create an object.
    let address = service.url_builder(backend).path(path).to_string();
    let (resource_info, content) = fileobject_client
        .write_random_object(address, 32)
        .await
        .expect("object write failed");

    // Read the object. The returned content must match.
    let (_, read_content) = fileobject_client
        .read_object(resource_info.unwrap_identity())
        .await
        .expect("object read failed");

    assert_eq!(read_content, content);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_read_unknown(service: &Service) {
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    let status = fileobject_client
        .read_object("https://unknown")
        .await
        .expect_err("read is expected to fail");

    assert_unsupported_identity_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_read_from_address(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    // Write an object.
    let address = service.url_builder(backend).path(path).to_string();
    let (_, content) = fileobject_client
        .write_random_object(&address, 32)
        .await
        .expect("object write failed");

    // Read the object. The returned content must match.
    let (_, read_content) = fileobject_client
        .read_object_from_address(address)
        .await
        .expect("object read failed");

    assert_eq!(read_content, content);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_read_from_address_unknown(service: &Service) {
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    let status = fileobject_client
        .read_object_from_address("https://unknown")
        .await
        .expect_err("read from address is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_write_direct(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    use common::clients::fileobject::types::v1alpha::{UploadPreference, WriteParameters};

    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    let (_, preference) = fileobject_client
        .write_object(
            WriteParameters {
                destination_resource_address: service.url_builder(backend).path(path).to_string(),
                data_object_size: 32,
                upload_preference: Some(UploadPreference::Body as i32),
                ..Default::default()
            },
            get_random_bytes(32),
        )
        .await
        .expect("object write failed");

    assert_eq!(preference, UploadPreference::Body);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_write_redirect(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    use common::clients::fileobject::types::v1alpha::{UploadPreference, WriteParameters};

    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    let (_, preference) = fileobject_client
        .write_object(
            WriteParameters {
                destination_resource_address: service.url_builder(backend).path(path).to_string(),
                data_object_size: 32,
                upload_preference: Some(UploadPreference::Redirect as i32),
                ..Default::default()
            },
            get_random_bytes(32),
        )
        .await
        .expect("object write failed");

    assert_eq!(preference, UploadPreference::Redirect);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_write_multipart(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    use common::clients::fileobject::types::v1alpha::{UploadPreference, WriteParameters};

    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    let (_, preference) = fileobject_client
        .write_object(
            WriteParameters {
                destination_resource_address: service.url_builder(backend).path(path).to_string(),
                data_object_size: 512 * 1024,
                upload_preference: Some(UploadPreference::Multipart as i32),
                ..Default::default()
            },
            get_random_bytes(512 * 1024),
        )
        .await
        .expect("object write failed");

    assert_eq!(preference, UploadPreference::Multipart);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_direct_write_unknown(service: &Service) {
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    let status = fileobject_client
        .write_random_object("https://unknown", 32)
        .await
        .expect_err("write is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_complete_redirect_write_unknown(service: &Service) {
    use common::clients::fileobject::types::v1alpha::CompleteRedirectUploadRequest;

    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    let status = fileobject_client
        .complete_redirect_upload(CompleteRedirectUploadRequest {
            destination_resource_address: "https://unsupported".into(),
            ..Default::default()
        })
        .await
        .expect_err("complete redirect upload is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_complete_multipart_write_unknown(service: &Service) {
    use common::clients::fileobject::types::v1alpha::CompleteMultipartUploadRequest;

    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    let status = fileobject_client
        .complete_multipart_upload(CompleteMultipartUploadRequest {
            destination_resource_address: "https://unsupported".into(),
            ..Default::default()
        })
        .await
        .expect_err("complete multipart upload is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_abort_multipart_write_unknown(service: &Service) {
    use common::clients::fileobject::types::v1alpha::AbortMultipartUploadRequest;

    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    let status = fileobject_client
        .abort_multipart_upload(AbortMultipartUploadRequest {
            destination_resource_address: "https://unsupported".into(),
            ..Default::default()
        })
        .await
        .expect_err("abort multipart upload is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_delete(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    use common::clients::fileobject::types::v1alpha::{DeleteRequest, StatRequest};

    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    // Create an object. We must be able to stat it.
    let address = service.url_builder(backend).path(&path).to_string();
    fileobject_client
        .write_random_object(&address, 32)
        .await
        .expect("object write failed");

    fileobject_client
        .stat(StatRequest {
            resource_address: address.clone(),
        })
        .await
        .expect("object stat failed");

    // Delete the object.
    fileobject_client
        .delete(DeleteRequest {
            resource_address: address.clone(),
            ..Default::default()
        })
        .await
        .expect("object delete failed");

    // Stat the object. The operation must finish with a "not found" status.
    let status = fileobject_client
        .stat(StatRequest {
            resource_address: address,
        })
        .await
        .expect_err("stat is expected to fail");

    assert_eq!(status.code(), Code::NotFound);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_delete_unknown(service: &Service) {
    use common::clients::fileobject::types::v1alpha::DeleteRequest;

    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    let status = fileobject_client
        .delete(DeleteRequest {
            resource_address: "https://unsupported".into(),
            ..Default::default()
        })
        .await
        .expect_err("delete is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_fetch_write_type_info(
    service: &Service,
    #[values(Backend::Azure, Backend::S3)] backend: Backend,
) {
    use common::clients::fileobject::types::v1alpha::FetchWriteTypeInfoRequest;

    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    fileobject_client
        .fetch_write_type_info(FetchWriteTypeInfoRequest {
            destination_resource_address: service.url_builder(backend).path(path).to_string(),
        })
        .await
        .expect("write type info fetch failed");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_fetch_write_type_info_unknown(service: &Service) {
    use common::clients::fileobject::types::v1alpha::FetchWriteTypeInfoRequest;

    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    let status = fileobject_client
        .fetch_write_type_info(FetchWriteTypeInfoRequest {
            destination_resource_address: "https://unsupported".into(),
        })
        .await
        .expect_err("fetch write type info is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_get_optimistic_locking_support(
    service: &Service,
    #[values(Backend::Azure, Backend::S3)] backend: Backend,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use common::clients::fileobject::types::v1alpha::{
        GetOptimisticLockingSupportRequest, GetOptimisticLockingSupportResponse,
    };

    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(interface).await;

    let response = fileobject_client
        .get_optimistic_locking_support(GetOptimisticLockingSupportRequest {
            resource_address: service.url_builder(backend).path(path).to_string(),
        })
        .await
        .expect("optimistic locking support query failed");

    let expected = match backend {
        // Azure supports every conditional operation.
        Backend::Azure => GetOptimisticLockingSupportResponse {
            supports_write: true,
            supports_delete: true,
            supports_copy: true,
            supports_move: true,
            supports_write_fail_if_exists: true,
            supports_copy_fail_if_exists: true,
            supports_move_fail_if_exists: true,
        },
        // The test S3 endpoint is a non-AWS S3-compatible server, for which only conditional
        // writes are reported.
        Backend::S3 => GetOptimisticLockingSupportResponse {
            supports_write: true,
            supports_delete: false,
            supports_copy: false,
            supports_move: false,
            supports_write_fail_if_exists: true,
            supports_copy_fail_if_exists: false,
            supports_move_fail_if_exists: false,
        },
    };
    assert_eq!(response, expected);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_get_optimistic_locking_support_unknown(
    service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use common::clients::fileobject::types::v1alpha::GetOptimisticLockingSupportRequest;

    let fileobject_client = service.fileobject_v1alpha_client(interface).await;

    let status = fileobject_client
        .get_optimistic_locking_support(GetOptimisticLockingSupportRequest {
            resource_address: "https://unsupported".into(),
        })
        .await
        .expect_err("optimistic locking support query is expected to fail");

    assert_eq!(status.code(), Code::InvalidArgument);
}

#[rstest]
#[test_log::test(tokio::test)]

async fn test_fileobject_get_native_metadata_support(
    service: &Service,
    #[values(Backend::Azure, Backend::S3)] backend: Backend,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use common::clients::fileobject::types::v1alpha::GetNativeMetadataSupportRequest;

    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(interface).await;

    let response = fileobject_client
        .get_native_metadata_support(GetNativeMetadataSupportRequest {
            resource_address: service.url_builder(backend).path(path).to_string(),
        })
        .await
        .expect("native metadata support query failed");

    assert!(!response.supports_native_metadata);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_get_native_metadata_support_unknown(
    service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use common::clients::fileobject::types::v1alpha::GetNativeMetadataSupportRequest;

    let fileobject_client = service.fileobject_v1alpha_client(interface).await;

    let status = fileobject_client
        .get_native_metadata_support(GetNativeMetadataSupportRequest {
            resource_address: "https://unsupported".into(),
        })
        .await
        .expect_err("native metadata support query is expected to fail");

    assert_eq!(status.code(), Code::InvalidArgument);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_enumerate(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    use common::clients::fileobject::types::v1alpha::EnumerateRequest;

    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    // Create an object under the path.
    fileobject_client
        .write_random_object(
            service
                .url_builder(backend)
                .path(format!("{}/object", path))
                .to_string(),
            32,
        )
        .await
        .expect("object write failed");

    // Enumerate the folder.
    fileobject_client
        .enumerate(EnumerateRequest {
            resource_address: service.url_builder(backend).path(path).to_string(),
        })
        .first_error()
        .await
        .expect("enumerate failed");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_enumerate_bucket_root(
    service: &Service,
    #[values(Backend::Azure, Backend::S3)] backend: Backend,
    #[values("", "/")] trailing_slash: &str,
) {
    use common::{clients::fileobject::types::v1alpha::EnumerateRequest, env::get_env};

    let bucket_uri = match backend {
        Backend::Azure => get_env().unwrap_azure().storage_container_url(),
        Backend::S3 => get_env().unwrap_s3().bucket_url(),
    };
    let resource_address = format!("{}{trailing_slash}", bucket_uri.trim_end_matches('/'));
    let client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    let _ = client
        .enumerate(EnumerateRequest { resource_address })
        .try_next()
        .await
        .expect("bucket root enumerate failed");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_enumerate_unknown(service: &Service) {
    use common::clients::fileobject::types::v1alpha::EnumerateRequest;

    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    let status = fileobject_client
        .enumerate(EnumerateRequest {
            resource_address: "https://unsupported".into(),
        })
        .first_error()
        .await
        .expect_err("enumerate is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_copy(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    use common::clients::fileobject::types::v1alpha::{CopyRequest, ResourceIdentity};
    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    // Create an object.
    let address = service.url_builder(backend).path(path).to_string();
    let (resource_info, _) = fileobject_client
        .write_random_object(address, 32)
        .await
        .expect("object write failed");
    let destination_address = service.url_builder(backend).path(get_random_path()).to_string();
    // Read the object. The returned content must match.
    fileobject_client
        .copy(CopyRequest {
            source_resource_identity: Some(ResourceIdentity {
                encoded_identity: resource_info.unwrap_identity(),
            }),
            destination_resource_address: destination_address,
            ..Default::default()
        })
        .await
        .expect("object copy failed");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_copy_unknown(service: &Service) {
    use common::clients::fileobject::types::v1alpha::{CopyRequest, ResourceIdentity};
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    let status = fileobject_client
        .copy(CopyRequest {
            source_resource_identity: Some(ResourceIdentity {
                encoded_identity: "https://unknown".into(),
            }),
            destination_resource_address: service.s3_url_builder().path(get_random_path()).to_string(),
            ..Default::default()
        })
        .await
        .expect_err("copy is expected to fail");

    // An unknown source identity against a served destination resolves as cross-backend: the router
    // only checks whether the source is served by the destination's backend, not whether it is
    // served at all.
    assert_cross_backend_status(status, Interface::Grpc, "copy");
}

#[rstest]
#[case(Backend::Azure, Backend::S3)]
#[case(Backend::S3, Backend::Azure)]
#[test_log::test(tokio::test)]
async fn test_fileobject_copy_cross_backend(
    service: &Service,
    #[case] source_backend: Backend,
    #[case] destination_backend: Backend,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use common::clients::fileobject::types::v1alpha::{CopyRequest, ResourceIdentity};

    let fileobject_client = service.fileobject_v1alpha_client(interface).await;

    // Create an object. Both addresses are served by the service, they just belong to
    // different backends, which the service cannot copy between.
    let source_address = service.url_builder(source_backend).path(get_random_path()).to_string();
    let (resource_info, _) = fileobject_client
        .write_random_object(source_address, 32)
        .await
        .expect("object write failed");
    let destination_address = service
        .url_builder(destination_backend)
        .path(get_random_path())
        .to_string();

    let status = fileobject_client
        .copy(CopyRequest {
            source_resource_identity: Some(ResourceIdentity {
                encoded_identity: resource_info.unwrap_identity(),
            }),
            destination_resource_address: destination_address,
            ..Default::default()
        })
        .await
        .expect_err("cross-backend copy is expected to fail");

    assert_cross_backend_status(status, interface, "copy");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_copy_unknown_destination(service: &Service) {
    use common::clients::fileobject::types::v1alpha::{CopyRequest, ResourceIdentity};

    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;
    let source_address = service.s3_url_builder().path(get_random_path()).to_string();
    let (resource_info, _) = fileobject_client
        .write_random_object(source_address, 32)
        .await
        .expect("object write failed");

    let status = fileobject_client
        .copy(CopyRequest {
            source_resource_identity: Some(ResourceIdentity {
                encoded_identity: resource_info.unwrap_identity(),
            }),
            destination_resource_address: "https://unknown".into(),
            ..Default::default()
        })
        .await
        .expect_err("copy is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_move_object(service: &Service, #[values(Backend::Azure)] backend: Backend) {
    // todo: Enable move tests for the S3 backend once the conditional delete has been implemented in the localstack.

    use common::clients::fileobject::types::v1alpha::MoveRequest;
    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    // Create an object.
    let address = service.url_builder(backend).path(path).to_string();
    fileobject_client
        .write_random_object(&address, 32)
        .await
        .expect("object write failed");
    let destination_address = service.url_builder(backend).path(get_random_path()).to_string();
    // Read the object. The returned content must match.
    fileobject_client
        .move_object(MoveRequest {
            source_resource_address: address,
            destination_resource_address: destination_address,
            ..MoveRequest::default()
        })
        .await
        .expect("object move failed");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_move_object_unknown(service: &Service) {
    use common::clients::fileobject::types::v1alpha::MoveRequest;
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;

    let status = fileobject_client
        .move_object(MoveRequest {
            source_resource_address: "https://unknown".into(),
            destination_resource_address: "https://unknown".into(),
            ..MoveRequest::default()
        })
        .await
        .expect_err("move object is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[case(Backend::Azure, Backend::S3)]
#[case(Backend::S3, Backend::Azure)]
#[test_log::test(tokio::test)]
async fn test_fileobject_move_object_cross_backend(
    service: &Service,
    #[case] source_backend: Backend,
    #[case] destination_backend: Backend,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use common::clients::fileobject::types::v1alpha::MoveRequest;

    let fileobject_client = service.fileobject_v1alpha_client(interface).await;

    // Create an object. Both addresses are served by the service, they just belong to
    // different backends, which the service cannot move between.
    let source_address = service.url_builder(source_backend).path(get_random_path()).to_string();
    fileobject_client
        .write_random_object(&source_address, 32)
        .await
        .expect("object write failed");
    let destination_address = service
        .url_builder(destination_backend)
        .path(get_random_path())
        .to_string();

    let status = fileobject_client
        .move_object(MoveRequest {
            source_resource_address: source_address,
            destination_resource_address: destination_address,
            ..MoveRequest::default()
        })
        .await
        .expect_err("cross-backend move object is expected to fail");

    assert_cross_backend_status(status, interface, "move");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_fileobject_move_object_unknown_destination(service: &Service) {
    use common::clients::fileobject::types::v1alpha::MoveRequest;

    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;
    let source_address = service.az_url_builder().path(get_random_path()).to_string();
    fileobject_client
        .write_random_object(&source_address, 32)
        .await
        .expect("object write failed");

    let status = fileobject_client
        .move_object(MoveRequest {
            source_resource_address: source_address,
            destination_resource_address: "https://unknown".into(),
            ..MoveRequest::default()
        })
        .await
        .expect_err("move object is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_filefolder_list(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    use common::clients::filefolder::types::v1alpha::{FolderAddress, ListRequest};

    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;
    let filefolder_client = service.filefolder_v1alpha_client(Interface::Grpc).await;

    // Create an object under the folder.
    fileobject_client
        .write_random_object(
            service
                .url_builder(backend)
                .path(format!("{}/object", path))
                .to_string(),
            32,
        )
        .await
        .expect("object write failed");

    // List the folder.
    filefolder_client
        .list(ListRequest {
            folder: Some(FolderAddress {
                uri: service.url_builder(backend).path(path).to_string(),
            }),
        })
        .first_error()
        .await
        .expect("list failed");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_filefolder_list_unknown(service: &Service) {
    use common::clients::filefolder::types::v1alpha::{FolderAddress, ListRequest};

    let filefolder_client = service.filefolder_v1alpha_client(Interface::Grpc).await;

    let status = filefolder_client
        .list(ListRequest {
            folder: Some(FolderAddress {
                uri: "https://unknown".into(),
            }),
        })
        .first_error()
        .await
        .expect_err("list is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_filefolder_list_stat(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    use common::clients::filefolder::types::v1alpha::{FolderAddress, ListStatRequest};

    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;
    let filefolder_client = service.filefolder_v1alpha_client(Interface::Grpc).await;

    // Create an object under the folder.
    fileobject_client
        .write_random_object(
            service
                .url_builder(backend)
                .path(format!("{}/object", path))
                .to_string(),
            32,
        )
        .await
        .expect("object write failed");

    // ListStat the folder.
    filefolder_client
        .list_stat(ListStatRequest {
            folder: Some(FolderAddress {
                uri: service.url_builder(backend).path(path).to_string(),
            }),
            include_native_metadata: false,
        })
        .first_error()
        .await
        .expect("list failed");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_filefolder_list_stat_unknown(service: &Service) {
    use common::clients::filefolder::types::v1alpha::{FolderAddress, ListStatRequest};

    let filefolder_client = service.filefolder_v1alpha_client(Interface::Grpc).await;

    let status = filefolder_client
        .list_stat(ListStatRequest {
            folder: Some(FolderAddress {
                uri: "https://unknown".into(),
            }),
            include_native_metadata: false,
        })
        .first_error()
        .await
        .expect_err("list is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_filefolder_create(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    use common::clients::filefolder::types::v1alpha::{CreateFolderRequest, DeleteFolderRequest, FolderAddress};

    let path = get_random_path();
    let filefolder_client = service.filefolder_v1alpha_client(Interface::Grpc).await;

    filefolder_client
        .create_folder(CreateFolderRequest {
            folder: Some(FolderAddress {
                uri: service.url_builder(backend).path(&path).to_string(),
            }),
        })
        .await
        .expect("create folder failed");

    filefolder_client
        .delete_folder(DeleteFolderRequest {
            folder: Some(FolderAddress {
                uri: service.url_builder(backend).path(&path).to_string(),
            }),
        })
        .await
        .expect("delete failed");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_filefolder_create_unknown(service: &Service) {
    use common::clients::filefolder::types::v1alpha::{CreateFolderRequest, FolderAddress};

    let filefolder_client = service.filefolder_v1alpha_client(Interface::Grpc).await;

    let status = filefolder_client
        .create_folder(CreateFolderRequest {
            folder: Some(FolderAddress {
                uri: "https://unsupported".into(),
            }),
        })
        .await
        .expect_err("create folder is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_filefolder_delete(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    use common::clients::filefolder::types::v1alpha::{CreateFolderRequest, DeleteFolderRequest, FolderAddress};

    let path = get_random_path();
    let filefolder_client = service.filefolder_v1alpha_client(Interface::Grpc).await;

    filefolder_client
        .create_folder(CreateFolderRequest {
            folder: Some(FolderAddress {
                uri: service.url_builder(backend).path(&path).to_string(),
            }),
        })
        .await
        .expect("create folder failed");

    filefolder_client
        .delete_folder(DeleteFolderRequest {
            folder: Some(FolderAddress {
                uri: service.url_builder(backend).path(&path).to_string(),
            }),
        })
        .await
        .expect("delete failed");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_filefolder_get_folder_mode(service: &Service, #[values(Backend::Azure, Backend::S3)] backend: Backend) {
    use common::clients::filefolder::types::v1alpha::{CreateFolderRequest, FolderAddress, GetFolderModeRequest};

    let path = get_random_path();
    let filefolder_client = service.filefolder_v1alpha_client(Interface::Grpc).await;

    filefolder_client
        .create_folder(CreateFolderRequest {
            folder: Some(FolderAddress {
                uri: service.url_builder(backend).path(&path).to_string(),
            }),
        })
        .await
        .expect("create folder failed");

    filefolder_client
        .get_folder_mode(GetFolderModeRequest {
            folder: Some(FolderAddress {
                uri: service.url_builder(backend).path(&path).to_string(),
            }),
        })
        .await
        .expect("get folder mode failed");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_filefolder_get_folder_mode_unknown(service: &Service) {
    use common::clients::filefolder::types::v1alpha::{FolderAddress, GetFolderModeRequest};

    let filefolder_client = service.filefolder_v1alpha_client(Interface::Grpc).await;

    let status = filefolder_client
        .get_folder_mode(GetFolderModeRequest {
            folder: Some(FolderAddress {
                uri: "https://unsupported".into(),
            }),
        })
        .await
        .expect_err("create folder is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_filefolder_delete_unknown(service: &Service) {
    use common::clients::filefolder::types::v1alpha::{DeleteFolderRequest, FolderAddress};

    let filefolder_client = service.filefolder_v1alpha_client(Interface::Grpc).await;

    let status = filefolder_client
        .delete_folder(DeleteFolderRequest {
            folder: Some(FolderAddress {
                uri: "https://unsupported".into(),
            }),
        })
        .await
        .expect_err("delete is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_capabilities_list_top_level_addresses(service: &Service) {
    use common::clients::capabilities::types::v1alpha::TopLevelAddressEntry;

    let capabilities_client = service.capabilities_v1alpha_client(Interface::Grpc).await;

    // List top-level addresses. Both the s3 and the azure blob root addresses, without the trailing slash, must appear
    // in the response.
    let response = capabilities_client
        .list_top_level_addresses(Default::default())
        .await
        .expect("top level addresses list failed");

    assert!(response.items.contains(&TopLevelAddressEntry {
        top_level_address: {
            let mut address = service.az_url_builder().to_string();
            address.pop();

            address
        }
    }));
    assert!(response.items.contains(&TopLevelAddressEntry {
        top_level_address: {
            let mut address = service.s3_url_builder().to_string();
            address.pop();

            address
        }
    }));
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_capabilities_list_routes(service: &Service) {
    use common::clients::capabilities::types::v1alpha::{route::RouteType, Route};

    let capabilities_client = service.capabilities_v1alpha_client(Interface::Grpc).await;

    // List routes. Both s3 and azure route patterns must appear in the response.
    let response = capabilities_client
        .list_routes(Default::default())
        .await
        .expect("routes list failed");

    assert!(response.items.contains(&Route {
        route_type: Some(RouteType::WildcardPattern("https://*.s3.*.amazonaws.com/**".into()))
    }));
    assert!(response.items.contains(&Route {
        route_type: Some(RouteType::WildcardPattern("https://*.blob.core.windows.net/**".into()))
    }));
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_capabilities_list_routes_azure_containers(service: &Service) {
    use common::{
        clients::capabilities::types::v1alpha::{route::RouteType, Route},
        env::get_env,
    };

    let env = get_env().unwrap_azure();
    let capabilities_client = service.capabilities_v1alpha_client(Interface::Grpc).await;
    let route = |prefix: String| Route {
        route_type: Some(RouteType::WildcardPattern(format!("{prefix}**"))),
    };

    // A storage account cannot be listed, so it is advertised through its containers.
    let response = capabilities_client
        .list_routes(Default::default())
        .await
        .expect("routes list failed");

    assert!(response.items.contains(&route(env.storage_container_url())));
    assert!(!response.items.contains(&route(env.storage_account_url())));
}

#[test_log::test(tokio::test)]
async fn test_routes_hide_containers_of_azure_account_hidden_from_routes() {
    use common::{clients::capabilities::types::v1alpha::route::RouteType, env::get_env};
    use serde_json::json;

    let env = get_env().unwrap_azure();
    let account_url = env.storage_account_url();
    let service = Service::start_with_config(json!({
        "storage": {
            "s3": { "enabled": false },
            "azure_blob": {
                "endpoints": {
                    &account_url: {
                        "credentials": {
                            "storage_key": {
                                "storage_key": &env.storage_key,
                            },
                        },
                        "list_in_routes": false,
                    },
                },
            },
        },
        "rest": { "addr": "0.0.0.0", "port": 0 },
        "grpc": { "addr": "0.0.0.0", "port": 0 },
    }));
    let client = service.capabilities_v1alpha_client(Interface::Grpc).await;

    let response = client
        .list_routes(Default::default())
        .await
        .expect("routes list failed");

    assert!(!response.items.iter().any(|item| {
        matches!(&item.route_type, Some(RouteType::WildcardPattern(pattern)) if pattern.starts_with(&account_url))
    }));
}

#[test_log::test(tokio::test)]
async fn test_top_level_addresses_hide_unlisted_endpoints() {
    use common::clients::capabilities::types::v1alpha::TopLevelAddressEntry;

    let service = start_visibility_service();
    let client = service.capabilities_v1alpha_client(Interface::Grpc).await;
    let tla = |address: &str| TopLevelAddressEntry {
        top_level_address: address.into(),
    };

    let response = client
        .list_top_level_addresses(Default::default())
        .await
        .expect("top level addresses list failed");

    assert!(response.items.contains(&tla(VISIBLE_ENDPOINT)));
    assert!(!response.items.contains(&tla(UNLISTED_ENDPOINT)));
    assert!(!response.items.contains(&tla(HIDDEN_ENDPOINT)));
}

#[test_log::test(tokio::test)]
async fn test_routes_hide_endpoints_hidden_from_routes() {
    use common::clients::capabilities::types::v1alpha::{route::RouteType, Route};

    let service = start_visibility_service();
    let client = service.capabilities_v1alpha_client(Interface::Grpc).await;
    let route = |endpoint: &str| Route {
        route_type: Some(RouteType::WildcardPattern(format!("{endpoint}/**"))),
    };

    let response = client
        .list_routes(Default::default())
        .await
        .expect("routes list failed");

    assert!(response.items.contains(&route(VISIBLE_ENDPOINT)));
    assert!(response.items.contains(&route(UNLISTED_ENDPOINT)));
    assert!(!response.items.contains(&route(HIDDEN_ENDPOINT)));
}

#[test_log::test(tokio::test)]
async fn test_endpoint_hidden_from_routes_is_still_served() {
    use common::env::get_env;
    use serde_json::json;

    let env = get_env().unwrap_s3();
    let hidden_endpoint = format!("http://{}:{}/{}", env.host, env.port, env.bucket);
    let service = Service::start_with_config(json!({
        "storage": {
            "azure_blob": { "enabled": false },
            "s3": {
                "endpoints": {
                    &hidden_endpoint: {
                        "credentials": {
                            "access_key": {
                                "access_key_id": &env.access_key_id,
                                "secret_access_key": &env.secret_access_key,
                            },
                        },
                        "endpoint_url": env.endpoint_url(),
                        "addressing_style": "path",
                        "list_in_routes": false,
                    },
                },
            },
        },
        "rest": { "addr": "0.0.0.0", "port": 0 },
        "grpc": { "addr": "0.0.0.0", "port": 0 },
    }));
    let client = service.fileobject_v1alpha_client(Interface::Grpc).await;
    let hidden_address = format!("{hidden_endpoint}/{}", get_random_path());

    client
        .write_random_object(&hidden_address, 32)
        .await
        .expect("object write failed");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_versioning_enumerate_versions(
    service: &Service,
    #[values(Backend::Azure, Backend::S3)] backend: Backend,
) {
    use common::clients::versioning::types::v1alpha::EnumerateVersionsRequest;

    let path = get_random_path();
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;
    let versioning_client = service.versioning_v1alpha_client(Interface::Grpc).await;

    // Create an object with a single version.
    let address = service.url_builder(backend).path(path).to_string();
    fileobject_client
        .write_random_object(&address, 32)
        .await
        .expect("object write failed");

    // Enumerate versions of the object. The request must succeed.
    versioning_client
        .enumerate_versions(EnumerateVersionsRequest {
            resource_address: address,
        })
        .first_error()
        .await
        .expect("versions enumerate failed");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_versioning_enumerate_versions_unknown(service: &Service) {
    use common::clients::versioning::types::v1alpha::EnumerateVersionsRequest;

    let versioning_client = service.versioning_v1alpha_client(Interface::Grpc).await;

    let status = versioning_client
        .enumerate_versions(EnumerateVersionsRequest {
            resource_address: "https://unexpected".into(),
        })
        .first_error()
        .await
        .expect_err("enumerate versions is expected to fail");

    assert_unsupported_address_status(status);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_versioning_is_versioned(
    service: &Service,
    #[values(Backend::Azure, Backend::S3)] backend: Backend,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use common::clients::versioning::types::v1alpha::IsVersionedRequest;

    let versioning_client = service.versioning_v1alpha_client(interface).await;

    // The router must forward IsVersioned to the backend that owns the address.
    let address = service.url_builder(backend).path(get_random_path()).to_string();
    versioning_client
        .is_versioned(IsVersionedRequest {
            resource_address: address,
        })
        .await
        .expect("is versioned failed");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_versioning_is_versioned_unknown(
    service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use common::clients::versioning::types::v1alpha::IsVersionedRequest;

    let versioning_client = service.versioning_v1alpha_client(interface).await;

    let status = versioning_client
        .is_versioned(IsVersionedRequest {
            resource_address: "https://unexpected".into(),
        })
        .await
        .expect_err("is versioned is expected to fail");

    assert_eq!(status.code(), Code::InvalidArgument);
}

#[track_caller]
fn assert_identity_belongs_to_address(identity: impl AsRef<str>, address: impl AsRef<str>) {
    let identity = identity.as_ref();
    let address = address.as_ref();

    let (prefix, _) = identity
        .split_once("?")
        .expect("query parameters are missing from identity");
    assert_eq!(prefix, address);
}

#[track_caller]
fn assert_unsupported_address_status(status: Status) {
    assert_eq!(status.code(), Code::InvalidArgument);
    assert!(status.message().contains("resource address is not supported"));
}

#[track_caller]
fn assert_unsupported_identity_status(status: Status) {
    assert_eq!(status.code(), Code::InvalidArgument);
    assert!(status.message().contains("resource identity is not supported"));
}

#[track_caller]
fn assert_cross_backend_status(status: Status, interface: Interface, operation: &str) {
    assert_eq!(status.code(), Code::Unimplemented);

    // The rest client reconstructs the status from the response code alone.
    if matches!(interface, Interface::Grpc) {
        assert!(status.message().contains(&format!(
            "{operation} between different storage backends is not supported"
        )));
    }
}

impl Service {
    pub fn url_builder(&self, backend: Backend) -> UrlBuilder {
        match backend {
            Backend::Azure => self.az_url_builder(),
            Backend::S3 => self.s3_url_builder(),
        }
    }
}

trait StreamExt {
    fn first_error(self) -> impl Future<Output = Result<(), Status>>;
}

impl<V, T: Stream<Item = Result<V, Status>> + Unpin> StreamExt for T {
    async fn first_error(mut self) -> Result<(), Status> {
        while self.try_next().await?.is_some() {}

        Ok(())
    }
}
