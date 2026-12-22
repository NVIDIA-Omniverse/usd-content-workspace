// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use async_trait::async_trait;
use bytes::Bytes;
use futures::StreamExt;
use tracing::instrument;

use storage_core_builder::traits::{
    error::{Result, StorageError},
    filefolder::v1beta2::FileFolder,
    fileobject::v1beta2::{
        write_response, CompleteMultipartUploadRequest, CompleteMultipartUploadResponse, CompleteRedirectUploadRequest,
        CompleteRedirectUploadResponse, CopyRequest, CopyResponse, DeleteRequest, DeleteResponse, FileObject, Metadata,
        MoveRequest, MoveResponse, ReadRequest, ReadResponse, ResourceInfo, StatRequest, StatResponse, WriteParameters,
        WriteResponse,
    },
    BoxFuture, BoxStream, Request,
};

use storage_core_util::cache::CacheControl;

use crate::stat_cache::cache::{CachedStatResponse, StatCache};
use crate::stat_cache::error::Error;
use crate::stat_cache::{all_version_keys, canonical_cache_value, versioned_cache_key, ApiVersion};
use storage_core_util::api_types::pinned_etag;

#[async_trait]
impl<S> FileObject for StatCache<S>
where
    S: FileObject,
{
    fn inner(&self) -> Option<&dyn FileObject> {
        Some(&self.inner)
    }

    #[instrument(name = "stat_cache::stat", skip_all)]
    async fn stat(&self, request: Request<StatRequest>) -> Result<StatResponse> {
        // An etag-versioned address (`<address>?etag=<etag>`) names an instance only while the
        // object still has that etag. A cached entry of the plain address cannot tell: a write or
        // delete through another replica, or with invalidate_on_update off, leaves it in place.
        // The backend decides, as for v1alpha and v1beta.
        if request
            .extensions()
            .get::<CacheControl>()
            .is_some_and(CacheControl::bypasses_cache)
            || pinned_etag(&request.get_ref().resource_address).is_some()
        {
            return self.inner.stat(request).await;
        }
        let key = versioned_cache_key(&request.get_ref().resource_address, ApiVersion::V1Beta2)?;
        self.cache
            .try_get_with_by_ref(&key, async move {
                let response = self.inner.stat(request).await?;
                Ok(canonical_cache_value(response.into()))
            })
            .await
            .map(|r| r.into())
            .map_err(|e| Box::new(Error::cached_error(e)) as StorageError)
    }

    #[instrument(name = "stat_cache::read", skip_all)]
    async fn read(&self, mut request: Request<ReadRequest>) -> Result<BoxStream<ReadResponse>> {
        // NoCache: skip the stat-and-inject (which would both cache the stat and hand a possibly-stale
        // address→identity mapping to the layer below) and delegate straight through. A conditional
        // read does the same: it needs the backend's current validator, not a cached one.
        if request
            .extensions()
            .get::<CacheControl>()
            .is_some_and(CacheControl::bypasses_cache)
            || request.get_ref().if_match_etag.is_some()
            // An etag-versioned address is read conditionally on its etag by the backend, which
            // also decides NOT_FOUND once the object no longer has it.
            || pinned_etag(&request.get_ref().resource_address).is_some()
        {
            return self.inner.read(request).await;
        }
        // only stat if the resource info is not already in the extensions (another layer may have already cached it)
        if request.extensions().get::<ResourceInfo>().is_none() {
            // We need to stat the resource address to get the resource info.
            // One could argue that we should only `get` here, and not `try_get_with_by_ref`,
            // because it's strange for the stat cache to have logic like that. However, to
            // properly coalesce all stat requests, we need to do the stat here rather than
            // in the backend. This will also properly capture SDK metrics for the stat call.
            let key = versioned_cache_key(&request.get_ref().resource_address, ApiVersion::V1Beta2)?;
            let cached_entry = self
                .cache
                .try_get_with_by_ref(&key, async {
                    let stat_request = tonic::Request::from_parts(
                        request.metadata().clone(),
                        request.extensions().clone(),
                        StatRequest {
                            resource_address: request.get_ref().resource_address.clone(),
                        },
                    )
                    .into();
                    let response = self.inner.stat(stat_request).await?;
                    Ok(canonical_cache_value(response.into()))
                })
                .await
                .map(|r: CachedStatResponse| StatResponse::from(r).resource_info)
                .map_err(|e| Box::new(Error::cached_error(e)) as StorageError)?
                .ok_or_else(|| Error::internal("Cached StatResponse does not contain a ResourceInfo"))?;

            request.extensions_mut().insert(cached_entry);
        }

        let response = self.inner.read(request).await?;
        Ok(response)
    }

    #[instrument(name = "stat_cache::write", skip_all)]
    async fn write(
        &self,
        request: Request<WriteParameters>,
        data_future: BoxFuture<Bytes>,
    ) -> Result<BoxStream<WriteResponse>> {
        let keys = all_version_keys(&request.get_ref().destination_resource_address)?;

        let stream = self.inner.write(request, data_future).await?;

        let cache = self.cache.clone();
        let stream = stream.then(move |response| {
            let cache = cache.clone();
            let keys = keys.clone();
            async move {
                match response {
                    Ok(WriteResponse {
                        write_response_type: Some(write_response::WriteResponseType::ResourceInfo(_)),
                    }) => {
                        // Invalidate every version partition when we get a ResourceInfo response.
                        for key in &keys {
                            cache.invalidate(key).await;
                        }
                        response
                    },
                    _ => response,
                }
            }
        });

        Ok(Box::pin(stream))
    }

    #[instrument(name = "stat_cache::delete", skip_all)]
    async fn delete(&self, request: Request<DeleteRequest>) -> Result<DeleteResponse> {
        let keys = all_version_keys(&request.get_ref().resource_address)?;
        let response = self.inner.delete(request).await?;
        for key in &keys {
            self.cache.invalidate(key).await;
        }
        Ok(response)
    }

    #[instrument(name = "stat_cache::complete_multipart_upload", skip_all)]
    async fn complete_multipart_upload(
        &self,
        request: Request<CompleteMultipartUploadRequest>,
    ) -> Result<CompleteMultipartUploadResponse> {
        let keys = all_version_keys(&request.get_ref().destination_resource_address)?;
        let response = self.inner.complete_multipart_upload(request).await?;
        for key in &keys {
            self.cache.invalidate(key).await;
        }
        Ok(response)
    }

    #[instrument(name = "stat_cache::complete_redirect_upload", skip_all)]
    async fn complete_redirect_upload(
        &self,
        request: Request<CompleteRedirectUploadRequest>,
    ) -> Result<CompleteRedirectUploadResponse> {
        let keys = all_version_keys(&request.get_ref().destination_resource_address)?;
        let response = self.inner.complete_redirect_upload(request).await?;
        for key in &keys {
            self.cache.invalidate(key).await;
        }
        Ok(response)
    }
    #[instrument(name = "stat_cache::copy", skip_all)]
    async fn copy(&self, request: Request<CopyRequest>) -> Result<CopyResponse> {
        // Copy only changes the destination; the source stays cached.
        let keys = all_version_keys(&request.get_ref().destination_resource_address)?;
        let response = self.inner.copy(request).await?;
        for key in &keys {
            self.cache.invalidate(key).await;
        }
        Ok(response)
    }

    #[instrument(name = "stat_cache::move_object", skip_all)]
    async fn move_object(&self, request: Request<MoveRequest>) -> Result<MoveResponse> {
        let source_keys = all_version_keys(&request.get_ref().source_resource_address)?;
        let destination_keys = all_version_keys(&request.get_ref().destination_resource_address)?;
        // Invalidate on failure too: a move can overwrite the destination and then fail to delete
        // the source, and the destination's cached stat no longer describes what it holds.
        let result = self.inner.move_object(request).await;
        for key in source_keys.iter().chain(&destination_keys) {
            self.cache.invalidate(key).await;
        }
        result
    }
}

