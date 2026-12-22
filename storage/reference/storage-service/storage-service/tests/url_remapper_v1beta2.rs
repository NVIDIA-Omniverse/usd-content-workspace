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

// The Nucleus migration uploads versions and records their checkpoint identities through v1alpha.
#![allow(deprecated)]

mod common;

use assert_matches::assert_matches;
use bytes::Bytes;
use futures::TryStreamExt;
use rstest::{fixture, rstest};
use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::{
    file_object_service_client::FileObjectServiceClient, ResourceInfo,
};
use storage_service_protos::google::protobuf::Value;
use tonic::{transport::Channel, Code, Status};
use url::form_urlencoded;

use crate::common::{
    clients::{
        fileobject::types::v1alpha::UnwrapIdentityExt,
        metadata::{
            types::v1beta2::{
                batch_error_entry, DeleteMetadataBatchRequestEntry, DeleteMetadataBatchResponseEntry,
                GetMetadataBatchRequestEntry, GetMetadataBatchResponseEntry, QueryMetadataResponseEntry,
                ResourceLocation, ResourceLocationExt, UpdateMetadataBatchRequestEntry,
                UpdateMetadataBatchResponseEntry,
            },
            v1beta2::Client as MetadataClient,
        },
        utils::grpc::request_with_headers,
    },
    env::get_env,
    random::{get_random_alphanumeric_string, get_random_bytes, get_random_path},
    service::Service,
    types::Interface,
};

/// The form of a resource identity that the Nucleus migration records in the checkpoint metadata.
#[derive(Debug, Clone, Copy)]
enum IdentityForm {
    /// The v1alpha identity of a version uploaded to a versioned backend: the etag and the version ID.
    VersionId,
    /// The v1alpha identity of a version uploaded without a version ID: the etag only.
    EtagOnly,
}

impl IdentityForm {
    fn apply(self, identity: String) -> String {
        match self {
            Self::VersionId => {
                assert!(identity.contains("version-id="), "the s3 test bucket must be versioned");

                identity
            },
            Self::EtagOnly => {
                let (address, query) = identity.split_once('?').expect("identity query is missing");
                let etag = query
                    .split('&')
                    .find(|param| param.starts_with("etag="))
                    .expect("identity etag is missing");

                format!("{address}?{etag}")
            },
        }
    }
}

/// A mutation that targets an address.
#[derive(Debug, Clone, Copy)]
enum Mutation {
    Write,
    Delete,
    CopyOnto,
    MoveFrom,
    MoveOnto,
}

#[fixture]
#[once]
fn storage_service() -> Service {
    Service::builder()
        .enable_s3(true)
        .enable_postgres_metadata()
        .enable_s3_url_remapper("mapped/prefix/", "original/")
        .start()
}

// The stat cache is on so that a stat cached before an overwrite or a move must not keep an etag-versioned
// address resolvable.
#[fixture]
#[once]
fn unversioned_storage_service() -> Service {
    let env = get_env().unwrap_s3_unversioned();

    Service::builder()
        .enable_s3_unversioned(true)
        .enable_postgres_metadata()
        .enable_url_remapper(
            "omniverse://myhost.mydomain/mapped/prefix/",
            env.resource_url("original/"),
        )
        .enable_stat_cache()
        .start()
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_enumerate_versions_returns_checkpointed_addresses(
    storage_service: &Service,
    #[values(IdentityForm::VersionId, IdentityForm::EtagOnly)] identity_form: IdentityForm,
) {
    use storage_core_protos::nvidia::omniverse::storage::versioning::v1beta2::{
        versioning_service_client::VersioningServiceClient, EnumerateVersionsRequest,
    };

    let fileobject_client = storage_service.fileobject_v1alpha_client(Interface::Grpc).await;
    let metadata_client = storage_service.metadata_v1alpha_client(Interface::Grpc).await;
    let mut versioning_client = VersioningServiceClient::new(storage_service.grpc_channel().await);
    let path = get_random_path();
    let original_address = storage_service.remapper_original_url_builder().path(&path).to_string();
    let mut checkpoints = Vec::new();
    for (checkpoint, len) in [(9, 11), (10, 13), (11, 17)] {
        let (resource_info, _) = fileobject_client
            .write_random_object(&original_address, len)
            .await
            .expect("object write failed");
        checkpoints.push((checkpoint, identity_form.apply(resource_info.unwrap_identity())));
    }
    metadata_client
        .set_checkpoint_metadata(&original_address, checkpoints)
        .await
        .expect("checkpoint metadata set failed");
    let mapped_address = storage_service.remapper_mapped_url_builder().path(&path).to_string();
    let mut expected_versioned_addresses: Vec<_> = [9, 10, 11]
        .into_iter()
        .map(|checkpoint| {
            storage_service
                .remapper_mapped_url_builder()
                .path(&path)
                .checkpoint_query(checkpoint)
                .to_string()
        })
        .collect();
    expected_versioned_addresses.sort();

    let responses: Vec<_> = versioning_client
        .enumerate_versions(request_with_headers(EnumerateVersionsRequest {
            resource_address: mapped_address.clone(),
        }))
        .await
        .expect("versions enumerate failed")
        .into_inner()
        .try_collect()
        .await
        .expect("versions enumerate failed");

    let resource_infos: Vec<_> = responses
        .into_iter()
        .flat_map(|response| response.items)
        .map(|item| item.resource_info.expect("resource info is missing"))
        .collect();
    assert!(resource_infos
        .iter()
        .all(|resource_info| resource_info.resource_address == mapped_address));
    let mut versioned_addresses: Vec<_> = resource_infos
        .into_iter()
        .map(|resource_info| {
            resource_info
                .versioned_resource_address
                .expect("versioned resource address is missing")
        })
        .collect();
    versioned_addresses.sort();
    assert_eq!(versioned_addresses, expected_versioned_addresses);
}

// Versions with identical content share an etag, so an earlier etag-only checkpoint matches the later version too,
// and must not shadow the checkpoint recorded with that version's ID.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_enumerate_versions_prefers_version_id_over_shared_etag_checkpoint(storage_service: &Service) {
    use storage_core_protos::nvidia::omniverse::storage::versioning::v1beta2::{
        versioning_service_client::VersioningServiceClient, EnumerateVersionsRequest,
    };

    let mut versioning_client = VersioningServiceClient::new(storage_service.grpc_channel().await);
    let path = get_random_path();
    write_same_content_checkpointed_versions(
        storage_service,
        &path,
        [IdentityForm::EtagOnly, IdentityForm::VersionId],
    )
    .await;
    let mapped_address = storage_service.remapper_mapped_url_builder().path(&path).to_string();
    let expected_versioned_addresses: Vec<_> = [1, 2]
        .into_iter()
        .map(|checkpoint| {
            storage_service
                .remapper_mapped_url_builder()
                .path(&path)
                .checkpoint_query(checkpoint)
                .to_string()
        })
        .collect();

    let responses: Vec<_> = versioning_client
        .enumerate_versions(request_with_headers(EnumerateVersionsRequest {
            resource_address: mapped_address,
        }))
        .await
        .expect("versions enumerate failed")
        .into_inner()
        .try_collect()
        .await
        .expect("versions enumerate failed");

    let mut versioned_addresses: Vec<_> = responses
        .into_iter()
        .flat_map(|response| response.items)
        .map(|item| {
            item.resource_info
                .expect("resource info is missing")
                .versioned_resource_address
                .expect("versioned resource address is missing")
        })
        .collect();
    versioned_addresses.sort();
    assert_eq!(versioned_addresses, expected_versioned_addresses);
}

