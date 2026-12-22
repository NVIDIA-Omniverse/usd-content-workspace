// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

//! v1beta2 FileObject through the list cache.
//!
//! Stat and Read are not answered from a cached folder listing; they go to the layer
//! below. A listing reports what the backend's list call returns, and on a versioned backend that
//! can lack the versioned address a Stat of the same object reports, so serving Stat from it would
//! make the two disagree. Mutations still invalidate the listings they change, which every API
//! version shares.

use async_trait::async_trait;
use bytes::Bytes;
use futures::StreamExt;
use tracing::instrument;

use storage_core_builder::traits::{
    fileobject::v1beta2::{
        write_response, CompleteMultipartUploadRequest, CompleteMultipartUploadResponse, CompleteRedirectUploadRequest,
        CompleteRedirectUploadResponse, CopyRequest, CopyResponse, DeleteRequest, DeleteResponse, FileObject,
        MoveRequest, MoveResponse, WriteParameters, WriteResponse,
    },
    BoxFuture, BoxStream, Request, Result,
};

use super::super::{Error, ListCache};

#[async_trait]
impl<S> FileObject for ListCache<S>
where
    S: FileObject,
{
    fn inner(&self) -> Option<&dyn FileObject> {
        Some(&self.inner)
    }

    #[instrument(name = "list_cache::v1beta2::write", skip_all)]
    async fn write(
        &self,
        request: Request<WriteParameters>,
        data_future: BoxFuture<Bytes>,
    ) -> Result<BoxStream<WriteResponse>> {
        let ancestor_keys = Self::ancestor_keys(request.get_ref().destination_resource_address.as_str())
            .map_err(|e| Error::invalid_argument(e.to_string()))?;
        let stream = self.inner.write(request, data_future).await?;
        let cache = self.cache.clone();
        let stream = stream.then(move |response| {
            let cache = cache.clone();
            let ancestor_keys = ancestor_keys.clone();
            async move {
                if let Ok(WriteResponse {
                    write_response_type: Some(write_response::WriteResponseType::ResourceInfo(_)),
                }) = &response
                {
                    // The object exists once the write reports its ResourceInfo.
                    for key in &ancestor_keys {
                        cache.invalidate(key.as_str()).await;
                    }
                }
                response
            }
        });

        Ok(Box::pin(stream))
    }

    #[instrument(name = "list_cache::v1beta2::delete", skip_all)]
    async fn delete(&self, request: Request<DeleteRequest>) -> Result<DeleteResponse> {
        let ancestor_keys = Self::ancestor_keys(request.get_ref().resource_address.as_str())
            .map_err(|e| Error::invalid_argument(e.to_string()))?;
        let response = self.inner.delete(request).await?;
        self.invalidate_ancestors(&ancestor_keys).await;
        Ok(response)
    }

    #[instrument(name = "list_cache::v1beta2::complete_multipart_upload", skip_all)]
    async fn complete_multipart_upload(
        &self,
        request: Request<CompleteMultipartUploadRequest>,
    ) -> Result<CompleteMultipartUploadResponse> {
        let ancestor_keys = Self::ancestor_keys(request.get_ref().destination_resource_address.as_str())
            .map_err(|e| Error::invalid_argument(e.to_string()))?;
        let response = self.inner.complete_multipart_upload(request).await?;
        self.invalidate_ancestors(&ancestor_keys).await;
        Ok(response)
    }

    #[instrument(name = "list_cache::v1beta2::complete_redirect_upload", skip_all)]
    async fn complete_redirect_upload(
        &self,
        request: Request<CompleteRedirectUploadRequest>,
    ) -> Result<CompleteRedirectUploadResponse> {
        let ancestor_keys = Self::ancestor_keys(request.get_ref().destination_resource_address.as_str())
            .map_err(|e| Error::invalid_argument(e.to_string()))?;
        let response = self.inner.complete_redirect_upload(request).await?;
        self.invalidate_ancestors(&ancestor_keys).await;
        Ok(response)
    }

    #[instrument(name = "list_cache::v1beta2::copy", skip_all)]
    async fn copy(&self, request: Request<CopyRequest>) -> Result<CopyResponse> {
        let ancestor_keys = Self::ancestor_keys(request.get_ref().destination_resource_address.as_str())
            .map_err(|e| Error::invalid_argument(e.to_string()))?;
        let response = self.inner.copy(request).await?;
        self.invalidate_ancestors(&ancestor_keys).await;
        Ok(response)
    }

    #[instrument(name = "list_cache::v1beta2::move_object", skip_all)]
    async fn move_object(&self, request: Request<MoveRequest>) -> Result<MoveResponse> {
        let destination_keys = Self::ancestor_keys(request.get_ref().destination_resource_address.as_str())
            .map_err(|e| Error::invalid_argument(e.to_string()))?;
        let source_keys = Self::ancestor_keys(request.get_ref().source_resource_address.as_str())
            .map_err(|e| Error::invalid_argument(e.to_string()))?;
        // Invalidate on failure too: a move can overwrite the destination and then fail to delete
        // the source, and the destination folder's cached listing no longer describes it.
        let result = self.inner.move_object(request).await;
        self.invalidate_ancestors(&destination_keys).await;
        self.invalidate_ancestors(&source_keys).await;
        result
    }
}

