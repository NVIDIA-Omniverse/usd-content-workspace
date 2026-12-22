// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use async_trait::async_trait;
use futures::StreamExt;
use tracing::instrument;

use crate::small_object_cache::cache::{
    canonical_backend_identity, insert_cache_entry, meta_key, SmallObjectCache, SmallObjectCacheEntry,
};
use crate::small_object_cache::error::Error;
use storage_core_builder::traits::{
    error::{Result, StorageError},
    filefolder::v1beta2::{FileFolder, ListItem as ListFolderItem, ListStatRequest, ListStatResponseWithContinueToken},
    fileobject::v1beta2::{
        read_response, Chunk, DownloadPreference, FileObject, ReadRequest, ReadResponse,
        ResourceInfo as ResourceInfoV1Beta2, StatRequest, StatResponse,
    },
    BoxStream, Request, StreamingOptions,
};
use storage_core_util::api_types::{Header, IdentityAddress, ReadPart, Redirect, ResourceInfo};
use storage_core_util::cache::ApiVersion;
use storage_core_util::cache::CacheControl;

#[async_trait]
impl<S> FileObject for SmallObjectCache<S>
where
    S: FileObject,
{
    fn inner(&self) -> Option<&dyn FileObject> {
        Some(&self.inner)
    }

    #[instrument(name = "small_object_cache::stat", skip_all)]
    async fn stat(&self, request: Request<StatRequest>) -> Result<StatResponse> {
        if request
            .extensions()
            .get::<CacheControl>()
            .is_some_and(CacheControl::bypasses_cache)
        {
            return self.inner.stat(request).await;
        }
        let generation = self.cache.generation_snapshot();
        let response = self.inner.stat(request).await?;
        if let Some(entry) = stat_response_to_metadata_entry(&response) {
            let key = meta_key(&entry.resource_info.encoded_identity, ApiVersion::V1Beta2);
            insert_cache_entry(&self.cache, &self.l2_write_semaphore, key, entry, generation).await;
        }
        Ok(response)
    }

    #[instrument(name = "small_object_cache::read", skip_all)]
    async fn read(&self, request: Request<ReadRequest>) -> Result<BoxStream<ReadResponse>> {
        // NoCache: never serve from or populate the body cache for this request. A conditional read
        // is passed through too: a body cached under the stat identity cannot enforce the caller's
        // etag, so the backend performs the conditional GET.
        if request
            .extensions()
            .get::<CacheControl>()
            .is_some_and(CacheControl::bypasses_cache)
            || request.get_ref().if_match_etag.is_some()
        {
            return self.inner.read(request).await;
        }
        // If we have a cached resource info from the stat call, then we can use it to read from the cache
        // Perhaps we could also perform the stat here.
        if let Some(cached_resource_info) = request.extensions().get::<ResourceInfoV1Beta2>() {
            let resource_identity = cache_identity(cached_resource_info)?;
            let download_preference = *request
                .get_ref()
                .download_preference
                .as_ref()
                .unwrap_or(&DownloadPreference::Unspecified.into());
            let inner = self.inner.clone();
            let internal_stream = self
                .read_internal(
                    resource_identity.clone(),
                    ApiVersion::V1Beta2,
                    download_preference,
                    |_hint| async move {
                        // The caller already injected ResourceInfo into extensions (checked above),
                        // so any cache hint from small_object_cache's own identity-keyed cache is
                        // redundant here. Ignore it.
                        let s = inner.read(request).await?;
                        let read_part_stream = s.map(|r| r.and_then(read_response_to_read_part));
                        Ok(Box::pin(read_part_stream) as BoxStream<ReadPart>)
                    },
                )
                .await?;

            let stream = internal_stream.map(move |result| -> Result<ReadResponse> {
                let reply_type = match result? {
                    ReadPart::ResourceInfo(resource_info) => read_response::ReplyType::ResourceInfo(
                        resource_info
                            .try_into()
                            .map_err(|e: storage_core_util::error::Error| Error::internal(e.to_string()))?,
                    ),
                    ReadPart::Chunk(chunk) => read_response::ReplyType::Chunk(Chunk { chunk }),
                    ReadPart::Redirect(redirect) => read_response::ReplyType::Redirect(redirect.into()),
                };
                Ok(ReadResponse {
                    reply_type: Some(reply_type),
                })
            });

            Ok(Box::pin(stream))
        } else {
            self.inner.read(request).await
        }
    }
}

/// The canonical backend identity a v1beta2 ResourceInfo encodes. v1beta2 reports no identity, so
/// it is rebuilt from the address fields; the cache keys entries by it for every API version.
fn cache_identity(resource_info: &ResourceInfoV1Beta2) -> Result<String> {
    let identity = IdentityAddress {
        resource_address: resource_info.resource_address.clone(),
        versioned_resource_address: resource_info.versioned_resource_address.clone(),
        etag: resource_info.etag.clone(),
    }
    .to_identity()
    .map_err(|e| Error::internal(format!("backend returned an invalid resource address: {e}")))?;
    canonical_backend_identity(&identity)
}

