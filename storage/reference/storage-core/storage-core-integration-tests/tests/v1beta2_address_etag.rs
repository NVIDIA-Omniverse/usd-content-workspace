// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Integration coverage for the v1beta2 address+etag surface:
// - resource_address, versioned_resource_address and etag on responses,
// - if_match_etag optimistic locking on Read / Write / Delete,
// - the Copy / Move RPCs (success, etag mismatch, fail_if_exists),
// - versioned addresses on EnumerateVersions.
//
// These exercise real backends and are env-gated like the sibling integration tests: they no-op
// when the corresponding writable fixture is not configured.

use assert_matches::assert_matches;
use bytes::Bytes;
use rstest::*;
use tonic::Code;
use tracing::debug;

use storage_core::traits::fileobject::v1alpha::GetOptimisticLockingSupportRequest;
use storage_core::traits::fileobject::v1beta2::copy_request::DestinationPrecondition as CopyDestinationPrecondition;
use storage_core::traits::fileobject::v1beta2::move_request::DestinationPrecondition as MoveDestinationPrecondition;
use storage_core::traits::fileobject::v1beta2::*;
use storage_core::traits::versioning::v1beta2::EnumerateVersionsRequest;
use storage_core_integration_tests::fixture::*;
use storage_core_integration_tests::storage_fixture;
use storage_core_test::service::{ApiVersion, Interface};

type FileClient = Box<dyn storage_core_test::clients::traits::v1beta2::FileObjectV1Beta2>;

/// v1beta2 has no capability RPCs, so the conditional-operation support the backend reports is read
/// through the v1alpha service of the same runner.
async fn optimistic_locking_support(
    storage_fixture: &StorageFixture,
    backend: Backend,
    cache: Cache,
    resource_address: &str,
) -> storage_core::traits::fileobject::v1alpha::GetOptimisticLockingSupportResponse {
    storage_fixture
        .file_object_client(backend, cache, Interface::Grpc, ApiVersion::V1Alpha)
        .await
        .get_optimistic_locking_support(GetOptimisticLockingSupportRequest {
            resource_address: resource_address.to_string(),
        })
        .await
        .expect("get_optimistic_locking_support should succeed")
}

/// Write `data` to `resource_address` (create/overwrite) and return the written `ResourceInfo`.
async fn write_returning_info(client: &mut FileClient, resource_address: &str, data: &[u8]) -> ResourceInfo {
    let response = client
        .write(
            WriteParameters {
                destination_resource_address: resource_address.to_string(),
                if_match_etag: None,
                fail_if_exists: None,
                data_object_size: data.len() as u64,
                upload_preference: Some(UploadPreference::Body.into()),
            },
            Bytes::copy_from_slice(data),
        )
        .await
        .expect("write should succeed");
    let write_response::WriteResponseType::ResourceInfo(resource_info) = response
        .write_response_type
        .expect("write should return a response type")
    else {
        panic!("body write should return resource info");
    };
    assert_strong_etag(&resource_info.etag);
    resource_info
}

/// v1beta2 reports a strong ETag (RFC 9110 section 8.8.3): always present, quoted, never weak.
fn assert_strong_etag(etag: &str) {
    assert!(
        etag.len() >= 2 && etag.starts_with('"') && etag.ends_with('"'),
        "etag {etag:?} must be a quoted strong entity-tag"
    );
}

/// Stat an address (through whatever cache the client's service has) and return its etag.
async fn stat_etag(client: &mut FileClient, resource_address: &str) -> String {
    client
        .stat(StatRequest {
            resource_address: resource_address.to_string(),
        })
        .await
        .expect("stat should succeed")
        .resource_info
        .expect("stat must return resource_info")
        .etag
}

/// Read the exact instance via Read and return the first `ResourceInfo` message.
async fn read_info(
    client: &mut FileClient,
    resource_address: &str,
    if_match_etag: Option<String>,
) -> Result<ResourceInfo, Code> {
    read_info_as(client, resource_address, if_match_etag, DownloadPreference::Body).await
}

/// As [`read_info`], asking for `download_preference`.
async fn read_info_as(
    client: &mut FileClient,
    resource_address: &str,
    if_match_etag: Option<String>,
    download_preference: DownloadPreference,
) -> Result<ResourceInfo, Code> {
    use futures::StreamExt;
    let mut stream = client
        .read(ReadRequest {
            resource_address: resource_address.to_string(),
            download_preference: Some(download_preference.into()),
            if_match_etag,
        })
        .await
        .map_err(|s| s.code())?;
    match stream
        .next()
        .await
        .expect("stream should yield a message")
        .map_err(|s| s.code())?
    {
        ReadResponse {
            reply_type: Some(read_response::ReplyType::ResourceInfo(info)),
        } => Ok(info),
        other => panic!("expected ResourceInfo first, got {other:?}"),
    }
}

/// Read an object's body so move tests verify the bytes, not just response metadata.
async fn read_body_from_address(client: &mut FileClient, resource_address: &str) -> Vec<u8> {
    use futures::StreamExt;
    let mut stream = client
        .read(ReadRequest {
            resource_address: resource_address.to_string(),
            download_preference: Some(DownloadPreference::Body.into()),
            if_match_etag: None,
        })
        .await
        .expect("read should succeed");
    let first = stream
        .next()
        .await
        .expect("read should return resource info")
        .expect("read should succeed");
    assert_matches!(first.reply_type, Some(read_response::ReplyType::ResourceInfo(_)));
    let mut body = Vec::new();
    while let Some(reply) = stream.next().await {
        match reply.expect("read should succeed").reply_type {
            Some(read_response::ReplyType::Chunk(chunk)) => body.extend_from_slice(&chunk.chunk),
            other => panic!("expected a body chunk, got {other:?}"),
        }
    }
    body
}

/// address + etag are populated as first-class fields on Stat / Write / Read responses.
#[rstest]
#[test_log::test(tokio::test)]
async fn address_and_etag_present_on_responses(
    storage_fixture: &StorageFixture,
    #[values(Backend::S3, Backend::Azure, Backend::Minio)] backend: Backend,
    #[values(Access::PrivateKey, Access::Versioned)] access: Access,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    // The stat and small-object caches round-trip ResourceInfo through their own stored shape, so a
    // field they forget to persist disappears only on a cache hit. Running this with the caches off
    // is what let the versioned address ship broken on the cached read path.
    #[values(Cache::Disabled, Cache::Stat, Cache::List)] cache: Cache,
) {
    address_and_etag_present_on_responses_impl(storage_fixture, backend, access, interface, cache).await
}