impl From<CachedStatResponse> for StatResponse {
    fn from(value: CachedStatResponse) -> Self {
        Self {
            resource_info: Some(ResourceInfo {
                resource_address: value.resource_address,
                versioned_resource_address: value.versioned_resource_address,
                etag: value.etag,
                metadata: Some(Metadata {
                    data_object_size: value.data_object_size,
                    last_modified_timestamp: value.last_modified_timestamp,
                }),
            }),
        }
    }
}

impl From<StatResponse> for CachedStatResponse {
    fn from(value: StatResponse) -> Self {
        let resource_info = value.resource_info.as_ref();
        Self {
            resource_address: resource_info.map(|r| r.resource_address.clone()).unwrap_or_default(),
            versioned_resource_address: resource_info.and_then(|r| r.versioned_resource_address.clone()),
            etag: resource_info.map(|r| r.etag.clone()).unwrap_or_default(),
            // v1beta2 reports no identity, and its entries are cached apart from the v1alpha and
            // v1beta ones that serve one.
            encoded_identity: String::new(),
            data_object_size: value
                .resource_info
                .as_ref()
                .and_then(|r| r.metadata.as_ref())
                .map(|m| m.data_object_size)
                .unwrap_or_default(),
            last_modified_timestamp: value
                .resource_info
                .as_ref()
                .and_then(|r| r.metadata.as_ref())
                .map(|m| m.last_modified_timestamp)
                .unwrap_or_default(),
            // v1beta2 has no native metadata; the cached field stays empty.
            native_metadata: Default::default(),
        }
    }
}