// Checkpoints of versions with identical content share an etag, so their v1alpha resource identities share the
// resource URI that release 1.2.5 keys that content by, and a checkpoint whose identity has no value of its own reads
// the value of the other one, while their versioned resource addresses keep values of their own.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_same_content_checkpoints_share_identity_metadata_and_keep_versioned_address_metadata_apart(
    storage_service: &Service,
) {
    use common::clients::metadata::types::{
        v1alpha::{self, ResourceLocationExt as _},
        v1beta::{self, ResourceLocationExt as _},
    };

    let metadata_v1alpha = storage_service.metadata_v1alpha_client(Interface::Grpc).await;
    let metadata_v1beta = storage_service.metadata_v1beta_client(Interface::Grpc).await;
    let path = get_random_path();
    write_same_content_checkpointed_versions(
        storage_service,
        &path,
        [IdentityForm::VersionId, IdentityForm::VersionId],
    )
    .await;
    let checkpointed_address = |checkpoint| {
        storage_service
            .remapper_mapped_url_builder()
            .path(&path)
            .checkpoint_query(checkpoint)
            .to_string()
    };
    let (value_1, _) = metadata_v1alpha
        .set_random_metadata_value(
            v1alpha::ResourceLocation::resource_identity(checkpointed_address(1)),
            "key",
        )
        .await
        .expect("metadata set by resource identity failed");
    let (value_2, _) = metadata_v1beta
        .set_random_metadata_value(
            v1beta::ResourceLocation::resource_address(checkpointed_address(2)),
            "key",
        )
        .await
        .expect("metadata set by versioned resource address failed");

    let by_identity = metadata_v1alpha
        .get_metadata_batch_sorted(v1alpha::GetMetadataBatchRequest {
            requests: [1, 2]
                .into_iter()
                .map(|checkpoint| v1alpha::GetMetadataBatchRequestEntry {
                    resource_location: Some(v1alpha::ResourceLocation::resource_identity(checkpointed_address(
                        checkpoint,
                    ))),
                    user_metadata_key: "key".into(),
                    namespace: None,
                })
                .collect(),
        })
        .await
        .expect("metadata get by resource identity failed");
    let by_address = metadata_v1beta
        .get_metadata_batch_sorted(v1beta::GetMetadataBatchRequest {
            requests: [1, 2]
                .into_iter()
                .map(|checkpoint| v1beta::GetMetadataBatchRequestEntry {
                    resource_location: Some(v1beta::ResourceLocation::resource_address(checkpointed_address(
                        checkpoint,
                    ))),
                    user_metadata_key: "key".into(),
                    namespace: None,
                })
                .collect(),
        })
        .await
        .expect("metadata get by versioned resource address failed");

    let values_by_identity: Vec<_> = by_identity
        .results
        .into_iter()
        .map(|entry| match entry.outcome {
            Some(v1alpha::get_metadata_batch_response_entry::Outcome::Success(value)) => value.value,
            Some(v1alpha::get_metadata_batch_response_entry::Outcome::Error(error))
                if error.code == v1alpha::batch_error_entry::Code::NotFound as i32 =>
            {
                None
            },
            other => panic!("unexpected outcome: {other:?}"),
        })
        .collect();
    let values_by_address: Vec<_> = by_address
        .results
        .into_iter()
        .map(|entry| match entry.outcome {
            Some(v1beta::get_metadata_batch_response_entry::Outcome::Success(value)) => value.value,
            Some(v1beta::get_metadata_batch_response_entry::Outcome::Error(error))
                if error.code == v1beta::batch_error_entry::Code::NotFound as i32 =>
            {
                None
            },
            other => panic!("unexpected outcome: {other:?}"),
        })
        .collect();
    assert_eq!(values_by_identity, [Some(value_1.clone()), Some(value_1)]);
    assert_eq!(values_by_address, [None, Some(value_2)]);
}

#[rstest]
#[case::previous_version_by_version_id(IdentityForm::VersionId, 1)]
#[case::head_version_by_etag(IdentityForm::EtagOnly, 2)]
#[test_log::test(tokio::test)]
async fn test_stat_checkpointed_address_returns_checkpointed_address(
    storage_service: &Service,
    #[case] identity_form: IdentityForm,
    #[case] checkpoint: u64,
) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::StatRequest;

    let path = get_random_path();
    write_checkpointed_versions(storage_service, &path, identity_form).await;
    let mut fileobject_client = fileobject_v1beta2_client(storage_service).await;
    let checkpointed_address = storage_service
        .remapper_mapped_url_builder()
        .path(&path)
        .checkpoint_query(checkpoint)
        .to_string();

    let resource_info = fileobject_client
        .stat(request_with_headers(StatRequest {
            resource_address: checkpointed_address.clone(),
        }))
        .await
        .expect("stat failed")
        .into_inner()
        .resource_info
        .expect("resource info is missing");

    assert_eq!(
        resource_info.resource_address,
        storage_service.remapper_mapped_url_builder().path(&path).to_string()
    );
    assert_eq!(resource_info.versioned_resource_address, Some(checkpointed_address));
}

