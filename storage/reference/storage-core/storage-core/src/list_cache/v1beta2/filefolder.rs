// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use async_trait::async_trait;
use either::Either;
use get_size2::GetSize;
use storage_core_util::debug_limited;
use tracing::instrument;

use storage_core_builder::traits::{
    filefolder::v1beta2::{
        CreateFolderRequest, CreateFolderResponse, DeleteFolderRequest, DeleteFolderResponse, FileFolder,
        FolderAddress, ListItem, ListRequest, ListResponse, ListResponseWithContinueToken, ListStatRequest,
        ListStatResponse, ListStatResponseWithContinueToken,
    },
    fileobject::v1beta2::Metadata,
    BoxStream, Request, Result, StreamingOptions,
};

use super::super::{cache, ListCache};

#[async_trait]
impl<S> FileFolder for ListCache<S>
where
    S: FileFolder,
{
    fn inner(&self) -> Option<&dyn FileFolder> {
        Some(&self.inner)
    }

    #[instrument(name = "list_cache::list", skip_all)]
    async fn list(
        &self,
        request: Request<ListRequest>,
        streaming: StreamingOptions,
    ) -> Result<BoxStream<ListResponseWithContinueToken>> {
        let folder_address = Self::ensure_trailing_slash(request.get_ref().folder.as_ref().map(|folder| &folder.uri))?;
        debug_limited!(?folder_address);

        self.list_v1beta2(
            &folder_address,
            request.metadata(),
            request.extensions(),
            streaming,
            move |list_item| match list_item {
                cache::ListItem::FolderAddress(uri) => {
                    let folder = FolderAddress { uri: uri.clone() };
                    let size = folder.get_size() as u64;
                    (Either::Left(folder), size)
                },
                cache::ListItem::ListItem { resource_address, .. } => (
                    Either::Right(resource_address.clone()),
                    resource_address.get_size() as u64,
                ),
            },
            move |subfolder_addresses, sub_resource_addresses, continue_token| ListResponseWithContinueToken {
                response: ListResponse {
                    subfolder_addresses,
                    sub_resource_addresses,
                },
                continue_token,
            },
        )
        .await
    }

    #[instrument(name = "list_cache::list_stat", skip_all)]
    async fn list_stat(
        &self,
        request: Request<ListStatRequest>,
        streaming: StreamingOptions,
    ) -> Result<BoxStream<ListStatResponseWithContinueToken>> {
        let folder_address = Self::ensure_trailing_slash(request.get_ref().folder.as_ref().map(|folder| &folder.uri))?;
        debug_limited!(?folder_address);

        self.list_v1beta2(
            &folder_address,
            request.metadata(),
            request.extensions(),
            streaming,
            move |list_item| match list_item {
                cache::ListItem::FolderAddress(uri) => {
                    let folder = FolderAddress { uri: uri.clone() };
                    let size = folder.get_size() as u64;
                    (Either::Left(folder), size)
                },
                cache::ListItem::ListItem {
                    resource_address,
                    versioned_resource_address,
                    etag,
                    data_object_size,
                    last_modified_timestamp,
                    // v1beta2 cannot carry native metadata; ignore it.
                    ..
                } => {
                    let list_item = ListItem {
                        resource_address: resource_address.clone(),
                        resource_info: Some(super::cached_resource_info(
                            resource_address,
                            versioned_resource_address,
                            etag,
                            Metadata {
                                data_object_size: *data_object_size,
                                last_modified_timestamp: *last_modified_timestamp,
                            },
                        )),
                    };
                    let size = list_item.get_size() as u64;
                    (Either::Right(list_item), size)
                },
            },
            move |subfolder_addresses, entries, continue_token| ListStatResponseWithContinueToken {
                response: ListStatResponse {
                    subfolder_addresses,
                    entries,
                },
                continue_token,
            },
        )
        .await
    }

    #[instrument(name = "list_cache::delete_folder", skip_all)]
    async fn delete_folder(&self, request: Request<DeleteFolderRequest>) -> Result<DeleteFolderResponse> {
        let folder_address = Self::ensure_trailing_slash(request.get_ref().folder.as_ref().map(|folder| &folder.uri))?;
        let response = self.inner.delete_folder(request).await?;
        // invalidate the parent folder address and all its children
        let parent_url = Self::parent_url(folder_address.clone())?;
        let key = Self::key(&parent_url)?;
        debug_limited!(?key);
        self.cache.invalidate_prefix(key.as_ref()).await;
        // also invalidate all ancestors above the parent
        let ancestor_keys = Self::ancestor_keys(folder_address)?;
        self.invalidate_ancestors(&ancestor_keys).await;
        Ok(response)
    }

    #[instrument(name = "list_cache::create_folder", skip_all)]
    async fn create_folder(&self, request: Request<CreateFolderRequest>) -> Result<CreateFolderResponse> {
        let folder_address = Self::ensure_trailing_slash(request.get_ref().folder.as_ref().map(|folder| &folder.uri))?;
        let response = self.inner.create_folder(request).await?;
        // invalidate the parent folder address and all its children
        let parent_url = Self::parent_url(folder_address.clone())?;
        let key = Self::key(&parent_url)?;
        debug_limited!(?key);
        self.cache.invalidate_prefix(key.as_ref()).await;
        // also invalidate all ancestors above the parent
        let ancestor_keys = Self::ancestor_keys(folder_address)?;
        self.invalidate_ancestors(&ancestor_keys).await;
        Ok(response)
    }
}