#[async_trait]
impl<S> FileFolder for StatCache<S>
where
    S: FileFolder,
{
    fn inner(&self) -> Option<&dyn FileFolder> {
        Some(&self.inner)
    }
}

#[cfg(test)]
mod tests {
    use std::sync::{Arc, Mutex};

    use storage_core_builder::layer::Layer;
    use storage_core_builder::traits::fileobject::v1beta2::move_request;

    use super::*;
    use crate::stat_cache::{Config, StatCacheLayer};

    const SOURCE: &str = "https://bucket.example.com/source/object";
    const DESTINATION: &str = "https://bucket.example.com/destination/object";
    const VERSIONED: &str = "https://bucket.example.com/source/object?version-id=v1";

    /// Records every address statted, so a test can tell a cached stat from a refetch.
    #[derive(Clone, Default)]
    struct RecordingInner {
        statted: Arc<Mutex<Vec<String>>>,
        /// Fails moves after the copy, as a backend does when deleting the source is denied.
        fail_move_after_copy: bool,
    }

    impl RecordingInner {
        fn stat_count(&self, address: &str) -> usize {
            self.statted
                .lock()
                .unwrap()
                .iter()
                .filter(|statted| statted.as_str() == address)
                .count()
        }
    }

    #[async_trait]
    impl FileObject for RecordingInner {
        fn inner(&self) -> Option<&dyn FileObject> {
            None
        }

        async fn stat(&self, request: Request<StatRequest>) -> Result<StatResponse> {
            let address = request.into_inner().resource_address;
            self.statted.lock().unwrap().push(address.clone());
            Ok(StatResponse {
                resource_info: Some(ResourceInfo {
                    resource_address: SOURCE.to_string(),
                    versioned_resource_address: Some(VERSIONED.to_string()),
                    etag: "\"e1\"".to_string(),
                    metadata: Some(Metadata::default()),
                }),
            })
        }

        async fn read(&self, request: Request<ReadRequest>) -> Result<BoxStream<ReadResponse>> {
            assert!(
                request.extensions().get::<ResourceInfo>().is_none(),
                "a conditional read must not be handed a cached ResourceInfo"
            );
            Ok(Box::pin(futures::stream::empty()))
        }

        async fn copy(&self, _: Request<CopyRequest>) -> Result<CopyResponse> {
            Ok(CopyResponse::default())
        }

        async fn move_object(&self, _: Request<MoveRequest>) -> Result<MoveResponse> {
            if self.fail_move_after_copy {
                return Err(Error::internal("copied to the destination, but failed to delete the source").into());
            }
            Ok(MoveResponse::default())
        }
    }

    async fn service(inner: RecordingInner) -> StatCache<RecordingInner> {
        let config = Config {
            invalidate_on_update: true,
            ..Config::default()
        };
        StatCacheLayer::new(config, None, None)
            .await
            .expect("build")
            .expect("enabled")
            .layer(inner)
    }