#[rstest]
#[case::previous_version_by_version_id(IdentityForm::VersionId, 1)]
#[case::head_version_by_etag(IdentityForm::EtagOnly, 2)]
#[test_log::test(tokio::test)]
async fn test_read_checkpointed_address_returns_checkpointed_address(
    storage_service: &Service,
    #[case] identity_form: IdentityForm,
    #[case] checkpoint: u64,
) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::{
        read_response::ReplyType, DownloadPreference, ReadRequest,
    };

    let path = get_random_path();
    let contents = write_checkpointed_versions(storage_service, &path, identity_form).await;
    let mut fileobject_client = fileobject_v1beta2_client(storage_service).await;
    let checkpointed_address = storage_service
        .remapper_mapped_url_builder()
        .path(&path)
        .checkpoint_query(checkpoint)
        .to_string();

    let responses: Vec<_> = fileobject_client
        .read(request_with_headers(ReadRequest {
            resource_address: checkpointed_address.clone(),
            download_preference: Some(DownloadPreference::Body.into()),
            if_match_etag: None,
        }))
        .await
        .expect("read failed")
        .into_inner()
        .try_collect()
        .await
        .expect("read failed");

    let mut resource_info = None::<ResourceInfo>;
    let mut content = Vec::new();
    for response in responses {
        match response.reply_type.expect("reply type is missing") {
            ReplyType::ResourceInfo(info) => resource_info = Some(info),
            ReplyType::Chunk(chunk) => content.extend_from_slice(&chunk.chunk),
            other => panic!("unexpected read reply: {other:?}"),
        }
    }
    let resource_info = resource_info.expect("resource info is missing");
    assert_eq!(resource_info.versioned_resource_address, Some(checkpointed_address));
    assert_eq!(content, contents[checkpoint as usize - 1]);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_unversioned_address_in_etag_form_reads_through_the_alias(unversioned_storage_service: &Service) {
    let service = unversioned_storage_service;
    let mapped_address = service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .to_string();
    let content = Bytes::from_static(b"current");

    let written = write_v1beta2(service, &mapped_address, content.clone())
        .await
        .expect("object write failed");
    let etag_address = etag_versioned_address(&mapped_address, &written.etag);
    let stat = stat_v1beta2(service, &etag_address).await.expect("stat failed");
    let (read, read_content) = read_v1beta2(service, &etag_address).await.expect("read failed");

    assert_eq!(written.resource_address, mapped_address);
    assert_eq!(written.versioned_resource_address, None);
    assert_eq!(stat.resource_address, mapped_address);
    assert_eq!(stat.etag, written.etag);
    assert_eq!(read.resource_address, mapped_address);
    assert_eq!(read_content, content);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_enumerate_versions_on_unversioned_storage_returns_no_versioned_address(
    unversioned_storage_service: &Service,
) {
    use storage_core_protos::nvidia::omniverse::storage::versioning::v1beta2::{
        versioning_service_client::VersioningServiceClient, EnumerateVersionsRequest,
    };

    let service = unversioned_storage_service;
    let mapped_address = service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .to_string();
    write_v1beta2(service, &mapped_address, Bytes::from_static(b"current"))
        .await
        .expect("object write failed");
    let mut versioning_client = VersioningServiceClient::new(service.grpc_channel().await);

    let responses: Vec<_> = versioning_client
        .enumerate_versions(request_with_headers(EnumerateVersionsRequest {
            resource_address: mapped_address.clone(),
        }))
        .await
        .expect("versions enumerate failed")
        .into_inner()
        .try_collect()
        .await
        .expect("versions enumerate failed");

    let versioned_addresses: Vec<_> = responses
        .into_iter()
        .flat_map(|response| response.items)
        .map(|item| item.resource_info.and_then(|info| info.versioned_resource_address))
        .collect();
    assert_eq!(versioned_addresses, [None]);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_v1beta_enumerate_versions_on_unversioned_storage_returns_no_address(
    unversioned_storage_service: &Service,
) {
    use crate::common::clients::versioning::types::v1beta::EnumerateVersionsRequest;

    let service = unversioned_storage_service;
    let mapped_address = service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .to_string();
    write_v1beta2(service, &mapped_address, Bytes::from_static(b"current"))
        .await
        .expect("object write failed");
    let versioning_client = service.versioning_v1beta_client(Interface::Grpc).await;

    let response = versioning_client
        .enumerate_versions_collect(EnumerateVersionsRequest {
            resource_address: mapped_address.clone(),
        })
        .await
        .expect("versions enumerate failed");

    let version_addresses: Vec<_> = response.items.into_iter().map(|item| item.resource_address).collect();
    assert_eq!(version_addresses, [String::new()]);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_overwritten_unversioned_versioned_address_is_not_found(unversioned_storage_service: &Service) {
    let service = unversioned_storage_service;
    let mapped_address = service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .to_string();
    let written = write_v1beta2(service, &mapped_address, Bytes::from_static(b"first"))
        .await
        .expect("object write failed");
    let versioned_address = etag_versioned_address(&mapped_address, &written.etag);
    stat_v1beta2(service, &versioned_address)
        .await
        .expect("stat before the overwrite failed");

    write_v1beta2(service, &mapped_address, Bytes::from_static(b"second"))
        .await
        .expect("object overwrite failed");

    let stat_error = stat_v1beta2(service, &versioned_address)
        .await
        .expect_err("stat of an overwritten instance succeeded");
    assert_eq!(stat_error.code(), Code::NotFound);
    let read_error = read_v1beta2(service, &versioned_address)
        .await
        .expect_err("read of an overwritten instance succeeded");
    assert_eq!(read_error.code(), Code::NotFound);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_moved_unversioned_versioned_address_is_not_found(unversioned_storage_service: &Service) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::MoveRequest;

    let service = unversioned_storage_service;
    let source_address = service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .to_string();
    let destination_address = service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .to_string();
    let written = write_v1beta2(service, &source_address, Bytes::from_static(b"moved"))
        .await
        .expect("object write failed");
    let versioned_address = etag_versioned_address(&source_address, &written.etag);
    stat_v1beta2(service, &versioned_address)
        .await
        .expect("stat before the move failed");
    let mut client = fileobject_v1beta2_client(service).await;

    client
        .r#move(request_with_headers(MoveRequest {
            source_resource_address: source_address,
            destination_resource_address: destination_address,
            ..Default::default()
        }))
        .await
        .expect("move failed");

    let stat_error = stat_v1beta2(service, &versioned_address)
        .await
        .expect_err("stat of a moved instance succeeded");
    assert_eq!(stat_error.code(), Code::NotFound);
    let read_error = read_v1beta2(service, &versioned_address)
        .await
        .expect_err("read of a moved instance succeeded");
    assert_eq!(read_error.code(), Code::NotFound);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_mutation_of_unversioned_versioned_address_is_rejected(
    unversioned_storage_service: &Service,
    #[values(
        Mutation::Write,
        Mutation::Delete,
        Mutation::CopyOnto,
        Mutation::MoveFrom,
        Mutation::MoveOnto
    )]
    mutation: Mutation,
) {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::{
        CopyRequest, DeleteRequest, MoveRequest,
    };

    let service = unversioned_storage_service;
    let mapped_address = service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .to_string();
    let other_address = service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .to_string();
    let content = Bytes::from_static(b"current");
    let other_content = Bytes::from_static(b"other");
    let written = write_v1beta2(service, &mapped_address, content.clone())
        .await
        .expect("object write failed");
    write_v1beta2(service, &other_address, other_content.clone())
        .await
        .expect("object write failed");
    let versioned_address = etag_versioned_address(&mapped_address, &written.etag);
    let mut client = fileobject_v1beta2_client(service).await;

    let status = match mutation {
        Mutation::Write => write_v1beta2(service, &versioned_address, Bytes::from_static(b"through"))
            .await
            .map(|_| ()),
        Mutation::Delete => client
            .delete(request_with_headers(DeleteRequest {
                resource_address: versioned_address.clone(),
                if_match_etag: None,
            }))
            .await
            .map(|_| ()),
        Mutation::CopyOnto => client
            .copy(request_with_headers(CopyRequest {
                source_resource_address: other_address.clone(),
                destination_resource_address: versioned_address.clone(),
                ..Default::default()
            }))
            .await
            .map(|_| ()),
        Mutation::MoveFrom => client
            .r#move(request_with_headers(MoveRequest {
                source_resource_address: versioned_address.clone(),
                destination_resource_address: other_address.clone(),
                ..Default::default()
            }))
            .await
            .map(|_| ()),
        Mutation::MoveOnto => client
            .r#move(request_with_headers(MoveRequest {
                source_resource_address: other_address.clone(),
                destination_resource_address: versioned_address.clone(),
                ..Default::default()
            }))
            .await
            .map(|_| ()),
    }
    .expect_err("a mutation of a versioned address succeeded");

    assert_eq!(status.code(), Code::InvalidArgument);
    let (_, current_content) = read_v1beta2(service, &versioned_address).await.expect("read failed");
    assert_eq!(current_content, content);
    let (_, current_other_content) = read_v1beta2(service, &other_address).await.expect("read failed");
    assert_eq!(current_other_content, other_content);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_stat_of_unversioned_checkpointed_object_returns_no_versioned_address(
    unversioned_storage_service: &Service,
) {
    let service = unversioned_storage_service;
    let path = get_random_path();
    write_unversioned_checkpointed_versions(service, &path).await;
    let mapped_address = service.remapper_mapped_url_builder().path(&path).to_string();

    let stat = stat_v1beta2(service, &mapped_address).await.expect("stat failed");

    assert_eq!(stat.versioned_resource_address, None);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_v1beta_enumerate_versions_of_unversioned_checkpointed_object_returns_no_address(
    unversioned_storage_service: &Service,
) {
    use crate::common::clients::versioning::types::v1beta::EnumerateVersionsRequest;

    let service = unversioned_storage_service;
    let path = get_random_path();
    write_unversioned_checkpointed_versions(service, &path).await;
    let versioning_client = service.versioning_v1beta_client(Interface::Grpc).await;

    let response = versioning_client
        .enumerate_versions_collect(EnumerateVersionsRequest {
            resource_address: service.remapper_mapped_url_builder().path(&path).to_string(),
        })
        .await
        .expect("versions enumerate failed");

    let version_addresses: Vec<_> = response.items.into_iter().map(|item| item.resource_address).collect();
    assert_eq!(version_addresses, [String::new()]);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_stat_overwritten_unversioned_checkpoint_is_not_found(unversioned_storage_service: &Service) {
    let service = unversioned_storage_service;
    let path = get_random_path();
    write_unversioned_checkpointed_versions(service, &path).await;
    let checkpointed_address = service
        .remapper_mapped_url_builder()
        .path(&path)
        .checkpoint_query(1)
        .to_string();

    let error = stat_v1beta2(service, &checkpointed_address)
        .await
        .expect_err("stat of an overwritten checkpoint succeeded");

    assert_eq!(error.code(), Code::NotFound);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let path_1 = get_random_path();
    let path_2 = get_random_path();
    let path_3 = get_random_path();
    let path_4 = get_random_path();
    let path_5 = get_random_path();
    let path_6 = get_random_path();
    let original_1 = storage_service
        .remapper_original_url_builder()
        .path(&path_1)
        .to_string();
    let mapped_1 = storage_service.remapper_mapped_url_builder().path(&path_1).to_string();
    let original_2 = storage_service
        .remapper_original_url_builder()
        .path(&path_2)
        .to_string();
    let checkpointed_2 = storage_service
        .remapper_mapped_url_builder()
        .path(&path_2)
        .checkpoint_query(222)
        .to_string();
    let original_3 = storage_service
        .remapper_original_url_builder()
        .path(&path_3)
        .to_string();
    let checkpointed_3 = storage_service
        .remapper_mapped_url_builder()
        .path(&path_3)
        .checkpoint_query(333)
        .to_string();
    let original_4 = storage_service
        .remapper_original_url_builder()
        .path(&path_4)
        .to_string();
    let mapped_4 = storage_service.remapper_mapped_url_builder().path(&path_4).to_string();
    let original_5 = storage_service
        .remapper_original_url_builder()
        .path(&path_5)
        .raw_query("version-id=v5")
        .to_string();
    let mapped_5 = storage_service
        .remapper_mapped_url_builder()
        .path(&path_5)
        .raw_query("version-id=v5")
        .to_string();
    let original_6 = storage_service
        .remapper_original_url_builder()
        .path(&path_6)
        .to_string();
    let identity_6 = storage_service
        .remapper_original_url_builder()
        .path(&path_6)
        .raw_query("etag=%222345%22&version-id=v6")
        .to_string();
    let checkpointed_6 = storage_service
        .remapper_mapped_url_builder()
        .path(&path_6)
        .checkpoint_query(333)
        .to_string();
    set_checkpoint_metadata(
        storage_service,
        &original_2,
        222,
        storage_service
            .remapper_original_url_builder()
            .path(&path_2)
            .raw_query("etag=%22abcd%22")
            .to_string(),
    )
    .await;
    set_checkpoint_metadata(storage_service, &original_6, 333, &identity_6).await;
    let (value_1, etag_1) =
        set_random_metadata(&client, ResourceLocation::resource_address(&original_1), "key-1").await;
    // The checkpoint maps to the versioned resource address of the etag, which keys metadata of its own.
    let (value_2, etag_2) = set_random_metadata(
        &client,
        ResourceLocation::resource_address(format!("{original_2}?etag=%22abcd%22")),
        "key-2",
    )
    .await;
    let (value_3, etag_3) = set_random_metadata(&client, ResourceLocation::folder_address(&original_3), "key-3").await;
    let (value_4, etag_4) = set_random_metadata(
        &client,
        ResourceLocation::content_at_resource_address(&original_4, "\"pqrs\""),
        "key-4",
    )
    .await;
    let (value_5, etag_5) = set_random_metadata(
        &client,
        ResourceLocation::content_at_resource_address(&original_5, "\"1234\""),
        "key-5",
    )
    .await;
    let (value_6, etag_6) =
        set_random_metadata(&client, ResourceLocation::resource_address(&identity_6), "key-6").await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                get_entry(ResourceLocation::resource_address(original_1), "key-1"),
                get_entry(ResourceLocation::resource_address(mapped_1), "key-1"),
                get_entry(
                    ResourceLocation::resource_address(format!("{original_2}?etag=%22abcd%22")),
                    "key-2",
                ),
                get_entry(ResourceLocation::resource_address(checkpointed_2), "key-2"),
                get_entry(ResourceLocation::folder_address(original_3), "key-3"),
                get_entry(ResourceLocation::folder_address(checkpointed_3), "key-3"),
                get_entry(
                    ResourceLocation::content_at_resource_address(original_4, "\"pqrs\""),
                    "key-4",
                ),
                get_entry(
                    ResourceLocation::content_at_resource_address(mapped_4, "\"pqrs\""),
                    "key-4",
                ),
                get_entry(
                    ResourceLocation::content_at_resource_address(original_5, "\"1234\""),
                    "key-5",
                ),
                get_entry(
                    ResourceLocation::content_at_resource_address(mapped_5, "\"1234\""),
                    "key-5",
                ),
                get_entry(ResourceLocation::resource_address(identity_6), "key-6"),
                get_entry(ResourceLocation::resource_address(checkpointed_6), "key-6"),
            ],
        })
        .await
        .expect("metadata get failed");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                get_success(0, value_1.clone(), etag_1.clone()),
                get_success(1, value_1, etag_1),
                get_success(2, value_2.clone(), etag_2.clone()),
                get_success(3, value_2, etag_2),
                get_success(4, value_3.clone(), etag_3.clone()),
                get_success(5, value_3, etag_3),
                get_success(6, value_4.clone(), etag_4.clone()),
                get_success(7, value_4, etag_4),
                get_success(8, value_5.clone(), etag_5.clone()),
                get_success(9, value_5, etag_5),
                get_success(10, value_6.clone(), etag_6.clone()),
                get_success(11, value_6, etag_6),
            ],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_rejects_missing_checkpoint_queries(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let path_1 = get_random_path();
    let path_2 = get_random_path();
    let checkpointed_1 = storage_service
        .remapper_mapped_url_builder()
        .path(&path_1)
        .checkpoint_query(123)
        .to_string();
    let mapped_2 = storage_service.remapper_mapped_url_builder().path(&path_2).to_string();
    let original_2 = storage_service
        .remapper_original_url_builder()
        .path(&path_2)
        .to_string();
    let checkpointed_2 = storage_service
        .remapper_mapped_url_builder()
        .path(&path_2)
        .checkpoint_query(456)
        .to_string();
    let (value, etag) = set_random_metadata(&client, ResourceLocation::resource_address(&original_2), "key").await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                get_entry(ResourceLocation::resource_address(checkpointed_1), "key"),
                get_entry(ResourceLocation::resource_address(mapped_2), "key"),
                get_entry(ResourceLocation::resource_address(original_2), "key"),
                get_entry(ResourceLocation::resource_address(checkpointed_2), "key"),
            ],
        })
        .await
        .expect("metadata get failed");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                get_missing_checkpoint(0, 123),
                get_success(1, value.clone(), etag.clone()),
                get_success(2, value, etag),
                get_missing_checkpoint(3, 456),
            ],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_get_metadata_batch_with_resource_etag_rejects_missing_checkpoint_queries(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let path_1 = get_random_path();
    let path_2 = get_random_path();
    let checkpointed_1 = storage_service
        .remapper_mapped_url_builder()
        .path(&path_1)
        .checkpoint_query(123)
        .to_string();
    let mapped_2 = storage_service.remapper_mapped_url_builder().path(&path_2).to_string();
    let original_2 = storage_service
        .remapper_original_url_builder()
        .path(&path_2)
        .to_string();
    let checkpointed_2 = storage_service
        .remapper_mapped_url_builder()
        .path(&path_2)
        .checkpoint_query(456)
        .to_string();
    let (value, etag) = set_random_metadata(
        &client,
        ResourceLocation::content_at_resource_address(&original_2, "\"abcd\""),
        "key",
    )
    .await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                get_entry(
                    ResourceLocation::content_at_resource_address(checkpointed_1, "\"abcd\""),
                    "key",
                ),
                get_entry(
                    ResourceLocation::content_at_resource_address(mapped_2, "\"abcd\""),
                    "key",
                ),
                get_entry(
                    ResourceLocation::content_at_resource_address(original_2, "\"abcd\""),
                    "key",
                ),
                get_entry(
                    ResourceLocation::content_at_resource_address(checkpointed_2, "\"abcd\""),
                    "key",
                ),
            ],
        })
        .await
        .expect("metadata get failed");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![
                get_missing_checkpoint(0, 123),
                get_success(1, value.clone(), etag.clone()),
                get_success(2, value, etag),
                get_missing_checkpoint(3, 456),
            ],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_metadata_for_resource_address(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{QueryMetadataRequest, QueryMetadataResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let path = get_random_path();
    let original = storage_service
        .remapper_original_url_builder()
        .path(&path)
        .query("version-id=v1")
        .to_string();
    let original_plain = storage_service.remapper_original_url_builder().path(&path).to_string();
    let mapped = storage_service
        .remapper_mapped_url_builder()
        .path(&path)
        .query("version-id=v1")
        .to_string();
    let (value, etag) = set_random_metadata(&client, ResourceLocation::resource_address(original), "a").await;
    set_random_metadata(&client, ResourceLocation::resource_address(original_plain), "b").await;

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(ResourceLocation::resource_address(mapped)),
            namespace: None,
        })
        .await
        .expect("metadata query failed");

    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![query_entry("a", value, etag)],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_metadata_for_checkpointed_resource_address(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{QueryMetadataRequest, QueryMetadataResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let path = get_random_path();
    let original = storage_service.remapper_original_url_builder().path(&path).to_string();
    let checkpointed = storage_service
        .remapper_mapped_url_builder()
        .path(&path)
        .checkpoint_query(22)
        .to_string();
    let (value, etag) = set_random_metadata(
        &client,
        ResourceLocation::resource_address(format!("{original}?version-id=v22")),
        "a",
    )
    .await;
    set_checkpoint_metadata(
        storage_service,
        &original,
        22,
        storage_service
            .remapper_original_url_builder()
            .path(&path)
            .raw_query("etag=%22123%22&version-id=v22")
            .to_string(),
    )
    .await;

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(ResourceLocation::resource_address(checkpointed)),
            namespace: None,
        })
        .await
        .expect("metadata query failed");

    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![query_entry("a", value, etag)],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_metadata_for_resource_address_with_resource_etag(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{QueryMetadataRequest, QueryMetadataResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let path = get_random_path();
    let original = storage_service.remapper_original_url_builder().path(&path).to_string();
    let mapped = storage_service.remapper_mapped_url_builder().path(&path).to_string();
    let (value, etag) = set_random_metadata(
        &client,
        ResourceLocation::content_at_resource_address(original, "\"123\""),
        "a",
    )
    .await;

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(ResourceLocation::content_at_resource_address(mapped, "\"123\"")),
            namespace: None,
        })
        .await
        .expect("metadata query failed");

    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![query_entry("a", value, etag)],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_metadata_for_checkpointed_resource_address_with_resource_etag(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(IdentityForm::VersionId, IdentityForm::EtagOnly)] identity_form: IdentityForm,
) {
    use crate::common::clients::metadata::types::v1beta2::{QueryMetadataRequest, QueryMetadataResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let path = get_random_path();
    let original = storage_service.remapper_original_url_builder().path(&path).to_string();
    let identity = identity_form.apply(
        storage_service
            .remapper_original_url_builder()
            .path(&path)
            .raw_query("etag=%22123%22&version-id=v22")
            .to_string(),
    );
    let checkpointed = storage_service
        .remapper_mapped_url_builder()
        .path(&path)
        .checkpoint_query(22)
        .to_string();
    let (value, etag) = set_random_metadata(
        &client,
        ResourceLocation::content_at_resource_address(&identity, "\"123\""),
        "a",
    )
    .await;
    set_checkpoint_metadata(storage_service, &original, 22, identity).await;

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(ResourceLocation::content_at_resource_address(checkpointed, "\"123\"")),
            namespace: None,
        })
        .await
        .expect("metadata query failed");

    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![query_entry("a", value, etag)],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_metadata_for_folder_address(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{QueryMetadataRequest, QueryMetadataResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let path = get_random_path();
    let original = storage_service.remapper_original_url_builder().path(&path).to_string();
    let checkpointed = storage_service
        .remapper_mapped_url_builder()
        .path(&path)
        .checkpoint_query(32)
        .to_string();
    let (value, etag) = set_random_metadata(&client, ResourceLocation::folder_address(original), "a").await;

    let response = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(ResourceLocation::folder_address(checkpointed)),
            namespace: None,
        })
        .await
        .expect("metadata query failed");

    assert_eq!(
        response,
        QueryMetadataResponse {
            results: vec![query_entry("a", value, etag)],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_metadata_rejects_missing_checkpoint_queries(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::QueryMetadataRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let checkpointed = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .checkpoint_query(32)
        .to_string();

    let error = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(ResourceLocation::resource_address(checkpointed)),
            namespace: None,
        })
        .await
        .expect_err("metadata query of a missing checkpoint succeeded");

    assert_eq!(error.code(), Code::NotFound);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_query_metadata_with_resource_etag_rejects_missing_checkpoint_queries(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::QueryMetadataRequest;

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let checkpointed = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .checkpoint_query(32)
        .to_string();

    let error = client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(ResourceLocation::content_at_resource_address(checkpointed, "\"123\"")),
            namespace: None,
        })
        .await
        .expect_err("metadata query of a missing checkpoint succeeded");

    assert_eq!(error.code(), Code::NotFound);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_metadata_batch(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest,
    };

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let path_2 = get_random_path();
    let path_3 = get_random_path();
    let mapped_1 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .to_string();
    let mapped_2 = storage_service.remapper_mapped_url_builder().path(&path_2).to_string();
    let versioned_2 = storage_service
        .remapper_mapped_url_builder()
        .path(&path_2)
        .query("etag=abcd")
        .to_string();
    let checkpointed_3 = storage_service
        .remapper_mapped_url_builder()
        .path(&path_3)
        .checkpoint_query(33)
        .to_string();
    let checkpointed_4 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .checkpoint_query(44)
        .to_string();
    let original_3 = storage_service
        .remapper_original_url_builder()
        .path(&path_3)
        .to_string();
    set_checkpoint_metadata(
        storage_service,
        &original_3,
        33,
        storage_service
            .remapper_original_url_builder()
            .path(&path_3)
            .raw_query("etag=%22bcde%22")
            .to_string(),
    )
    .await;

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry(ResourceLocation::resource_address(&mapped_1), "key-1", None),
                update_entry(ResourceLocation::resource_address(&versioned_2), "key-2", None),
                update_entry(ResourceLocation::resource_address(&checkpointed_3), "key-3", None),
                update_entry(
                    ResourceLocation::content_at_resource_address(&mapped_2, "\"abcd\""),
                    "key-4",
                    None,
                ),
                update_entry(
                    ResourceLocation::content_at_resource_address(&checkpointed_3, "\"bcde\""),
                    "key-5",
                    None,
                ),
                update_entry(ResourceLocation::folder_address(&checkpointed_4), "key-6", None),
                update_entry(
                    ResourceLocation::resource_address(&checkpointed_3),
                    "cond-1",
                    Some("some-etag"),
                ),
                update_entry(
                    ResourceLocation::folder_address(&checkpointed_3),
                    "cond-2",
                    Some("some-etag"),
                ),
                update_entry(
                    ResourceLocation::content_at_resource_address(&checkpointed_3, "\"bcde\""),
                    "cond-3",
                    Some("some-etag"),
                ),
            ],
        })
        .await
        .expect("metadata update failed");

    assert_matches!(&response.results[0].outcome, Some(Outcome::Success(e)) if !e.etag.is_empty());
    assert_matches!(&response.results[1].outcome, Some(Outcome::Success(e)) if !e.etag.is_empty());
    assert_matches!(&response.results[2].outcome, Some(Outcome::Success(e)) if !e.etag.is_empty());
    assert_matches!(&response.results[3].outcome, Some(Outcome::Success(e)) if !e.etag.is_empty());
    assert_matches!(&response.results[4].outcome, Some(Outcome::Success(e)) if !e.etag.is_empty());
    assert_matches!(&response.results[5].outcome, Some(Outcome::Success(e)) if !e.etag.is_empty());
    assert_eq!(response.results[6], update_metadata_modified(6));
    assert_eq!(response.results[7], update_metadata_modified(7));
    assert_eq!(response.results[8], update_metadata_modified(8));
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_metadata_batch_rejects_missing_checkpoint_queries(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest,
    };

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let checkpointed_1 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .checkpoint_query(11)
        .to_string();
    let mapped_2 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .to_string();
    let checkpointed_3 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .checkpoint_query(22)
        .to_string();

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry(ResourceLocation::resource_address(checkpointed_1), "key-1", None),
                update_entry(ResourceLocation::resource_address(mapped_2), "key-2", None),
                update_entry(ResourceLocation::resource_address(checkpointed_3), "key-3", None),
            ],
        })
        .await
        .expect("metadata update failed");

    assert_eq!(response.results[0], update_missing_checkpoint(0, 11));
    assert_matches!(&response.results[1].outcome, Some(Outcome::Success(e)) if !e.etag.is_empty());
    assert_eq!(response.results[2], update_missing_checkpoint(2, 22));
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_metadata_batch_with_resource_etag_rejects_missing_checkpoint_queries(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest,
    };

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let checkpointed_1 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .checkpoint_query(11)
        .to_string();
    let mapped_2 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .to_string();
    let checkpointed_3 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .checkpoint_query(22)
        .to_string();

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry(
                    ResourceLocation::content_at_resource_address(checkpointed_1, "\"1234\""),
                    "key-1",
                    None,
                ),
                update_entry(
                    ResourceLocation::content_at_resource_address(mapped_2, "\"1234\""),
                    "key-2",
                    None,
                ),
                update_entry(
                    ResourceLocation::content_at_resource_address(checkpointed_3, "\"1234\""),
                    "key-3",
                    None,
                ),
            ],
        })
        .await
        .expect("metadata update failed");

    assert_eq!(response.results[0], update_missing_checkpoint(0, 11));
    assert_matches!(&response.results[1].outcome, Some(Outcome::Success(e)) if !e.etag.is_empty());
    assert_eq!(response.results[2], update_missing_checkpoint(2, 22));
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_batch(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{DeleteMetadataBatchRequest, DeleteMetadataBatchResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let path_2 = get_random_path();
    let path_3 = get_random_path();
    let mapped_1 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .to_string();
    let mapped_2 = storage_service.remapper_mapped_url_builder().path(&path_2).to_string();
    let versioned_2 = storage_service
        .remapper_mapped_url_builder()
        .path(&path_2)
        .query("etag=abcd")
        .to_string();
    let checkpointed_3 = storage_service
        .remapper_mapped_url_builder()
        .path(&path_3)
        .checkpoint_query(33)
        .to_string();
    let checkpointed_4 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .checkpoint_query(44)
        .to_string();
    let original_3 = storage_service
        .remapper_original_url_builder()
        .path(&path_3)
        .to_string();
    set_checkpoint_metadata(
        storage_service,
        &original_3,
        33,
        storage_service
            .remapper_original_url_builder()
            .path(&path_3)
            .raw_query("etag=%22bcde%22")
            .to_string(),
    )
    .await;

    let response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                delete_entry(ResourceLocation::resource_address(&mapped_1), "key-1", None),
                delete_entry(ResourceLocation::resource_address(&versioned_2), "key-2", None),
                delete_entry(ResourceLocation::resource_address(&checkpointed_3), "key-3", None),
                delete_entry(
                    ResourceLocation::content_at_resource_address(&mapped_2, "\"abcd\""),
                    "key-4",
                    None,
                ),
                delete_entry(
                    ResourceLocation::content_at_resource_address(&checkpointed_3, "\"bcde\""),
                    "key-5",
                    None,
                ),
                delete_entry(ResourceLocation::folder_address(&checkpointed_4), "key-6", None),
                delete_entry(
                    ResourceLocation::resource_address(&checkpointed_3),
                    "cond-1",
                    Some("some-etag"),
                ),
                delete_entry(
                    ResourceLocation::folder_address(&checkpointed_3),
                    "cond-2",
                    Some("some-etag"),
                ),
                delete_entry(
                    ResourceLocation::content_at_resource_address(&checkpointed_3, "\"bcde\""),
                    "cond-3",
                    Some("some-etag"),
                ),
            ],
        })
        .await
        .expect("metadata delete failed");

    assert_eq!(
        response,
        DeleteMetadataBatchResponse {
            results: vec![
                delete_success(0),
                delete_success(1),
                delete_success(2),
                delete_success(3),
                delete_success(4),
                delete_success(5),
                delete_metadata_modified(6),
                delete_metadata_modified(7),
                delete_metadata_modified(8),
            ],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_batch_rejects_missing_checkpoint_queries(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{DeleteMetadataBatchRequest, DeleteMetadataBatchResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let checkpointed_1 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .checkpoint_query(11)
        .to_string();
    let mapped_2 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .to_string();
    let checkpointed_3 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .checkpoint_query(22)
        .to_string();

    let response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                delete_entry(ResourceLocation::resource_address(checkpointed_1), "key-1", None),
                delete_entry(ResourceLocation::resource_address(mapped_2), "key-2", None),
                delete_entry(ResourceLocation::resource_address(checkpointed_3), "key-3", None),
            ],
        })
        .await
        .expect("metadata delete failed");

    assert_eq!(
        response,
        DeleteMetadataBatchResponse {
            results: vec![
                delete_missing_checkpoint(0, 11),
                delete_success(1),
                delete_missing_checkpoint(2, 22),
            ],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_metadata_batch_with_resource_etag_rejects_missing_checkpoint_queries(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{DeleteMetadataBatchRequest, DeleteMetadataBatchResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let checkpointed_1 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .checkpoint_query(11)
        .to_string();
    let mapped_2 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .to_string();
    let checkpointed_3 = storage_service
        .remapper_mapped_url_builder()
        .path(get_random_path())
        .checkpoint_query(22)
        .to_string();

    let response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                delete_entry(
                    ResourceLocation::content_at_resource_address(checkpointed_1, "\"1234\""),
                    "key-1",
                    None,
                ),
                delete_entry(
                    ResourceLocation::content_at_resource_address(mapped_2, "\"1234\""),
                    "key-2",
                    None,
                ),
                delete_entry(
                    ResourceLocation::content_at_resource_address(checkpointed_3, "\"1234\""),
                    "key-3",
                    None,
                ),
            ],
        })
        .await
        .expect("metadata delete failed");

    assert_eq!(
        response,
        DeleteMetadataBatchResponse {
            results: vec![
                delete_missing_checkpoint(0, 11),
                delete_success(1),
                delete_missing_checkpoint(2, 22),
            ],
        }
    );
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_checkpointed_resource_address_with_resource_etag_keeps_metadata_apart_from_the_checkpoint(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(IdentityForm::VersionId, IdentityForm::EtagOnly)] identity_form: IdentityForm,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let path = get_random_path();
    let original_address = storage_service.remapper_original_url_builder().path(&path).to_string();
    let checkpoint_address = storage_service
        .remapper_mapped_url_builder()
        .path(&path)
        .checkpoint_query(1)
        .to_string();
    set_checkpoint_metadata(
        storage_service,
        &original_address,
        1,
        identity_form.apply(
            storage_service
                .remapper_original_url_builder()
                .path(&path)
                .raw_query("etag=%22e1%22&version-id=v1")
                .to_string(),
        ),
    )
    .await;
    let (value_1, etag_1) =
        set_random_metadata(&client, ResourceLocation::resource_address(&checkpoint_address), "key").await;
    let (value_2, etag_2) = set_random_metadata(
        &client,
        ResourceLocation::content_at_resource_address(&checkpoint_address, "\"e1\""),
        "key",
    )
    .await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                get_entry(ResourceLocation::resource_address(&checkpoint_address), "key"),
                get_entry(
                    ResourceLocation::content_at_resource_address(&checkpoint_address, "\"e1\""),
                    "key",
                ),
            ],
        })
        .await
        .expect("metadata get failed");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![get_success(0, value_1, etag_1), get_success(1, value_2, etag_2)],
        }
    );
}