#[cfg(test)]
mod tests {
    use std::sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    };

    use futures::StreamExt;
    use storage_core_builder::{
        layer::Layer,
        traits::{filefolder::v1beta as ff1, fileobject::v1beta as fo1, fileobject::v1beta2::ResourceInfo},
    };

    use super::*;
    use crate::list_cache::{Config, ListCacheLayer};

    const OVERLAY_FOLDER: &str = "https://example.com/workspace.ws/";
    const OVERLAY_ADDRESS: &str = "https://example.com/workspace.ws/file";
    const BACKING_VERSIONED: &str = "https://example.com/backing/file?version-id=v1";
    const BACKING_IDENTITY: &str = "https://example.com/backing/file?etag=%22e1%22";

    /// Lists one manifest-overlay entry: the overlay address over a backing object elsewhere, as
    /// v1beta2 (overlay address, backing version where there is one) and as v1beta (the backing
    /// identity) report it. Counts the listings that reach it.
    #[derive(Clone, Default)]
    struct OverlayListing {
        versioned: Option<&'static str>,
        listings: Arc<AtomicUsize>,
    }

    fn page<T: Send + 'static>(response: T) -> Result<BoxStream<T>> {
        Ok(Box::pin(futures::stream::once(async move { Ok(response) })))
    }

    #[async_trait]
    impl FileFolder for OverlayListing {
        fn inner(&self) -> Option<&dyn FileFolder> {
            None
        }

        async fn list_stat(
            &self,
            _request: Request<ListStatRequest>,
            _streaming: StreamingOptions,
        ) -> Result<BoxStream<ListStatResponseWithContinueToken>> {
            self.listings.fetch_add(1, Ordering::SeqCst);
            page(ListStatResponseWithContinueToken {
                response: ListStatResponse {
                    subfolder_addresses: Vec::new(),
                    entries: vec![ListItem {
                        resource_address: OVERLAY_ADDRESS.to_string(),
                        resource_info: Some(ResourceInfo {
                            resource_address: OVERLAY_ADDRESS.to_string(),
                            versioned_resource_address: self.versioned.map(str::to_string),
                            etag: "\"e1\"".to_string(),
                            metadata: Some(Metadata {
                                data_object_size: Some(4),
                                last_modified_timestamp: None,
                            }),
                        }),
                    }],
                },
                continue_token: None,
            })
        }

        async fn create_folder(&self, _request: Request<CreateFolderRequest>) -> Result<CreateFolderResponse> {
            Ok(CreateFolderResponse {})
        }
    }

    #[async_trait]
    impl ff1::FileFolder for OverlayListing {
        fn inner(&self) -> Option<&dyn ff1::FileFolder> {
            None
        }

        #[allow(deprecated)] // v1beta reports the resource identity.
        async fn list_stat(
            &self,
            _request: Request<ff1::ListStatRequest>,
            _streaming: StreamingOptions,
        ) -> Result<BoxStream<ff1::ListStatResponseWithContinueToken>> {
            self.listings.fetch_add(1, Ordering::SeqCst);
            page(ff1::ListStatResponseWithContinueToken {
                response: ff1::ListStatResponse {
                    subfolder_addresses: Vec::new(),
                    entries: vec![ff1::ListItem {
                        resource_address: OVERLAY_ADDRESS.to_string(),
                        resource_info: Some(fo1::ResourceInfo {
                            resource_identity: Some(fo1::ResourceIdentity {
                                encoded_identity: BACKING_IDENTITY.to_string(),
                            }),
                            metadata: Some(fo1::Metadata {
                                data_object_size: Some(4),
                                last_modified_timestamp: None,
                            }),
                        }),
                    }],
                },
                continue_token: None,
            })
        }
    }

    async fn service(listing: OverlayListing) -> ListCache<OverlayListing> {
        let config = Config {
            invalidate_on_update: true,
            ..Config::default()
        };
        ListCacheLayer::new(config, None, None)
            .await
            .expect("build")
            .expect("enabled")
            .layer(listing)
    }

    async fn list_stat_entries(service: &ListCache<OverlayListing>) -> Vec<ListItem> {
        let mut stream = FileFolder::list_stat(
            service,
            Request::new(ListStatRequest {
                folder: Some(FolderAddress {
                    uri: OVERLAY_FOLDER.to_string(),
                }),
            }),
            StreamingOptions::Streamed,
        )
        .await
        .expect("list_stat");
        let mut entries = Vec::new();
        while let Some(page) = stream.next().await {
            entries.extend(page.expect("list_stat page").response.entries);
        }
        entries
    }

    #[allow(deprecated)] // v1beta reports the resource identity.
    async fn v1beta_identities(service: &ListCache<OverlayListing>) -> Vec<String> {
        let mut stream = ff1::FileFolder::list_stat(
            service,
            Request::new(ff1::ListStatRequest {
                folder: Some(ff1::FolderAddress {
                    uri: OVERLAY_FOLDER.to_string(),
                }),
            }),
            StreamingOptions::Streamed,
        )
        .await
        .expect("v1beta list_stat");
        let mut identities = Vec::new();
        while let Some(page) = stream.next().await {
            for entry in page.expect("v1beta list_stat page").response.entries {
                let identity = entry.resource_info.and_then(|info| info.resource_identity);
                identities.push(identity.expect("v1beta reports an identity").encoded_identity);
            }
        }
        identities
    }

    #[tokio::test]
    async fn list_stat_keeps_the_overlay_address_of_a_cached_entry() {
        let service = service(OverlayListing {
            versioned: Some(BACKING_VERSIONED),
            ..Default::default()
        })
        .await;

        // The first call fills the cache, the second is answered from it; both must report the
        // overlay address the listing gave, not the backing address.
        for _ in 0..2 {
            let entries = list_stat_entries(&service).await;
            assert_eq!(entries.len(), 1);
            let entry = &entries[0];
            assert_eq!(entry.resource_address, OVERLAY_ADDRESS);
            let info = entry.resource_info.as_ref().expect("resource info");
            assert_eq!(info.resource_address, OVERLAY_ADDRESS);
            assert_eq!(info.etag, "\"e1\"");
            assert_eq!(info.versioned_resource_address.as_deref(), Some(BACKING_VERSIONED));
        }
        assert_eq!(service.inner.listings.load(Ordering::SeqCst), 1);
    }

    /// A listing filled through one version must not answer the other: v1beta2 reports no
    /// identity, and an unversioned overlay entry carries nothing to rebuild the backing one from.
    #[tokio::test]
    async fn v1beta2_and_v1beta_listings_of_an_unversioned_overlay_are_cached_apart() {
        let service = service(OverlayListing::default()).await;

        let entries = list_stat_entries(&service).await;
        assert_eq!(
            entries[0].resource_info.as_ref().unwrap().resource_address,
            OVERLAY_ADDRESS
        );
        // v1beta still serves the backing identity, from its own listing.
        assert_eq!(v1beta_identities(&service).await, vec![BACKING_IDENTITY.to_string()]);
        assert_eq!(service.inner.listings.load(Ordering::SeqCst), 2);

        // Each is answered from its own cached listing, in either order.
        assert_eq!(v1beta_identities(&service).await, vec![BACKING_IDENTITY.to_string()]);
        let entries = list_stat_entries(&service).await;
        let info = entries[0].resource_info.as_ref().unwrap();
        assert_eq!(info.resource_address, OVERLAY_ADDRESS);
        assert_eq!(info.etag, "\"e1\"");
        assert!(info.versioned_resource_address.is_none());
        assert_eq!(service.inner.listings.load(Ordering::SeqCst), 2);
    }

    /// CreateFolder changes the parent's listing for every API version, so it clears the cached
    /// v1beta2 and the shared v1alpha/v1beta listing of the parent.
    #[tokio::test]
    async fn create_folder_invalidates_the_cached_parent_listings() {
        let service = service(OverlayListing::default()).await;
        list_stat_entries(&service).await;
        v1beta_identities(&service).await;
        assert_eq!(service.inner.listings.load(Ordering::SeqCst), 2);

        FileFolder::create_folder(
            &service,
            Request::new(CreateFolderRequest {
                folder: Some(FolderAddress {
                    uri: format!("{OVERLAY_FOLDER}created/"),
                }),
            }),
        )
        .await
        .expect("create_folder");

        list_stat_entries(&service).await;
        v1beta_identities(&service).await;
        assert_eq!(service.inner.listings.load(Ordering::SeqCst), 4);
    }

    /// A new folder also changes what its ancestors hold, so CreateFolder clears their cached
    /// listings in both partitions, not only the direct parent's: here the cached listing is the
    /// grandparent of the folder created.
    #[tokio::test]
    async fn create_folder_invalidates_the_cached_ancestor_listings() {
        let service = service(OverlayListing::default()).await;
        list_stat_entries(&service).await;
        v1beta_identities(&service).await;
        assert_eq!(service.inner.listings.load(Ordering::SeqCst), 2);

        FileFolder::create_folder(
            &service,
            Request::new(CreateFolderRequest {
                folder: Some(FolderAddress {
                    uri: format!("{OVERLAY_FOLDER}parent/created/"),
                }),
            }),
        )
        .await
        .expect("create_folder");

        list_stat_entries(&service).await;
        v1beta_identities(&service).await;
        assert_eq!(service.inner.listings.load(Ordering::SeqCst), 4);
    }
}