    async fn stat(service: &StatCache<RecordingInner>, address: &str) -> StatResponse {
        service
            .stat(Request::new(StatRequest {
                resource_address: address.to_string(),
            }))
            .await
            .expect("stat")
    }

    #[tokio::test]
    async fn cached_stat_keeps_address_and_etag() {
        let inner = RecordingInner::default();
        let service = service(inner.clone()).await;
        let fresh = stat(&service, SOURCE).await;
        let cached = stat(&service, SOURCE).await;
        assert_eq!(inner.stat_count(SOURCE), 1);
        assert_eq!(cached, fresh);
        let info = cached.resource_info.expect("resource info");
        assert_eq!(info.resource_address, SOURCE);
        assert_eq!(info.versioned_resource_address.as_deref(), Some(VERSIONED));
        assert_eq!(info.etag, "\"e1\"");
    }

    #[tokio::test]
    async fn conditional_read_bypasses_stat_and_inject() {
        let inner = RecordingInner::default();
        let service = service(inner.clone()).await;
        let mut stream = service
            .read(Request::new(ReadRequest {
                resource_address: SOURCE.to_string(),
                if_match_etag: Some("\"e1\"".to_string()),
                ..Default::default()
            }))
            .await
            .unwrap();
        assert!(stream.next().await.is_none());
        assert_eq!(inner.stat_count(SOURCE), 0);
    }

    #[tokio::test]
    async fn copy_invalidates_destination_stat() {
        let inner = RecordingInner::default();
        let service = service(inner.clone()).await;
        stat(&service, SOURCE).await;
        stat(&service, DESTINATION).await;

        service
            .copy(Request::new(CopyRequest {
                source_resource_address: SOURCE.to_string(),
                destination_resource_address: DESTINATION.to_string(),
                ..Default::default()
            }))
            .await
            .expect("copy");

        stat(&service, DESTINATION).await;
        stat(&service, SOURCE).await;
        assert_eq!(inner.stat_count(DESTINATION), 2);
        // The copy source is unchanged, so its stat stays cached.
        assert_eq!(inner.stat_count(SOURCE), 1);
    }

    #[tokio::test]
    async fn move_object_invalidates_source_and_destination_stats() {
        let inner = RecordingInner::default();
        let service = service(inner.clone()).await;
        stat(&service, SOURCE).await;
        stat(&service, DESTINATION).await;

        service
            .move_object(Request::new(MoveRequest {
                source_resource_address: SOURCE.to_string(),
                destination_resource_address: DESTINATION.to_string(),
                if_match_source_etag: None,
                destination_precondition: Some(move_request::DestinationPrecondition::IfMatchDestinationEtag(
                    "\"e1\"".to_string(),
                )),
            }))
            .await
            .expect("move");

        stat(&service, SOURCE).await;
        stat(&service, DESTINATION).await;
        assert_eq!(inner.stat_count(SOURCE), 2);
        assert_eq!(inner.stat_count(DESTINATION), 2);
    }

    #[tokio::test]
    async fn partially_successful_move_object_invalidates_source_and_destination_stats() {
        let inner = RecordingInner {
            fail_move_after_copy: true,
            ..Default::default()
        };
        let service = service(inner.clone()).await;
        stat(&service, SOURCE).await;
        stat(&service, DESTINATION).await;

        service
            .move_object(Request::new(MoveRequest {
                source_resource_address: SOURCE.to_string(),
                destination_resource_address: DESTINATION.to_string(),
                ..Default::default()
            }))
            .await
            .expect_err("the source delete fails");

        stat(&service, SOURCE).await;
        stat(&service, DESTINATION).await;
        assert_eq!(inner.stat_count(SOURCE), 2);
        assert_eq!(inner.stat_count(DESTINATION), 2);
    }

    /// An unversioned object whose current etag a test can replace or remove, as an overwrite or
    /// a delete through another path would.
    #[derive(Clone, Default)]
    struct UnversionedInner {
        etag: Arc<Mutex<Option<&'static str>>>,
        statted: Arc<Mutex<Vec<String>>>,
        reads: Arc<Mutex<Vec<String>>>,
    }