async fn address_and_etag_present_on_responses_impl(
    storage_fixture: &StorageFixture,
    backend: Backend,
    access: Access,
    interface: Interface,

    cache: Cache,
) {
    let api_version = ApiVersion::V1Alpha; // for the fixture's temp directory
    let Some(temp_dir) = storage_fixture
        .temp_directory(backend, access, cache, api_version)
        .await
    else {
        debug!("Skipping — no writable fixture for {:?}", backend);
        return;
    };
    let mut client = storage_fixture
        .file_object_v1beta2_client(backend, cache, interface)
        .await;
    let address = format!("{}/etag-present.bin", temp_dir.url());

    // Write.
    let write_info = write_returning_info(&mut client, &address, b"etag present test").await;
    assert!(
        !write_info.resource_address.is_empty(),
        "write must return a resource_address"
    );
    assert!(!write_info.etag.is_empty(), "write must return an etag");

    // Stat.
    let stat_info = client
        .stat(StatRequest {
            resource_address: address.clone(),
        })
        .await
        .expect("stat should succeed")
        .resource_info
        .expect("stat should return resource info");
    assert!(
        !stat_info.resource_address.is_empty(),
        "stat must return a resource_address"
    );
    assert!(!stat_info.etag.is_empty(), "stat must return an etag");

    // Read.
    let read_info = read_info(&mut client, &address, None)
        .await
        .expect("read should succeed");
    assert!(
        !read_info.resource_address.is_empty(),
        "read must return a resource_address"
    );
    assert!(!read_info.etag.is_empty(), "read must return an etag");

    // resource_address is the plain address a later Write, Delete or Move must be given, and the
    // versioned form travels in its own field. Asserting only that both are non-empty is what let a
    // build ship with the versioned address sitting in resource_address, so check the split itself.
    for (label, info) in [("write", &write_info), ("stat", &stat_info), ("read", &read_info)] {
        assert!(
            !info.resource_address.contains("version-id=") && !info.resource_address.contains("versionId="),
            "{label} resource_address must be the plain address, got {}",
            info.resource_address
        );
        if let Some(versioned) = info.versioned_resource_address.as_deref() {
            assert_ne!(
                versioned, info.resource_address,
                "{label} versioned_resource_address must name the instance, not repeat the plain address"
            );
            assert!(
                versioned.starts_with(&info.resource_address),
                "{label} versioned_resource_address must extend the plain address, got {versioned}"
            );
        }
    }
    if access == Access::Versioned {
        let versioned = write_info
            .versioned_resource_address
            .as_deref()
            .expect("versioned write must return a versioned_resource_address");
        assert_eq!(stat_info.versioned_resource_address.as_deref(), Some(versioned));
        assert_eq!(read_info.versioned_resource_address.as_deref(), Some(versioned));
    } else {
        // Storage without versions has no versioned address: the plain resource_address already names
        // the only instance, and the etag validates it. Nothing may be synthesized in its place.
        for (label, info) in [("write", &write_info), ("stat", &stat_info), ("read", &read_info)] {
            assert_eq!(
                info.versioned_resource_address, None,
                "{label} on storage without versions must not report a versioned_resource_address"
            );
        }
    }

    // The contract's whole point: what Stat hands back can be fed straight to Delete.
    client
        .delete(DeleteRequest {
            resource_address: stat_info.resource_address.clone(),
            if_match_etag: None,
        })
        .await
        .expect("the resource_address returned by stat must be accepted by delete");
}

/// Read with a matching etag succeeds; a mismatched etag fails with FAILED_PRECONDITION.
#[rstest]
#[test_log::test(tokio::test)]
async fn if_match_etag_conditional_read(
    storage_fixture: &StorageFixture,
    #[values(Backend::S3, Backend::Azure, Backend::Minio)] backend: Backend,
    #[values(Access::PrivateKey, Access::Versioned)] access: Access,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    // Cache::Stat config enables small_object_cache as well as stat_cache.
    #[values(Cache::Disabled, Cache::Stat)] cache: Cache,
) {
    let api_version = ApiVersion::V1Alpha; // for the fixture's temp directory
    let Some(temp_dir) = storage_fixture
        .temp_directory(backend, access, cache, api_version)
        .await
    else {
        debug!("Skipping — no writable fixture for {:?}", backend);
        return;
    };
    let mut client = storage_fixture
        .file_object_v1beta2_client(backend, cache, interface)
        .await;
    let address = format!("{}/if-match-read.bin", temp_dir.url());
    let write_info = write_returning_info(&mut client, &address, b"conditional read").await;
    let etag = write_info.etag.clone();

    // Consume the body to warm small_object_cache before checking the wrong-validator path.
    assert_eq!(read_body_from_address(&mut client, &address).await, b"conditional read");

    // Matching etag → ok.
    let conditional_info = read_info(&mut client, &address, Some(etag.clone()))
        .await
        .expect("read with matching if_match_etag should succeed");
    // It describes the instance read, as a stat of the address does: the same etag and versioned
    // address, which read the instance back.
    let stat_info = client
        .stat(StatRequest {
            resource_address: address.clone(),
        })
        .await
        .expect("stat should succeed")
        .resource_info
        .expect("stat must report a resource info");
    assert_eq!(conditional_info.etag, stat_info.etag);
    assert_eq!(
        conditional_info.versioned_resource_address,
        stat_info.versioned_resource_address
    );

    // Mismatched etag → FAILED_PRECONDITION.
    let err = read_info(&mut client, &address, Some("\"deadbeef-not-the-etag\"".to_string()))
        .await
        .expect_err("read with mismatched if_match_etag should fail");
    assert_matches!(err, Code::FailedPrecondition);

    // A redirect only presigns, so the mismatch must fail the call itself rather than succeed with
    // a redirect that the backend rejects once the client follows it.
    read_info_as(&mut client, &address, Some(etag.clone()), DownloadPreference::Redirect)
        .await
        .expect("redirect read with matching if_match_etag should succeed");
    let err = read_info_as(
        &mut client,
        &address,
        Some("\"deadbeef-not-the-etag\"".to_string()),
        DownloadPreference::Redirect,
    )
    .await
    .expect_err("redirect read with mismatched if_match_etag should fail");
    assert_matches!(err, Code::FailedPrecondition);

    if access == Access::Versioned {
        let versioned_address = write_info
            .versioned_resource_address
            .expect("a versioned write must return a versioned address");
        let versioned_stat = client
            .stat(StatRequest {
                resource_address: versioned_address.clone(),
            })
            .await
            .expect("stat on the versioned address should succeed")
            .resource_info
            .expect("versioned stat must return resource info");
        assert_eq!(versioned_stat.etag, etag);
        assert_eq!(
            versioned_stat.versioned_resource_address.as_deref(),
            Some(versioned_address.as_str())
        );

        read_info(&mut client, &versioned_address, Some(etag))
            .await
            .expect("read on the versioned address with matching etag should succeed");
        let err = read_info(
            &mut client,
            &versioned_address,
            Some("\"deadbeef-not-the-etag\"".to_string()),
        )
        .await
        .expect_err("versioned read with mismatched if_match_etag should fail");
        assert_matches!(err, Code::FailedPrecondition);
    }
}