#[cfg(test)]
mod tests {
    use std::sync::{Arc, Mutex};

    use storage_core_builder::{
        layer::Layer,
        traits::{
            filefolder::v1beta2::{
                FileFolder, FolderAddress, ListStatRequest, ListStatResponse, ListStatResponseWithContinueToken,
            },
            fileobject::v1beta2::{move_request, StatRequest, StatResponse},
            StreamingOptions,
        },
    };

    use super::*;
    use crate::list_cache::{Config, ListCacheLayer};

    const SOURCE: &str = "https://bucket.example.com/source/object";
    const DESTINATION: &str = "https://bucket.example.com/destination/object";

    /// Records every folder listed and every v1beta2 stat, so a test can tell a cached listing
    /// from a refetch and see which stats reached the layer below.
    #[derive(Clone, Default)]
    struct RecordingInner {
        listed_folders: Arc<Mutex<Vec<String>>>,
        statted: Arc<Mutex<Vec<String>>>,
        /// Fails moves after the copy, as a backend does when deleting the source is denied.
        fail_move_after_copy: bool,
    }

    impl RecordingInner {
        fn list_count(&self, folder: &str) -> usize {
            self.listed_folders
                .lock()
                .unwrap()
                .iter()
                .filter(|listed| listed.as_str() == folder)
                .count()
        }
    }

    #[async_trait]
    impl FileObject for RecordingInner {
        fn inner(&self) -> Option<&dyn FileObject> {
            None
        }