    #[async_trait]
    impl FileObject for UnversionedInner {
        fn inner(&self) -> Option<&dyn FileObject> {
            None
        }

        async fn stat(&self, request: Request<StatRequest>) -> Result<StatResponse> {
            let address = request.into_inner().resource_address;
            self.statted.lock().unwrap().push(address.clone());
            let Some(etag) = *self.etag.lock().unwrap() else {
                return Err(Error::not_found("no object").into());
            };
            if storage_core_util::api_types::pinned_etag(&address).is_some_and(|pinned| pinned != etag) {
                return Err(Error::not_found("the pinned instance is gone").into());
            }
            Ok(StatResponse {
                resource_info: Some(ResourceInfo {
                    versioned_resource_address: None,
                    resource_address: address,
                    etag: etag.to_string(),
                    metadata: Some(Metadata::default()),
                }),
            })
        }

        async fn read(&self, request: Request<ReadRequest>) -> Result<BoxStream<ReadResponse>> {
            assert!(
                request.extensions().get::<ResourceInfo>().is_none(),
                "an etag-versioned read must not be handed a cached ResourceInfo"
            );
            self.reads.lock().unwrap().push(request.into_inner().resource_address);
            Ok(Box::pin(futures::stream::empty()))
        }

        async fn copy(&self, _: Request<CopyRequest>) -> Result<CopyResponse> {
            Ok(CopyResponse::default())
        }

        async fn delete(&self, _: Request<DeleteRequest>) -> Result<DeleteResponse> {
            *self.etag.lock().unwrap() = None;
            Ok(DeleteResponse::default())
        }
    }

    const PINNED_E1: &str = "https://bucket.example.com/source/object?etag=%22e1%22";

    async fn unversioned_service(inner: UnversionedInner) -> StatCache<UnversionedInner> {
        *inner.etag.lock().unwrap() = Some("\"e1\"");
        StatCacheLayer::new(
            Config {
                invalidate_on_update: true,
                ..Config::default()
            },
            None,
            None,
        )
        .await
        .expect("build")
        .expect("enabled")
        .layer(inner)
    }

    async fn try_stat(service: &StatCache<UnversionedInner>, address: &str) -> Result<StatResponse> {
        service
            .stat(Request::new(StatRequest {
                resource_address: address.to_string(),
            }))
            .await
    }

    /// A stat cache with the default config: writes and deletes do not invalidate, as for one
    /// made through another replica.
    async fn non_invalidating_service(inner: UnversionedInner) -> StatCache<UnversionedInner> {
        *inner.etag.lock().unwrap() = Some("\"e1\"");
        StatCacheLayer::new(Config::default(), None, None)
            .await
            .expect("build")
            .expect("enabled")
            .layer(inner)
    }

    #[tokio::test]
    async fn etag_versioned_stat_goes_to_the_backend() {
        let inner = UnversionedInner::default();
        let service = unversioned_service(inner.clone()).await;

        let plain = try_stat(&service, SOURCE).await.expect("plain stat");
        let pinned = try_stat(&service, PINNED_E1).await.expect("etag-versioned stat");
        assert_eq!(
            pinned.resource_info.as_ref().map(|i| &i.etag),
            plain.resource_info.as_ref().map(|i| &i.etag)
        );
        let info = pinned.resource_info.expect("resource info");
        assert_eq!(
            info.versioned_resource_address, None,
            "storage without versions reports none"
        );
        try_stat(&service, PINNED_E1).await.expect("etag-versioned stat again");
        try_stat(&service, SOURCE).await.expect("cached plain stat");
        assert_eq!(
            inner.statted.lock().unwrap().as_slice(),
            [SOURCE, PINNED_E1, PINNED_E1],
            "the plain stat is cached once; every etag-versioned stat asks the backend"
        );
    }

    #[tokio::test]
    async fn etag_versioned_stat_is_not_found_after_an_overwrite_the_cache_missed() {
        let inner = UnversionedInner::default();
        let service = non_invalidating_service(inner.clone()).await;
        try_stat(&service, SOURCE).await.expect("plain stat caches e1");

        // Overwritten without invalidating the cache: the plain entry still says e1.
        *inner.etag.lock().unwrap() = Some("\"e2\"");
        let error = try_stat(&service, PINNED_E1)
            .await
            .expect_err("the e1 instance is gone");
        assert_eq!(error.tonic_status().code(), tonic::Code::NotFound);
    }