/// When the resource identity that a checkpoint maps to contains the version ID, the content at the checkpointed
/// resource address retains the version binding: its metadata is assigned to the versioned resource address, apart from
/// the metadata of the entire object.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_writes_to_remapped_identity_with_version_id_are_kept_apart_from_the_plain_address(
    storage_service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let client = storage_service.metadata_v1beta2_client(interface).await;
    let path = get_random_path();
    let original_address = storage_service.remapper_original_url_builder().path(&path).to_string();
    let mapped_address = storage_service.remapper_mapped_url_builder().path(&path).to_string();
    let checkpoint_address = storage_service
        .remapper_mapped_url_builder()
        .path(&path)
        .checkpoint_query(1)
        .to_string();
    set_checkpoint_metadata(
        storage_service,
        &original_address,
        1,
        storage_service
            .remapper_original_url_builder()
            .path(&path)
            .raw_query("etag=%22e1%22&version-id=v1")
            .to_string(),
    )
    .await;
    let (value_1, etag_1) = set_random_metadata(
        &client,
        ResourceLocation::content_at_resource_address(&checkpoint_address, "\"e2\""),
        "key",
    )
    .await;
    let (value_2, etag_2) = set_random_metadata(
        &client,
        ResourceLocation::content_at_resource_address(&mapped_address, "\"e2\""),
        "key",
    )
    .await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                get_entry(
                    ResourceLocation::content_at_resource_address(&checkpoint_address, "\"e2\""),
                    "key",
                ),
                get_entry(
                    ResourceLocation::content_at_resource_address(&mapped_address, "\"e2\""),
                    "key",
                ),
            ],
        })
        .await
        .expect("metadata get failed");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![get_success(0, value_1, etag_1), get_success(1, value_2, etag_2)],
        }
    );
}