/// Write with a matching etag succeeds; a mismatched etag fails with FAILED_PRECONDITION.
#[rstest]
#[test_log::test(tokio::test)]
async fn if_match_etag_conditional_write(
    storage_fixture: &StorageFixture,
    #[values(Backend::S3, Backend::Azure, Backend::Minio)] backend: Backend,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    if_match_etag_conditional_write_impl(storage_fixture, backend, interface).await
}

async fn if_match_etag_conditional_write_impl(
    storage_fixture: &StorageFixture,
    backend: Backend,
    interface: Interface,
) {
    let (api_version, cache) = (ApiVersion::V1Alpha, Cache::Disabled);
    let Some(temp_dir) = storage_fixture
        .temp_directory(backend, Access::PrivateKey, cache, api_version)
        .await
    else {
        debug!("Skipping — no writable fixture for {:?}", backend);
        return;
    };
    let mut client = storage_fixture
        .file_object_v1beta2_client(backend, cache, interface)
        .await;
    let address = format!("{}/if-match-write.bin", temp_dir.url());
    let etag = write_returning_info(&mut client, &address, b"v1").await.etag;

    // Matching etag (current head) → overwrite succeeds.
    let data = b"v2";
    client
        .write(
            WriteParameters {
                destination_resource_address: address.clone(),
                if_match_etag: Some(etag),
                fail_if_exists: None,
                data_object_size: data.len() as u64,
                upload_preference: Some(UploadPreference::Body.into()),
            },
            Bytes::copy_from_slice(data),
        )
        .await
        .expect("write with matching if_match_etag should succeed");

    // Mismatched etag → FAILED_PRECONDITION.
    let data = b"v3";
    let err = client
        .write(
            WriteParameters {
                destination_resource_address: address.clone(),
                if_match_etag: Some("\"deadbeef-not-the-etag\"".to_string()),
                fail_if_exists: None,
                data_object_size: data.len() as u64,
                upload_preference: Some(UploadPreference::Body.into()),
            },
            Bytes::copy_from_slice(data),
        )
        .await
        .expect_err("write with mismatched if_match_etag should fail");
    assert_matches!(err.code(), Code::FailedPrecondition);

    // A redirect write only hands out a presigned URL, so the mismatch must fail the call itself.
    let err = client
        .write(
            WriteParameters {
                destination_resource_address: address.clone(),
                if_match_etag: Some("\"deadbeef-not-the-etag\"".to_string()),
                fail_if_exists: None,
                data_object_size: data.len() as u64,
                upload_preference: Some(UploadPreference::Redirect.into()),
            },
            Bytes::copy_from_slice(data),
        )
        .await
        .expect_err("redirect write with mismatched if_match_etag should fail");
    assert_matches!(err.code(), Code::FailedPrecondition);
}

/// Delete with a mismatched etag fails with FAILED_PRECONDITION; a matching etag succeeds.
#[rstest]
#[test_log::test(tokio::test)]
async fn if_match_etag_conditional_delete(
    storage_fixture: &StorageFixture,
    #[values(Backend::S3, Backend::Azure, Backend::Minio)] backend: Backend,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    if_match_etag_conditional_delete_impl(storage_fixture, backend, interface).await
}

async fn if_match_etag_conditional_delete_impl(
    storage_fixture: &StorageFixture,
    backend: Backend,
    interface: Interface,
) {
    let (api_version, cache) = (ApiVersion::V1Alpha, Cache::Disabled);
    let Some(temp_dir) = storage_fixture
        .temp_directory(backend, Access::PrivateKey, cache, api_version)
        .await
    else {
        debug!("Skipping — no writable fixture for {:?}", backend);
        return;
    };
    let mut client = storage_fixture
        .file_object_v1beta2_client(backend, cache, interface)
        .await;
    let address = format!("{}/if-match-delete.bin", temp_dir.url());
    let etag = write_returning_info(&mut client, &address, b"to be deleted").await.etag;

    // Conditional delete is not supported on every backend — MinIO/GCP DeleteObject does not honor
    // If-Match — and the service reports this via GetOptimisticLockingSupport (same as the deprecated
    // previous_version path). Respect the reported capability rather than asserting behavior the backend
    // disclaims; if_match_etag matches the previous_version delete semantics on every backend.
    let supports_delete = optimistic_locking_support(storage_fixture, backend, cache, &address)
        .await
        .supports_delete;
    if !supports_delete {
        debug!("Skipping conditional-delete assertions — backend does not support it ({backend:?})");
        client
            .delete(DeleteRequest {
                resource_address: address.clone(),
                if_match_etag: None,
            })
            .await
            .expect("unconditional cleanup delete should succeed");
        return;
    }

    // Mismatched etag → FAILED_PRECONDITION.
    let err = client
        .delete(DeleteRequest {
            resource_address: address.clone(),
            if_match_etag: Some("\"deadbeef-not-the-etag\"".to_string()),
        })
        .await
        .expect_err("delete with mismatched if_match_etag should fail");
    assert_matches!(err.code(), Code::FailedPrecondition);

    // Matching etag → ok.
    client
        .delete(DeleteRequest {
            resource_address: address.clone(),
            if_match_etag: Some(etag),
        })
        .await
        .expect("delete with matching if_match_etag should succeed");
}