    #[tokio::test]
    async fn etag_versioned_stat_is_not_found_after_a_delete_the_cache_missed() {
        let inner = UnversionedInner::default();
        let service = non_invalidating_service(inner.clone()).await;
        try_stat(&service, SOURCE).await.expect("plain stat caches e1");

        // Deleted without invalidating the cache: the plain entry still says e1.
        *inner.etag.lock().unwrap() = None;
        let error = try_stat(&service, PINNED_E1).await.expect_err("the object is gone");
        assert_eq!(error.tonic_status().code(), tonic::Code::NotFound);
    }

    #[tokio::test]
    async fn etag_versioned_stat_is_not_found_after_an_overwrite_even_when_cached() {
        let inner = UnversionedInner::default();
        let service = unversioned_service(inner.clone()).await;
        try_stat(&service, PINNED_E1).await.expect("etag-versioned stat");

        // Overwrite: the object gets a new etag, and the copy onto it invalidates its entry.
        *inner.etag.lock().unwrap() = Some("\"e2\"");
        service
            .copy(Request::new(CopyRequest {
                source_resource_address: DESTINATION.to_string(),
                destination_resource_address: SOURCE.to_string(),
                ..Default::default()
            }))
            .await
            .expect("copy");

        let error = try_stat(&service, PINNED_E1)
            .await
            .expect_err("the e1 instance is gone");
        assert_eq!(error.tonic_status().code(), tonic::Code::NotFound);
        let current = try_stat(&service, SOURCE).await.expect("plain stat");
        assert_eq!(current.resource_info.map(|i| i.etag).as_deref(), Some("\"e2\""));
    }

    #[tokio::test]
    async fn etag_versioned_stat_is_not_found_after_a_delete_even_when_cached() {
        let inner = UnversionedInner::default();
        let service = unversioned_service(inner.clone()).await;
        try_stat(&service, PINNED_E1).await.expect("etag-versioned stat");

        service
            .delete(Request::new(DeleteRequest {
                resource_address: SOURCE.to_string(),
                ..Default::default()
            }))
            .await
            .expect("delete");

        let error = try_stat(&service, PINNED_E1).await.expect_err("the object is gone");
        assert_eq!(error.tonic_status().code(), tonic::Code::NotFound);
    }

    #[tokio::test]
    async fn etag_versioned_stat_finds_an_instance_newer_than_a_cached_not_found() {
        // The plain address was statted before the object existed, and the write that created it
        // went through another replica (or invalidate_on_update is off): NOT_FOUND is cached.
        let inner = UnversionedInner::default();
        let service = StatCacheLayer::new(Config::default(), None, None)
            .await
            .expect("build")
            .expect("enabled")
            .layer(inner.clone());
        let missing = try_stat(&service, SOURCE).await.expect_err("nothing there yet");
        assert_eq!(missing.tonic_status().code(), tonic::Code::NotFound);

        *inner.etag.lock().unwrap() = Some("\"e1\"");
        let found = try_stat(&service, PINNED_E1)
            .await
            .expect("the instance the backend has now is found");
        assert_eq!(found.resource_info.expect("resource info").etag, "\"e1\"");
    }

    #[tokio::test]
    async fn etag_versioned_read_goes_to_the_backend_without_a_cached_stat() {
        let inner = UnversionedInner::default();
        let service = unversioned_service(inner.clone()).await;
        try_stat(&service, SOURCE).await.expect("plain stat fills the cache");

        let mut stream = service
            .read(Request::new(ReadRequest {
                resource_address: PINNED_E1.to_string(),
                ..Default::default()
            }))
            .await
            .expect("read");
        assert!(stream.next().await.is_none());
        assert_eq!(inner.reads.lock().unwrap().as_slice(), [PINNED_E1]);
        assert_eq!(inner.statted.lock().unwrap().len(), 1, "the read adds no stat");
    }
}