/// When the resource identity that a checkpoint maps to lacks the version ID, the content at the checkpointed resource
/// address has no version binding: its metadata is assigned to the entire object, so writes through the checkpointed and
/// the plain address overlap and the last one wins.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_writes_to_remapped_identity_without_version_id_overlap_with_the_plain_address(storage_service: &Service) {
    use crate::common::clients::metadata::types::v1beta2::{GetMetadataBatchRequest, GetMetadataBatchResponse};

    let client = storage_service.metadata_v1beta2_client(Interface::Grpc).await;
    let path = get_random_path();
    let original_address = storage_service.remapper_original_url_builder().path(&path).to_string();
    let mapped_address = storage_service.remapper_mapped_url_builder().path(&path).to_string();
    let checkpoint_address = storage_service
        .remapper_mapped_url_builder()
        .path(&path)
        .checkpoint_query(1)
        .to_string();
    set_checkpoint_metadata(
        storage_service,
        &original_address,
        1,
        storage_service
            .remapper_original_url_builder()
            .path(&path)
            .raw_query("etag=%22e1%22")
            .to_string(),
    )
    .await;
    set_random_metadata(
        &client,
        ResourceLocation::content_at_resource_address(&checkpoint_address, "\"e2\""),
        "key",
    )
    .await;
    let (value, etag) = set_random_metadata(
        &client,
        ResourceLocation::content_at_resource_address(&mapped_address, "\"e2\""),
        "key",
    )
    .await;

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![
                get_entry(
                    ResourceLocation::content_at_resource_address(&checkpoint_address, "\"e2\""),
                    "key",
                ),
                get_entry(
                    ResourceLocation::content_at_resource_address(&mapped_address, "\"e2\""),
                    "key",
                ),
            ],
        })
        .await
        .expect("metadata get failed");

    assert_eq!(
        response,
        GetMetadataBatchResponse {
            results: vec![get_success(0, value.clone(), etag.clone()), get_success(1, value, etag)],
        }
    );
}