        async fn stat(&self, request: Request<StatRequest>) -> Result<StatResponse> {
            self.statted.lock().unwrap().push(request.into_inner().resource_address);
            Ok(StatResponse::default())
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

    #[async_trait]
    impl FileFolder for RecordingInner {
        fn inner(&self) -> Option<&dyn FileFolder> {
            None
        }

        async fn list_stat(
            &self,
            request: Request<ListStatRequest>,
            _streaming: StreamingOptions,
        ) -> Result<BoxStream<ListStatResponseWithContinueToken>> {
            let folder = request.get_ref().folder.as_ref().expect("folder").uri.clone();
            self.listed_folders.lock().unwrap().push(folder);
            let response = ListStatResponseWithContinueToken {
                response: ListStatResponse::default(),
                continue_token: None,
            };
            Ok(Box::pin(futures::stream::once(async move { Ok(response) })))
        }
    }

    async fn service(inner: RecordingInner) -> ListCache<RecordingInner> {
        let config = Config {
            invalidate_on_update: true,
            ..Config::default()
        };
        ListCacheLayer::new(config, None, None)
            .await
            .expect("build")
            .expect("enabled")
            .layer(inner)
    }

    /// Fills the cached listing of the folder holding `address`.
    async fn fill_listing(service: &ListCache<RecordingInner>, address: &str) {
        let folder = ListCache::<RecordingInner>::parent_url(address).expect("parent folder");
        let mut stream = FileFolder::list_stat(
            service,
            Request::new(ListStatRequest {
                folder: Some(FolderAddress {
                    uri: folder.to_string(),
                }),
            }),
            StreamingOptions::Streamed,
        )
        .await
        .expect("list_stat");
        while let Some(page) = stream.next().await {
            page.expect("list_stat page");
        }
    }

    #[tokio::test]
    async fn stat_is_not_answered_from_a_cached_listing() {
        let inner = RecordingInner::default();
        let service = service(inner.clone()).await;
        fill_listing(&service, SOURCE).await;

        FileObject::stat(
            &service,
            Request::new(StatRequest {
                resource_address: SOURCE.to_string(),
            }),
        )
        .await
        .expect("stat");
        assert_eq!(inner.statted.lock().unwrap().as_slice(), [SOURCE]);
    }

    #[tokio::test]
    async fn copy_invalidates_destination_listing() {
        let inner = RecordingInner::default();
        let service = service(inner.clone()).await;
        fill_listing(&service, SOURCE).await;
        fill_listing(&service, DESTINATION).await;
        fill_listing(&service, DESTINATION).await;
        assert_eq!(inner.list_count("https://bucket.example.com/destination/"), 1);

        service
            .copy(Request::new(CopyRequest {
                source_resource_address: SOURCE.to_string(),
                destination_resource_address: DESTINATION.to_string(),
                ..Default::default()
            }))
            .await
            .expect("copy");

        fill_listing(&service, DESTINATION).await;
        fill_listing(&service, SOURCE).await;
        assert_eq!(inner.list_count("https://bucket.example.com/destination/"), 2);
        // The copy source is unchanged, so its listing stays cached.
        assert_eq!(inner.list_count("https://bucket.example.com/source/"), 1);
    }

    #[tokio::test]
    async fn move_object_invalidates_source_and_destination_listings() {
        let inner = RecordingInner::default();
        let service = service(inner.clone()).await;
        fill_listing(&service, SOURCE).await;
        fill_listing(&service, DESTINATION).await;

        service
            .move_object(Request::new(MoveRequest {
                source_resource_address: SOURCE.to_string(),
                destination_resource_address: DESTINATION.to_string(),
                if_match_source_etag: None,
                destination_precondition: Some(move_request::DestinationPrecondition::FailIfExists(true)),
            }))
            .await
            .expect("move");

        fill_listing(&service, SOURCE).await;
        fill_listing(&service, DESTINATION).await;
        assert_eq!(inner.list_count("https://bucket.example.com/source/"), 2);
        assert_eq!(inner.list_count("https://bucket.example.com/destination/"), 2);
    }

    #[tokio::test]
    async fn partially_successful_move_object_invalidates_source_and_destination_listings() {
        let inner = RecordingInner {
            fail_move_after_copy: true,
            ..Default::default()
        };
        let service = service(inner.clone()).await;
        fill_listing(&service, SOURCE).await;
        fill_listing(&service, DESTINATION).await;

        service
            .move_object(Request::new(MoveRequest {
                source_resource_address: SOURCE.to_string(),
                destination_resource_address: DESTINATION.to_string(),
                ..Default::default()
            }))
            .await
            .expect_err("the source delete fails");

        fill_listing(&service, SOURCE).await;
        fill_listing(&service, DESTINATION).await;
        assert_eq!(inner.list_count("https://bucket.example.com/source/"), 2);
        assert_eq!(inner.list_count("https://bucket.example.com/destination/"), 2);
    }
}