/// Copy / Move: success returns address+etag; fail_if_exists and a mismatched
/// if_match_etag are rejected. Runs under every cache mode so the stat/list cache invalidation for
/// both RPCs is exercised: each mutated address is statted before the mutation and must reflect it
/// afterwards.
#[rstest]
#[test_log::test(tokio::test)]
async fn copy_and_move_object(
    storage_fixture: &StorageFixture,
    #[values(Backend::S3, Backend::Azure, Backend::Minio)] backend: Backend,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(Cache::Disabled, Cache::Stat, Cache::List)] cache: Cache,
) {
    let api_version = ApiVersion::V1Alpha; // for the fixture's temp directory
    let Some(temp_dir) = storage_fixture
        .temp_directory(backend, Access::PrivateKey, cache, api_version)
        .await
    else {
        debug!("Skipping — no writable fixture for {:?}", backend);
        return;
    };
    let mut client = storage_fixture
        .file_object_v1beta2_client(backend, cache, interface)
        .await;

    let source = format!("{}/copy-move-source.bin", temp_dir.url());
    let source_info = write_returning_info(&mut client, &source, b"copy/move source").await;
    let source_etag = source_info.etag.clone();

    // Copy success → address + etag populated. The destination already exists and its stat
    // is cached first, so the post-copy stat proves the copy invalidated it.
    let copy_dst = format!("{}/copy-from-address-dst.bin", temp_dir.url());
    write_returning_info(&mut client, &copy_dst, b"copy destination before copy").await;
    let stale_copy_dst_etag = stat_etag(&mut client, &copy_dst).await;
    let copy_response = client
        .copy(CopyRequest {
            source_resource_address: source.clone(),
            destination_resource_address: copy_dst.clone(),
            if_match_source_etag: Some(source_etag.clone()),
            destination_precondition: None,
        })
        .await
        .expect("copy should succeed");
    assert!(
        !copy_response
            .resource_info
            .as_ref()
            .expect("response must carry resource_info")
            .resource_address
            .is_empty(),
        "copy must return a resource_address"
    );
    assert!(
        !copy_response
            .resource_info
            .as_ref()
            .expect("response must carry resource_info")
            .etag
            .is_empty(),
        "copy must return an etag"
    );
    let copied_etag = copy_response
        .resource_info
        .as_ref()
        .expect("resource_info")
        .etag
        .clone();
    assert_ne!(copied_etag, stale_copy_dst_etag, "copy must replace the destination");
    assert_eq!(
        stat_etag(&mut client, &copy_dst).await,
        copied_etag,
        "stat after copy must not serve the cached pre-copy destination"
    );
    assert_eq!(
        read_body_from_address(&mut client, &copy_dst).await,
        b"copy/move source"
    );

    // The conditional (create-only / if-match) copy behaviors are only enforced where the backend
    // supports them — MinIO/GCP CopyObject does not honor x-amz-copy-source-if-* — so gate those
    // assertions on the reported capability.
    let supports = optimistic_locking_support(storage_fixture, backend, cache, &source).await;

    // Omitting the source validator uses the current source on every backend. Azure resolves
    // its etag with a stat before Copy Blob; S3 copies without a source condition.
    let unguarded_copy_dst = format!("{}/copy-without-source-match.bin", temp_dir.url());
    let unguarded_copy = client
        .copy(CopyRequest {
            source_resource_address: source.clone(),
            destination_resource_address: unguarded_copy_dst.clone(),
            if_match_source_etag: None,
            destination_precondition: None,
        })
        .await
        .expect("copy without source etag should succeed")
        .resource_info
        .expect("copy response must carry resource_info");
    assert_eq!(unguarded_copy.resource_address, unguarded_copy_dst);
    assert!(!unguarded_copy.etag.is_empty(), "unguarded copy must return an etag");

    // The matching destination validator succeeds where conditional copy is supported.
    if supports.supports_copy {
        let matched_copy = client
            .copy(CopyRequest {
                source_resource_address: source.clone(),
                destination_resource_address: unguarded_copy_dst.clone(),
                if_match_source_etag: Some(source_etag.clone()),
                destination_precondition: Some(CopyDestinationPrecondition::IfMatchDestinationEtag(
                    unguarded_copy.etag.clone(),
                )),
            })
            .await
            .expect("copy with matching destination etag should succeed")
            .resource_info
            .expect("copy response must carry resource_info");
        assert_eq!(matched_copy.resource_address, unguarded_copy_dst);
        assert!(!matched_copy.etag.is_empty(), "matched copy must return an etag");
    }

    // Copy with an explicitly empty source_etag → INVALID_ARGUMENT. source_etag is optional
    // (omit it to copy the current source), but an empty string is a caller error on every backend.
    let err = client
        .copy(CopyRequest {
            source_resource_address: source.clone(),
            destination_resource_address: copy_dst.clone(),
            if_match_source_etag: Some(String::new()),
            destination_precondition: None,
        })
        .await
        .expect_err("copy with empty source_etag should fail");
    assert_matches!(err.code(), Code::InvalidArgument);

    // Copy with fail_if_exists onto the existing destination → ALREADY_EXISTS.
    if supports.supports_copy_fail_if_exists {
        let err = client
            .copy(CopyRequest {
                source_resource_address: source.clone(),
                destination_resource_address: copy_dst.clone(),
                if_match_source_etag: Some(source_etag.clone()),
                destination_precondition: Some(CopyDestinationPrecondition::FailIfExists(true)),
            })
            .await
            .expect_err("copy with fail_if_exists onto existing should fail");
        assert_matches!(err.code(), Code::AlreadyExists);
    }

    // Copy with a mismatched destination if_match_etag → FAILED_PRECONDITION.
    if supports.supports_copy {
        let err = client
            .copy(CopyRequest {
                source_resource_address: source.clone(),
                destination_resource_address: copy_dst.clone(),
                if_match_source_etag: Some(source_etag.clone()),
                destination_precondition: Some(CopyDestinationPrecondition::IfMatchDestinationEtag(
                    "\"deadbeef-not-the-etag\"".to_string(),
                )),
            })
            .await
            .expect_err("copy with mismatched if_match_etag should fail");
        assert_matches!(err.code(), Code::FailedPrecondition);
    }

    // Copy with a stale source_etag (source exists but no longer matches) → FAILED_PRECONDITION.
    // Only backends that honor copy-source-if-match enforce this (MinIO/GCP do not).
    if supports.supports_copy {
        let stale_dst = format!("{}/copy-from-address-stale.bin", temp_dir.url());
        let err = client
            .copy(CopyRequest {
                source_resource_address: source.clone(),
                destination_resource_address: stale_dst,
                if_match_source_etag: Some("\"deadbeef-not-the-source-etag\"".to_string()),
                destination_precondition: None,
            })
            .await
            .expect_err("copy with stale source_etag should fail");
        assert_matches!(err.code(), Code::FailedPrecondition);
    }

    // Move with an explicitly empty source_etag → INVALID_ARGUMENT on every backend.
    let err = client
        .move_object(MoveRequest {
            source_resource_address: copy_dst.clone(),
            destination_resource_address: format!("{}/move-from-address-missing.bin", temp_dir.url()),
            if_match_source_etag: Some(String::new()),
            destination_precondition: None,
        })
        .await
        .expect_err("move_object with empty source_etag should fail");
    assert_matches!(err.code(), Code::InvalidArgument);

    // Move with a stale source_etag → FAILED_PRECONDITION (only where copy-source-if-match
    // is honored; MinIO/GCP do not enforce it).
    if supports.supports_move {
        let err = client
            .move_object(MoveRequest {
                source_resource_address: copy_dst.clone(),
                destination_resource_address: format!("{}/move-from-address-stale.bin", temp_dir.url()),
                if_match_source_etag: Some("\"deadbeef-not-the-source-etag\"".to_string()),
                destination_precondition: None,
            })
            .await
            .expect_err("move_object with stale source_etag should fail");
        assert_matches!(err.code(), Code::FailedPrecondition);
    }

    // Move destination preconditions, against an existing destination.
    let occupied_move_dst = format!("{}/move-from-address-occupied.bin", temp_dir.url());
    let occupied_info = write_returning_info(&mut client, &occupied_move_dst, b"occupied move destination").await;
    if supports.supports_move_fail_if_exists {
        let err = client
            .move_object(MoveRequest {
                source_resource_address: copy_dst.clone(),
                destination_resource_address: occupied_move_dst.clone(),
                if_match_source_etag: None,
                destination_precondition: Some(MoveDestinationPrecondition::FailIfExists(true)),
            })
            .await
            .expect_err("move_object with fail_if_exists onto existing should fail");
        assert_matches!(err.code(), Code::AlreadyExists);
    }
    if supports.supports_move {
        let err = client
            .move_object(MoveRequest {
                source_resource_address: copy_dst.clone(),
                destination_resource_address: occupied_move_dst.clone(),
                if_match_source_etag: None,
                destination_precondition: Some(MoveDestinationPrecondition::IfMatchDestinationEtag(
                    "\"deadbeef-not-the-etag\"".to_string(),
                )),
            })
            .await
            .expect_err("move_object with mismatched destination etag should fail");
        assert_matches!(err.code(), Code::FailedPrecondition);
    }
    if supports.supports_move || supports.supports_move_fail_if_exists {
        // A rejected move must leave both ends untouched.
        assert_eq!(
            read_body_from_address(&mut client, &occupied_move_dst).await,
            b"occupied move destination"
        );
        assert_eq!(
            read_body_from_address(&mut client, &copy_dst).await,
            b"copy/move source"
        );
    }
    if supports.supports_move {
        // A matching destination validator lets the move replace the destination.
        let guarded_move_source = format!("{}/move-if-match-destination-source.bin", temp_dir.url());
        write_returning_info(&mut client, &guarded_move_source, b"guarded move").await;
        let guarded_move = client
            .move_object(MoveRequest {
                source_resource_address: guarded_move_source.clone(),
                destination_resource_address: occupied_move_dst.clone(),
                if_match_source_etag: None,
                destination_precondition: Some(MoveDestinationPrecondition::IfMatchDestinationEtag(
                    occupied_info.etag.clone(),
                )),
            })
            .await
            .expect("move_object with matching destination etag should succeed")
            .resource_info
            .expect("move response must carry resource_info");
        assert_eq!(guarded_move.resource_address, occupied_move_dst);
        assert_eq!(
            read_body_from_address(&mut client, &occupied_move_dst).await,
            b"guarded move"
        );
    }

    // Move success → address + etag populated. The move source is the copy destination, whose
    // current etag is the copy response's etag. Stat both ends first so the post-move stats prove the
    // move invalidated the cached source and destination.
    let move_dst = format!("{}/move-from-address-dst.bin", temp_dir.url());
    stat_etag(&mut client, &copy_dst).await;
    let err = client
        .stat(StatRequest {
            resource_address: move_dst.clone(),
        })
        .await
        .expect_err("move destination must not exist yet");
    assert_matches!(err.code(), Code::NotFound);
    let move_response = client
        .move_object(MoveRequest {
            source_resource_address: copy_dst.clone(),
            destination_resource_address: move_dst.clone(),
            if_match_source_etag: Some(
                copy_response
                    .resource_info
                    .as_ref()
                    .expect("response must carry resource_info")
                    .etag
                    .clone(),
            ),
            destination_precondition: None,
        })
        .await
        .expect("move_object should succeed");
    assert_eq!(
        move_response
            .resource_info
            .as_ref()
            .expect("response must carry resource_info")
            .resource_address,
        move_dst,
        "move must return the destination address"
    );
    assert!(
        !move_response
            .resource_info
            .as_ref()
            .expect("response must carry resource_info")
            .etag
            .is_empty(),
        "move must return an etag"
    );
    let err = client
        .stat(StatRequest {
            resource_address: copy_dst,
        })
        .await
        .expect_err("move must remove the source");
    assert_matches!(err.code(), Code::NotFound);
    assert_eq!(
        stat_etag(&mut client, &move_dst).await,
        move_response.resource_info.as_ref().expect("resource_info").etag,
        "stat after move must not serve the cached missing destination"
    );
    assert_eq!(
        read_body_from_address(&mut client, &move_dst).await,
        b"copy/move source"
    );

    // The omitted-etag move path must also work; use another source so the prior move checks
    // remain independent of the backend's default source-validator behavior.
    let unguarded_move_source = format!("{}/move-without-source-match-source.bin", temp_dir.url());
    let unguarded_move_dst = format!("{}/move-without-source-match-dst.bin", temp_dir.url());
    write_returning_info(&mut client, &unguarded_move_source, b"unguarded move").await;
    let unguarded_move = client
        .move_object(MoveRequest {
            source_resource_address: unguarded_move_source.clone(),
            destination_resource_address: unguarded_move_dst.clone(),
            if_match_source_etag: None,
            destination_precondition: None,
        })
        .await
        .expect("move_object without source etag should succeed")
        .resource_info
        .expect("move response must carry resource_info");
    assert_eq!(unguarded_move.resource_address, unguarded_move_dst);
    assert!(!unguarded_move.etag.is_empty(), "unguarded move must return an etag");
    assert_eq!(
        read_body_from_address(&mut client, &unguarded_move_dst).await,
        b"unguarded move"
    );
}