async fn fileobject_v1beta2_client(service: &Service) -> FileObjectServiceClient<Channel> {
    FileObjectServiceClient::new(service.grpc_channel().await)
}

/// Write two versions to the original address of `path` and record them as checkpoints 1 and 2 the way the
/// Nucleus migration does. Returns the content of each version.
async fn write_checkpointed_versions(service: &Service, path: &str, identity_form: IdentityForm) -> Vec<Bytes> {
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;
    let metadata_client = service.metadata_v1alpha_client(Interface::Grpc).await;
    let original_address = service.remapper_original_url_builder().path(path).to_string();
    let mut checkpoints = Vec::new();
    let mut contents = Vec::new();
    for (checkpoint, len) in [(1, 23), (2, 29)] {
        let (resource_info, content) = fileobject_client
            .write_random_object(&original_address, len)
            .await
            .expect("object write failed");
        checkpoints.push((checkpoint, identity_form.apply(resource_info.unwrap_identity())));
        contents.push(content);
    }
    metadata_client
        .set_checkpoint_metadata(original_address, checkpoints)
        .await
        .expect("checkpoint metadata set failed");

    contents
}

/// Write one version with identical content to the original address of `path` per identity form and record them
/// as checkpoints 1, 2 and so on by those forms the way the Nucleus migration does.
async fn write_same_content_checkpointed_versions(
    service: &Service,
    path: impl AsRef<str>,
    identity_forms: impl IntoIterator<Item = IdentityForm>,
) {
    use common::clients::fileobject::types::v1alpha::WriteParameters;

    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;
    let metadata_client = service.metadata_v1alpha_client(Interface::Grpc).await;
    let original_address = service.remapper_original_url_builder().path(path).to_string();
    let content = get_random_bytes(31);
    let mut checkpoints = Vec::new();
    for (checkpoint, identity_form) in (1..).zip(identity_forms) {
        let (resource_info, _) = fileobject_client
            .write_object(
                WriteParameters {
                    destination_resource_address: original_address.clone(),
                    data_object_size: content.len() as u64,
                    ..Default::default()
                },
                content.clone(),
            )
            .await
            .expect("object write failed");
        checkpoints.push((checkpoint, identity_form.apply(resource_info.unwrap_identity())));
    }
    metadata_client
        .set_checkpoint_metadata(original_address, checkpoints)
        .await
        .expect("checkpoint metadata set failed");
}