fn read_response_to_read_part(val: ReadResponse) -> std::result::Result<ReadPart, StorageError> {
    match val.reply_type {
        Some(read_response::ReplyType::ResourceInfo(resource_info)) => {
            let encoded_identity = cache_identity(&resource_info)?;
            let metadata = resource_info
                .metadata
                .ok_or_else(|| Error::internal("Resource info has no metadata"))?;
            Ok(ReadPart::ResourceInfo(ResourceInfo {
                resource_address: resource_info.resource_address,
                versioned_resource_address: resource_info.versioned_resource_address,
                etag: resource_info.etag,
                native_metadata: Default::default(),
                encoded_identity,
                data_object_size: metadata.data_object_size,
                last_modified_timestamp: metadata.last_modified_timestamp,
            }))
        },
        Some(read_response::ReplyType::Chunk(chunk)) => Ok(ReadPart::Chunk(chunk.chunk)),
        Some(read_response::ReplyType::Redirect(redirect)) => Ok(ReadPart::Redirect(Redirect {
            redirect_target_url: redirect.redirect_target_url,
            // v1beta2 redirects are always read with GET.
            method: "GET".to_string(),
            additional_headers: redirect
                .additional_headers
                .into_iter()
                .map(|h| Header {
                    name: h.name,
                    value: h.value,
                })
                .collect(),
        })),
        None => Err(Error::internal("No reply type in ReadResponse").into()),
    }
}

fn stat_response_to_metadata_entry(response: &StatResponse) -> Option<SmallObjectCacheEntry> {
    let resource_info = response.resource_info.as_ref()?;
    // A malformed address must not turn a successful stat into an error. Skip this optional cache
    // population and return the backend reply.
    let encoded = cache_identity(resource_info).ok()?;
    Some(SmallObjectCacheEntry {
        bytes: None,
        resource_info: ResourceInfo {
            resource_address: resource_info.resource_address.clone(),
            versioned_resource_address: resource_info.versioned_resource_address.clone(),
            etag: resource_info.etag.clone(),
            native_metadata: Default::default(),
            encoded_identity: encoded,
            data_object_size: resource_info.metadata.as_ref().and_then(|m| m.data_object_size),
            last_modified_timestamp: resource_info.metadata.as_ref().and_then(|m| m.last_modified_timestamp),
        },
    })
}

#[async_trait]
impl<S> FileFolder for SmallObjectCache<S>
where
    S: FileFolder,
{
    fn inner(&self) -> Option<&dyn FileFolder> {
        Some(&self.inner)
    }

    #[instrument(name = "small_object_cache::list_stat", skip_all)]
    async fn list_stat(
        &self,
        request: Request<ListStatRequest>,
        streaming: StreamingOptions,
    ) -> Result<BoxStream<ListStatResponseWithContinueToken>> {
        let cache = self.cache.clone();
        let l2_write_semaphore = self.l2_write_semaphore.clone();
        let generation = self.cache.generation_snapshot();
        let stream = self.inner.list_stat(request, streaming).await?;
        let stream = stream.inspect(move |item| {
            let Ok(token) = item else {
                return;
            };
            for entry in &token.response.entries {
                if let Some(cache_entry) = list_item_to_metadata_entry(entry) {
                    let key = meta_key(&cache_entry.resource_info.encoded_identity, ApiVersion::V1Beta2);
                    let cache = cache.clone();
                    let l2_write_semaphore = l2_write_semaphore.clone();
                    tokio::spawn(async move {
                        insert_cache_entry(&cache, &l2_write_semaphore, key, cache_entry, generation).await;
                    });
                }
            }
        });
        Ok(Box::pin(stream))
    }
}

fn list_item_to_metadata_entry(entry: &ListFolderItem) -> Option<SmallObjectCacheEntry> {
    let resource_info = entry.resource_info.as_ref()?;
    let encoded = cache_identity(resource_info).ok()?;
    Some(SmallObjectCacheEntry {
        bytes: None,
        resource_info: ResourceInfo {
            resource_address: resource_info.resource_address.clone(),
            versioned_resource_address: resource_info.versioned_resource_address.clone(),
            etag: resource_info.etag.clone(),
            native_metadata: Default::default(),
            encoded_identity: encoded,
            data_object_size: resource_info.metadata.as_ref().and_then(|m| m.data_object_size),
            last_modified_timestamp: resource_info.metadata.as_ref().and_then(|m| m.last_modified_timestamp),
        },
    })
}

#[cfg(test)]
mod tests {
    use storage_core_builder::traits::fileobject::v1beta2::Metadata;

    use super::*;

    fn stat_response(resource_address: &str) -> StatResponse {
        StatResponse {
            resource_info: Some(ResourceInfoV1Beta2 {
                resource_address: resource_address.to_string(),
                versioned_resource_address: Some("https://example.com/object?version-id=v1".to_string()),
                etag: "\"e1\"".to_string(),
                metadata: Some(Metadata {
                    data_object_size: Some(29),
                    last_modified_timestamp: None,
                }),
            }),
        }
    }

    #[test]
    fn invalid_stat_address_is_not_cacheable() {
        let mut response = stat_response("not a URL");
        response.resource_info.as_mut().unwrap().versioned_resource_address = None;
        assert!(stat_response_to_metadata_entry(&response).is_none());
    }

    #[test]
    fn stat_metadata_entry_keeps_address_and_etag() {
        let entry =
            stat_response_to_metadata_entry(&stat_response("https://example.com/object")).expect("cacheable stat");
        assert_eq!(entry.resource_info.resource_address, "https://example.com/object");
        assert_eq!(
            entry.resource_info.versioned_resource_address.as_deref(),
            Some("https://example.com/object?version-id=v1")
        );
        assert_eq!(entry.resource_info.etag, "\"e1\"");
        assert_eq!(entry.resource_info.data_object_size, Some(29));
    }
}