/// A conditional delete of an address that holds nothing fails with FAILED_PRECONDITION, while an
/// unconditional one stays an idempotent no-op; an empty if_match_etag is INVALID_ARGUMENT.
#[rstest]
#[test_log::test(tokio::test)]
async fn if_match_etag_delete_of_missing_object(
    storage_fixture: &StorageFixture,
    #[values(Backend::S3, Backend::Azure, Backend::Minio)] backend: Backend,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    let (api_version, cache) = (ApiVersion::V1Alpha, Cache::Disabled); // for the fixture's temp directory
    let Some(temp_dir) = storage_fixture
        .temp_directory(backend, Access::PrivateKey, cache, api_version)
        .await
    else {
        debug!("Skipping — no writable fixture for {:?}", backend);
        return;
    };
    let mut client = storage_fixture
        .file_object_v1beta2_client(backend, cache, interface)
        .await;
    let missing = format!("{}/if-match-delete-missing.bin", temp_dir.url());

    client
        .delete(DeleteRequest {
            resource_address: missing.clone(),
            if_match_etag: None,
        })
        .await
        .expect("an unconditional delete of a missing object is a no-op");

    let err = client
        .delete(DeleteRequest {
            resource_address: missing.clone(),
            if_match_etag: Some(String::new()),
        })
        .await
        .expect_err("an empty if_match_etag must be rejected");
    assert_matches!(err.code(), Code::InvalidArgument);

    if optimistic_locking_support(storage_fixture, backend, cache, &missing)
        .await
        .supports_delete
    {
        let err = client
            .delete(DeleteRequest {
                resource_address: missing,
                if_match_etag: Some("\"deadbeef-not-the-etag\"".to_string()),
            })
            .await
            .expect_err("a conditional delete of a missing object must fail");
        assert_matches!(err.code(), Code::FailedPrecondition);
    }
}