/// Write two instances to the original address of `path` on storage without versions, the second overwriting the
/// first, and record them as checkpoints 1 and 2 by their etag-only identities the way the Nucleus migration does.
async fn write_unversioned_checkpointed_versions(service: &Service, path: &str) {
    let fileobject_client = service.fileobject_v1alpha_client(Interface::Grpc).await;
    let metadata_client = service.metadata_v1alpha_client(Interface::Grpc).await;
    let original_address = service.remapper_original_url_builder().path(path).to_string();
    let mut checkpoints = Vec::new();
    for (checkpoint, len) in [(1, 23), (2, 29)] {
        let (resource_info, _) = fileobject_client
            .write_random_object(&original_address, len)
            .await
            .expect("object write failed");
        let identity = resource_info.unwrap_identity();
        assert!(
            !identity.contains("version-id="),
            "the s3 unversioned test bucket must not be versioned"
        );
        checkpoints.push((checkpoint, identity));
    }
    metadata_client
        .set_checkpoint_metadata(original_address, checkpoints)
        .await
        .expect("checkpoint metadata set failed");
}

fn etag_versioned_address(address: &str, etag: &str) -> String {
    let query = form_urlencoded::Serializer::new(String::new())
        .append_pair("etag", etag)
        .finish();

    format!("{address}?{query}")
}