/// A conditional read of an address that holds nothing fails with FAILED_PRECONDITION -- an etag
/// cannot match what is not there -- on the body and the redirect path and through the caches,
/// while an unconditional read of it stays NOT_FOUND.
#[rstest]
#[test_log::test(tokio::test)]
async fn if_match_etag_read_of_missing_object(
    storage_fixture: &StorageFixture,
    #[values(Backend::S3, Backend::Azure, Backend::Minio)] backend: Backend,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(Cache::Disabled, Cache::Stat)] cache: Cache,
) {
    let api_version = ApiVersion::V1Alpha; // for the fixture's temp directory
    let Some(temp_dir) = storage_fixture
        .temp_directory(backend, Access::PrivateKey, cache, api_version)
        .await
    else {
        debug!("Skipping — no writable fixture for {:?}", backend);
        return;
    };
    let mut client = storage_fixture
        .file_object_v1beta2_client(backend, cache, interface)
        .await;
    let missing = format!("{}/if-match-read-missing.bin", temp_dir.url());

    for download_preference in [DownloadPreference::Body, DownloadPreference::Redirect] {
        let err = read_info_as(&mut client, &missing, None, download_preference)
            .await
            .expect_err("an unconditional read of a missing object must fail");
        assert_matches!(err, Code::NotFound, "{download_preference:?}");

        let err = read_info_as(
            &mut client,
            &missing,
            Some("\"deadbeef-not-the-etag\"".to_string()),
            download_preference,
        )
        .await
        .expect_err("a conditional read of a missing object must fail");
        assert_matches!(err, Code::FailedPrecondition, "{download_preference:?}");
    }
}

/// A conditional write to an address that holds nothing fails with FAILED_PRECONDITION on the body
/// and the redirect path: the write succeeds only when the etag currently there matches.
#[rstest]
#[test_log::test(tokio::test)]
async fn if_match_etag_write_of_missing_object(
    storage_fixture: &StorageFixture,
    #[values(Backend::S3, Backend::Azure, Backend::Minio)] backend: Backend,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    let (api_version, cache) = (ApiVersion::V1Alpha, Cache::Disabled); // for the fixture's temp directory
    let Some(temp_dir) = storage_fixture
        .temp_directory(backend, Access::PrivateKey, cache, api_version)
        .await
    else {
        debug!("Skipping — no writable fixture for {:?}", backend);
        return;
    };
    let mut client = storage_fixture
        .file_object_v1beta2_client(backend, cache, interface)
        .await;
    let missing = format!("{}/if-match-write-missing.bin", temp_dir.url());
    let data = b"never written";

    for upload_preference in [UploadPreference::Body, UploadPreference::Redirect] {
        let err = client
            .write(
                WriteParameters {
                    destination_resource_address: missing.clone(),
                    if_match_etag: Some("\"deadbeef-not-the-etag\"".to_string()),
                    fail_if_exists: None,
                    data_object_size: data.len() as u64,
                    upload_preference: Some(upload_preference.into()),
                },
                Bytes::copy_from_slice(data),
            )
            .await
            .expect_err("a conditional write to a missing object must fail");
        assert_matches!(err.code(), Code::FailedPrecondition, "{upload_preference:?}");
    }
}

/// EnumerateVersions reports each version's plain address, versioned address and etag in its
/// ResourceInfo, and the versioned address reads back that exact instance.
#[rstest]
#[test_log::test(tokio::test)]
async fn enumerate_versions_reports_versioned_addresses(
    storage_fixture: &StorageFixture,
    #[values(Backend::S3, Backend::Azure)] backend: Backend,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    use futures::StreamExt;

    let (api_version, cache) = (ApiVersion::V1Alpha, Cache::Disabled); // for the fixture's temp directory
    let Some(temp_dir) = storage_fixture
        .temp_directory(backend, Access::Versioned, cache, api_version)
        .await
    else {
        debug!("Skipping — no versioned fixture for {:?}", backend);
        return;
    };
    let mut client = storage_fixture
        .file_object_v1beta2_client(backend, cache, interface)
        .await;
    let address = format!("{}/versions.bin", temp_dir.url());
    let first = write_returning_info(&mut client, &address, b"first").await;
    let second = write_returning_info(&mut client, &address, b"second").await;

    let mut versioning = storage_fixture
        .versioning_v1beta2_client(backend, cache, interface)
        .await;
    let mut stream = versioning
        .enumerate_versions(EnumerateVersionsRequest {
            resource_address: address.clone(),
        })
        .await
        .expect("enumerate_versions should succeed");
    let mut versions = Vec::new();
    while let Some(page) = stream.next().await {
        versions.extend(page.expect("enumerate_versions page").items);
    }
    let infos: Vec<_> = versions
        .into_iter()
        .map(|version| version.resource_info.expect("version must carry resource_info"))
        .collect();
    for info in &infos {
        assert_eq!(info.resource_address, first.resource_address);
        assert!(!info.etag.is_empty(), "each version must report its etag");
        assert!(
            info.versioned_resource_address.is_some(),
            "each version must report its versioned address"
        );
    }
    for written in [&first, &second] {
        let versioned = written
            .versioned_resource_address
            .as_deref()
            .expect("a versioned write must return a versioned address");
        assert!(
            infos
                .iter()
                .any(|info| info.versioned_resource_address.as_deref() == Some(versioned)),
            "{versioned} missing from the enumerated versions"
        );
    }
    let first_versioned = first.versioned_resource_address.clone().unwrap();
    assert_eq!(read_body_from_address(&mut client, &first_versioned).await, b"first");
}

/// ListStat reports, for each file, the same plain address and etag a Stat of that file returns,
/// so a client can compare a listing against a stat without a ResourceIdentity.
#[rstest]
#[test_log::test(tokio::test)]
async fn list_stat_reports_the_stat_address_and_etag(
    storage_fixture: &StorageFixture,
    #[values(Backend::S3, Backend::Azure, Backend::Minio)] backend: Backend,
    #[values(Access::PrivateKey, Access::Versioned)] access: Access,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(Cache::Disabled, Cache::Stat, Cache::List)] cache: Cache,
) {
    use storage_core::traits::filefolder::v1beta2::{FolderAddress, ListStatRequest};

    let api_version = ApiVersion::V1Alpha; // for the fixture's temp directory
    let Some(temp_dir) = storage_fixture
        .temp_directory(backend, access, cache, api_version)
        .await
    else {
        debug!("Skipping — no writable fixture for {:?}", backend);
        return;
    };
    let mut client = storage_fixture
        .file_object_v1beta2_client(backend, cache, interface)
        .await;
    let mut folders = storage_fixture
        .file_folder_v1beta2_client(backend, cache, interface)
        .await;
    let files = ["a.bin", "b.bin"];
    for file in files {
        write_returning_info(&mut client, &format!("{}/{file}", temp_dir.url()), file.as_bytes()).await;
    }

    let entries = folders
        .list_stat(ListStatRequest {
            folder: Some(FolderAddress {
                uri: format!("{}/", temp_dir.url()),
            }),
        })
        .await
        .expect("list_stat should succeed");
    for file in files {
        let address = format!("{}/{file}", temp_dir.url());
        let listed = entries
            .iter()
            .find(|entry| entry.resource_address == address)
            .unwrap_or_else(|| panic!("{address} missing from the listing"))
            .resource_info
            .clone()
            .expect("a ListStat entry must carry resource_info");
        let stat = client
            .stat(StatRequest {
                resource_address: address.clone(),
            })
            .await
            .expect("stat should succeed")
            .resource_info
            .expect("stat should return resource info");
        assert!(!listed.etag.is_empty(), "{address}: ListStat must report an etag");
        assert_eq!(listed.etag, stat.etag, "{address}: ListStat and Stat etags differ");
        assert_eq!(listed.resource_address, stat.resource_address, "{address}");
    }
}

/// CreateFolder and GetFolderMode serve v1beta2 as they serve v1alpha: both backends report
/// hybrid folders, and a created folder is listed in its parent.
#[rstest]
#[test_log::test(tokio::test)]
async fn create_folder_and_get_folder_mode(
    storage_fixture: &StorageFixture,
    #[values(Backend::S3, Backend::Azure, Backend::Minio)] backend: Backend,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(Cache::Disabled, Cache::List)] cache: Cache,
) {
    use storage_core::traits::filefolder::v1alpha::{FolderAddress as FolderAddressV1Alpha, ListRequest};
    use storage_core::traits::filefolder::v1beta2::{
        CreateFolderRequest, FolderAddress, FolderMode, GetFolderModeRequest,
    };
    use tokio_stream::StreamExt;

    let api_version = ApiVersion::V1Alpha; // for the fixture's temp directory
    let Some(mut temp_dir) = storage_fixture
        .temp_directory(backend, Access::PrivateKey, cache, api_version)
        .await
    else {
        debug!("Skipping — no writable fixture for {:?}", backend);
        return;
    };
    let mut folders = storage_fixture
        .file_folder_v1beta2_client(backend, cache, interface)
        .await;
    let folder = |uri: &str| Some(FolderAddress { uri: uri.to_string() });

    let mode = folders
        .get_folder_mode(GetFolderModeRequest {
            folder: folder(&format!("{}/", temp_dir.url())),
        })
        .await
        .expect("get_folder_mode should succeed");
    assert_eq!(mode.folder_mode(), FolderMode::Hybrid);

    let created = temp_dir.new_folder();
    folders
        .create_folder(CreateFolderRequest {
            folder: folder(&created),
        })
        .await
        .expect("create_folder should succeed");
    // v1beta2 has no List of subfolders in the test clients, so the parent is listed through
    // v1alpha, which shares the backend.
    let mut listing = storage_fixture
        .file_folder_client(backend, cache, interface, ApiVersion::V1Alpha)
        .await
        .list(ListRequest {
            folder: Some(FolderAddressV1Alpha {
                uri: format!("{}/", temp_dir.url()),
            }),
        })
        .await
        .expect("list of the parent should succeed");
    let mut subfolders = Vec::new();
    while let Some(page) = listing.next().await {
        let page = page.expect("list page should succeed");
        subfolders.extend(page.subfolder_addresses.into_iter().map(|folder| folder.uri));
    }
    // The listing reports the canonical spelling of the address.
    let canonical = |value: &str| {
        let mut url = url::Url::parse(value).expect("folder address should be a valid URL");
        storage_core_util::url_path::canonicalize_url_path(&mut url).expect("folder path should be canonicalizable");
        url.to_string()
    };
    assert!(
        subfolders.iter().any(|uri| canonical(uri) == canonical(&created)),
        "{created} missing from {subfolders:?}"
    );

    temp_dir.cleanup().await;
}