async fn write_v1beta2(service: &Service, address: &str, content: Bytes) -> Result<ResourceInfo, Status> {
    use async_stream::stream;
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::{
        write_request::WriteRequestType, write_response::WriteResponseType, Chunk, UploadPreference, WriteParameters,
        WriteRequest,
    };

    let params = WriteParameters {
        destination_resource_address: address.to_string(),
        data_object_size: content.len() as u64,
        upload_preference: Some(UploadPreference::Body.into()),
        ..Default::default()
    };
    let requests = Box::pin(stream! {
        yield WriteRequest { write_request_type: Some(WriteRequestType::Params(params)) };
        yield WriteRequest { write_request_type: Some(WriteRequestType::Chunk(Chunk { chunk: content })) };
    });
    let mut responses = fileobject_v1beta2_client(service)
        .await
        .write(request_with_headers(requests))
        .await?
        .into_inner();
    while let Some(response) = responses.try_next().await? {
        if let Some(WriteResponseType::ResourceInfo(resource_info)) = response.write_response_type {
            return Ok(resource_info);
        }
    }

    panic!("resource info is missing from the write response");
}

async fn stat_v1beta2(service: &Service, address: &str) -> Result<ResourceInfo, Status> {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::StatRequest;

    fileobject_v1beta2_client(service)
        .await
        .stat(request_with_headers(StatRequest {
            resource_address: address.to_string(),
        }))
        .await
        .map(|response| response.into_inner().resource_info.expect("resource info is missing"))
}

async fn read_v1beta2(service: &Service, address: &str) -> Result<(ResourceInfo, Bytes), Status> {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::{
        read_response::ReplyType, DownloadPreference, ReadRequest,
    };

    let responses: Vec<_> = fileobject_v1beta2_client(service)
        .await
        .read(request_with_headers(ReadRequest {
            resource_address: address.to_string(),
            download_preference: Some(DownloadPreference::Body.into()),
            if_match_etag: None,
        }))
        .await?
        .into_inner()
        .try_collect()
        .await?;

    let mut resource_info = None::<ResourceInfo>;
    let mut content = Vec::new();
    for response in responses {
        match response.reply_type.expect("reply type is missing") {
            ReplyType::ResourceInfo(info) => resource_info = Some(info),
            ReplyType::Chunk(chunk) => content.extend_from_slice(&chunk.chunk),
            other => panic!("unexpected read reply: {other:?}"),
        }
    }

    Ok((resource_info.expect("resource info is missing"), content.into()))
}

/// Record `identity` as the checkpoint `checkpoint` of the original address of `path` the way the Nucleus migration
/// does.
async fn set_checkpoint_metadata(
    service: &Service,
    resource_address: impl Into<String>,
    checkpoint: u64,
    resource_identity: impl Into<String>,
) {
    service
        .metadata_v1alpha_client(Interface::Grpc)
        .await
        .set_checkpoint_metadata(resource_address, [(checkpoint, resource_identity)])
        .await
        .expect("checkpoint metadata set failed");
}

async fn set_random_metadata(client: &MetadataClient, location: ResourceLocation, key: &str) -> (Value, String) {
    use crate::common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest,
    };

    let entry = update_entry(location, key, None);
    let value = entry.user_metadata.clone().expect("metadata value is missing");
    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest { requests: vec![entry] })
        .await
        .expect("metadata set failed");

    match response.results.into_iter().next().and_then(|entry| entry.outcome) {
        Some(Outcome::Success(success)) => (value, success.etag),
        outcome => panic!("metadata set failed: {outcome:?}"),
    }
}

fn get_entry(location: ResourceLocation, key: &str) -> GetMetadataBatchRequestEntry {
    GetMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: key.into(),
        namespace: None,
    }
}

fn get_success(request_index: u32, value: Value, etag: String) -> GetMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::{
        get_metadata_batch_response_entry::Outcome, UserMetadataValue,
    };

    GetMetadataBatchResponseEntry {
        request_index,
        outcome: Some(Outcome::Success(UserMetadataValue {
            value: Some(value),
            etag,
        })),
    }
}

fn get_missing_checkpoint(request_index: u32, checkpoint: u64) -> GetMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::{
        get_metadata_batch_response_entry::Outcome, BatchErrorEntry,
    };

    GetMetadataBatchResponseEntry {
        request_index,
        outcome: Some(Outcome::Error(BatchErrorEntry {
            code: batch_error_entry::Code::NotFound as i32,
            message: format!("checkpoint metadata is missing for #{checkpoint}"),
        })),
    }
}

fn query_entry(key: &str, value: Value, etag: String) -> QueryMetadataResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::UserMetadataValue;

    QueryMetadataResponseEntry {
        user_metadata_key: key.into(),
        user_metadata: Some(UserMetadataValue {
            value: Some(value),
            etag,
        }),
    }
}

fn update_entry(location: ResourceLocation, key: &str, expected_etag: Option<&str>) -> UpdateMetadataBatchRequestEntry {
    use storage_service_protos::google::protobuf::value::Kind;

    UpdateMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: key.into(),
        user_metadata: Some(Value {
            kind: Some(Kind::StringValue(get_random_alphanumeric_string(32))),
        }),
        expected_etag: expected_etag.map(Into::into),
        namespace: None,
    }
}

fn update_error(
    request_index: u32,
    code: batch_error_entry::Code,
    message: String,
) -> UpdateMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, BatchErrorEntry,
    };

    UpdateMetadataBatchResponseEntry {
        request_index,
        outcome: Some(Outcome::Error(BatchErrorEntry {
            code: code as i32,
            message,
        })),
    }
}

fn update_metadata_modified(request_index: u32) -> UpdateMetadataBatchResponseEntry {
    update_error(
        request_index,
        batch_error_entry::Code::FailedPrecondition,
        "metadata was modified".into(),
    )
}

fn update_missing_checkpoint(request_index: u32, checkpoint: u64) -> UpdateMetadataBatchResponseEntry {
    update_error(
        request_index,
        batch_error_entry::Code::NotFound,
        format!("checkpoint metadata is missing for #{checkpoint}"),
    )
}

fn delete_entry(location: ResourceLocation, key: &str, expected_etag: Option<&str>) -> DeleteMetadataBatchRequestEntry {
    DeleteMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: key.into(),
        expected_etag: expected_etag.map(Into::into),
        namespace: None,
    }
}

fn delete_success(request_index: u32) -> DeleteMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::{
        delete_metadata_batch_response_entry::Outcome, DeleteMetadataBatchResponseEntrySuccess,
    };

    DeleteMetadataBatchResponseEntry {
        request_index,
        outcome: Some(Outcome::Success(DeleteMetadataBatchResponseEntrySuccess {})),
    }
}

fn delete_error(
    request_index: u32,
    code: batch_error_entry::Code,
    message: String,
) -> DeleteMetadataBatchResponseEntry {
    use crate::common::clients::metadata::types::v1beta2::{
        delete_metadata_batch_response_entry::Outcome, BatchErrorEntry,
    };

    DeleteMetadataBatchResponseEntry {
        request_index,
        outcome: Some(Outcome::Error(BatchErrorEntry {
            code: code as i32,
            message,
        })),
    }
}

fn delete_metadata_modified(request_index: u32) -> DeleteMetadataBatchResponseEntry {
    delete_error(
        request_index,
        batch_error_entry::Code::FailedPrecondition,
        "metadata was modified".into(),
    )
}

fn delete_missing_checkpoint(request_index: u32, checkpoint: u64) -> DeleteMetadataBatchResponseEntry {
    delete_error(
        request_index,
        batch_error_entry::Code::NotFound,
        format!("checkpoint metadata is missing for #{checkpoint}"),
    )
}