/// On storage without versions v1beta2 reports no versioned address (Write, Stat, ListStat and
/// EnumerateVersions), but an etag-versioned address a caller passes, `<address>?etag=<strong etag>`,
/// names one instance: Read, Stat and Copy from it succeed while the object still has that etag and
/// are NOT_FOUND after an overwrite or a delete, also through the caches. It is never a mutation
/// target or a Move source.
#[rstest]
#[test_log::test(tokio::test)]
async fn unversioned_storage_resolves_etag_versioned_addresses(
    storage_fixture: &StorageFixture,
    #[values(Backend::S3, Backend::Azure, Backend::Minio)] backend: Backend,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
    #[values(Cache::Disabled, Cache::Stat, Cache::List)] cache: Cache,
) {
    use futures::StreamExt;
    use storage_core::traits::filefolder::v1beta2::{FolderAddress, ListStatRequest};
    use storage_core_util::api_types::etag_versioned_address;

    let api_version = ApiVersion::V1Alpha; // for the fixture's temp directory
    let Some(temp_dir) = storage_fixture
        .temp_directory(backend, Access::PrivateKey, cache, api_version)
        .await
    else {
        debug!("Skipping — no writable fixture for {:?}", backend);
        return;
    };
    let mut client = storage_fixture
        .file_object_v1beta2_client(backend, cache, interface)
        .await;
    let address = format!("{}/etag-versioned.bin", temp_dir.url());

    // Write reports no versioned address; the caller names the instance by its etag.
    let first = write_returning_info(&mut client, &address, b"first").await;
    assert_eq!(first.versioned_resource_address, None);
    let first_versioned = etag_versioned_address(&first.resource_address, &first.etag).expect("valid address");
    assert!(first_versioned.contains("?etag=%22"), "{first_versioned}");

    // Stat of the plain address and of the versioned one report the same instance.
    for statted in [&address, &first_versioned] {
        let info = client
            .stat(StatRequest {
                resource_address: statted.to_string(),
            })
            .await
            .unwrap_or_else(|e| panic!("stat of {statted} should succeed: {e}"))
            .resource_info
            .expect("stat should return resource info");
        assert_eq!(info.resource_address, first.resource_address, "{statted}");
        assert_eq!(info.etag, first.etag, "{statted}");
        assert_eq!(info.versioned_resource_address, None, "{statted}");
    }

    // ListStat reports none for the listed file.
    let mut folders = storage_fixture
        .file_folder_v1beta2_client(backend, cache, interface)
        .await;
    let listed = folders
        .list_stat(ListStatRequest {
            folder: Some(FolderAddress {
                uri: format!("{}/", temp_dir.url()),
            }),
        })
        .await
        .expect("list_stat should succeed")
        .into_iter()
        .find(|entry| entry.resource_address == address)
        .and_then(|entry| entry.resource_info)
        .expect("the file must be listed with resource_info");
    assert_eq!(listed.versioned_resource_address, None);
    assert_eq!(listed.etag, first.etag);

    // EnumerateVersions reports the one instance, without a versioned address.
    let mut versioning = storage_fixture
        .versioning_v1beta2_client(backend, cache, interface)
        .await;
    let mut stream = versioning
        .enumerate_versions(EnumerateVersionsRequest {
            resource_address: address.clone(),
        })
        .await
        .expect("enumerate_versions should succeed");
    let mut versions = Vec::new();
    while let Some(page) = stream.next().await {
        for version in page.expect("enumerate_versions page").items {
            let info = version.resource_info.expect("version must carry resource_info");
            versions.push((info.versioned_resource_address, info.etag));
        }
    }
    assert_eq!(versions, [(None, first.etag.clone())]);

    // Reading it returns those bytes.
    assert_eq!(read_body_from_address(&mut client, &first_versioned).await, b"first");

    // It is a Copy source while the object still has that etag: the copy has those bytes.
    let copy_dst = format!("{}/etag-versioned-copy.bin", temp_dir.url());
    client
        .copy(CopyRequest {
            source_resource_address: first_versioned.clone(),
            destination_resource_address: copy_dst.clone(),
            if_match_source_etag: None,
            destination_precondition: None,
        })
        .await
        .expect("copy from a current etag-versioned address should succeed");
    assert_eq!(read_body_from_address(&mut client, &copy_dst).await, b"first");

    // Never a Copy destination, Move source or Move destination: INVALID_ARGUMENT, while the
    // instance is current and before anything changes.
    let copy_dst_versioned = etag_versioned_address(&copy_dst, &first.etag).expect("valid address");
    let copied_onto = client
        .copy(CopyRequest {
            source_resource_address: address.clone(),
            destination_resource_address: copy_dst_versioned.clone(),
            if_match_source_etag: None,
            destination_precondition: None,
        })
        .await;
    assert_eq!(
        copied_onto.err().map(|e| e.code()),
        Some(Code::InvalidArgument),
        "copy onto an etag-versioned address"
    );
    let move_code = |source: &str, destination: &str| MoveRequest {
        source_resource_address: source.to_string(),
        destination_resource_address: destination.to_string(),
        if_match_source_etag: None,
        destination_precondition: None,
    };
    let moved_from = client.move_object(move_code(&first_versioned, &copy_dst)).await;
    assert_eq!(
        moved_from.err().map(|e| e.code()),
        Some(Code::InvalidArgument),
        "move from an etag-versioned address"
    );
    let moved_onto = client.move_object(move_code(&address, &copy_dst_versioned)).await;
    assert_eq!(
        moved_onto.err().map(|e| e.code()),
        Some(Code::InvalidArgument),
        "move onto an etag-versioned address"
    );
    assert_eq!(
        read_body_from_address(&mut client, &address).await,
        b"first",
        "nothing moved"
    );

    // After an overwrite the old address names nothing; the new one names the new bytes.
    let second = write_returning_info(&mut client, &address, b"second").await;
    assert_eq!(second.versioned_resource_address, None);
    let second_versioned = etag_versioned_address(&second.resource_address, &second.etag).expect("valid address");
    assert_ne!(second_versioned, first_versioned);
    let stat_code = |result: Result<StatResponse, tonic::Status>| result.err().map(|e| e.code());
    let gone = client
        .stat(StatRequest {
            resource_address: first_versioned.clone(),
        })
        .await;
    assert_eq!(stat_code(gone), Some(Code::NotFound), "stat after an overwrite");
    assert_eq!(
        read_info(&mut client, &first_versioned, None).await.err(),
        Some(Code::NotFound),
        "read after an overwrite"
    );
    assert_eq!(read_body_from_address(&mut client, &second_versioned).await, b"second");
    let copied_stale = client
        .copy(CopyRequest {
            source_resource_address: first_versioned.clone(),
            destination_resource_address: copy_dst.clone(),
            if_match_source_etag: None,
            destination_precondition: None,
        })
        .await;
    assert_eq!(
        copied_stale.err().map(|e| e.code()),
        Some(Code::NotFound),
        "copy from an overwritten etag-versioned address"
    );
    assert_eq!(
        read_body_from_address(&mut client, &copy_dst).await,
        b"first",
        "copy left unchanged"
    );
    // A stale versioned Move source is still INVALID_ARGUMENT, not NOT_FOUND.
    let moved_stale = client.move_object(move_code(&first_versioned, &copy_dst)).await;
    assert_eq!(
        moved_stale.err().map(|e| e.code()),
        Some(Code::InvalidArgument),
        "move from an overwritten etag-versioned address"
    );

    // Like a version-id address, it is never a mutation target: deleting the retained address of
    // the overwritten instance must not delete the current one, nor may a write go through it.
    for retained in [&first_versioned, &second_versioned] {
        let deleted = client
            .delete(DeleteRequest {
                resource_address: retained.to_string(),
                if_match_etag: None,
            })
            .await;
        assert_eq!(
            deleted.err().map(|e| e.code()),
            Some(Code::InvalidArgument),
            "delete {retained}"
        );
        let written = client
            .write(
                WriteParameters {
                    destination_resource_address: retained.to_string(),
                    if_match_etag: None,
                    fail_if_exists: None,
                    data_object_size: 5,
                    upload_preference: Some(UploadPreference::Body.into()),
                },
                Bytes::from_static(b"third"),
            )
            .await;
        assert_eq!(
            written.err().map(|e| e.code()),
            Some(Code::InvalidArgument),
            "write {retained}"
        );
    }
    assert_eq!(read_body_from_address(&mut client, &address).await, b"second");

    // After a delete it names nothing either.
    client
        .delete(DeleteRequest {
            resource_address: address.clone(),
            if_match_etag: None,
        })
        .await
        .expect("delete should succeed");
    let gone = client
        .stat(StatRequest {
            resource_address: second_versioned.clone(),
        })
        .await;
    assert_eq!(stat_code(gone), Some(Code::NotFound), "stat after a delete");
    assert_eq!(
        read_info(&mut client, &second_versioned, None).await.err(),
        Some(Code::NotFound),
        "read after a delete"
    );
}
