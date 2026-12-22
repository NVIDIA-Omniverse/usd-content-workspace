// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use bytes::{Bytes, BytesMut};
use futures::StreamExt;
use std::collections::HashSet;
use storage_core_util::cache::CacheControl;
use storage_core_util::{debug_limited, trace_limited, warn_limited};
use tracing::instrument;

use storage_core_builder::traits::{
    async_trait,
    error::Result,
    fileobject::v1beta2::{
        read_response, write_response, AbortMultipartUploadRequest, AbortMultipartUploadResponse,
        CompleteMultipartUploadRequest, CompleteMultipartUploadResponse, CompleteRedirectUploadRequest,
        CompleteRedirectUploadResponse, CopyRequest, CopyResponse, DeleteRequest, DeleteResponse, DownloadPreference,
        EnumerateRequest, EnumerateResponse, EnumerateResponseWithContinueToken, FetchWriteTypeInfoRequest,
        FetchWriteTypeInfoResponse, FileObject, MoveRequest, MoveResponse, ReadRequest, ReadResponse, ResourceInfo,
        StatRequest, StatResponse, UploadPartRequest, UploadPartResponse, WriteParameters, WriteResponse,
    },
    BoxFuture, BoxStream, Extensions, MetadataMap, Pagination, Request, StreamingOptions,
};

use super::super::{
    error::Error,
    format::{encode_relative_path, ManifestEntryValue, ManifestFile, WorkspaceKey},
    AddressClass, ManifestService, ManifestState,
};
use super::{WorkspaceEnumerateToken, WorkspaceMutationAction};

#[async_trait]
impl<S, R> FileObject for ManifestService<S, R>
where
    S: FileObject,
    R: FileObject,
{
    fn inner(&self) -> Option<&dyn FileObject> {
        Some(&self.inner)
    }

    #[instrument(name = "manifest::stat", skip_all)]
    async fn stat(&self, request: Request<StatRequest>) -> Result<StatResponse> {
        self.stat_impl_with(
            &request.get_ref().resource_address.clone(),
            request,
            |key, metadata, extensions| self.read_manifest_v1beta2(key, metadata, extensions),
            |request| async move { self.inner.stat(request).await },
            |value, address| {
                Ok(StatResponse {
                    resource_info: Some(manifest_resource_info(value, address)?),
                })
            },
        )
        .await
    }

    #[instrument(name = "manifest::read", skip_all)]
    async fn read(&self, request: Request<ReadRequest>) -> Result<BoxStream<ReadResponse>> {
        let request_metadata = request.metadata().clone();
        let request_extensions = request.extensions().clone();
        let download_preference = request.get_ref().download_preference;
        let resource_address = request.get_ref().resource_address.clone();
        let if_match_etag = request.get_ref().if_match_etag.clone();

        let key = match self.classify_address(&resource_address)? {
            AddressClass::NotWorkspace => return self.inner.read(request).await,
            AddressClass::ManifestFile { .. } => {
                // Manifest layer owns the manifest's cache — don't let the caches below double-cache
                // the reserved object (§11.1).
                let mut request = request;
                request.extensions_mut().insert(CacheControl::NoCache);
                return self.inner.read(request).await;
            },
            AddressClass::WorkspacePath { key } => key,
        };

        let object_path = key.object_path.clone();
        let state = self
            .get_manifest_state(&key, |key| {
                self.read_manifest_v1beta2(key, request_metadata.clone(), request_extensions.clone())
            })
            .await?;

        let entry_value = match state {
            ManifestState::Loaded(manifest) => {
                let Some(object_path) = object_path else {
                    return self.inner.read(request).await;
                };
                let Some(entry_value) = manifest.get(&object_path) else {
                    return self.inner.read(request).await;
                };
                entry_value.clone()
            },
            ManifestState::Absent => return self.inner.read(request).await,
            ManifestState::Invalid => return Err(ManifestService::<S>::invalid_manifest_error().into()),
        };

        let validators = entry_value.backing_validators()?;
        // Compare and forward the etag in the strong, quoted form Stat reports for the entry.
        let backing_etag = validators.strong_etag()?;
        let if_match_etag = match if_match_etag {
            Some(expected) if expected.is_empty() => {
                return Err(Error::invalid_argument("if_match_etag must not be empty").into())
            },
            Some(expected) if expected != backing_etag => {
                return Err(Error::failed_precondition("manifest entry etag does not match if_match_etag").into())
            },
            Some(expected) => Some(expected),
            // The entry names one instance. A versioned backing address already reads exactly that
            // one, and stays cacheable; an unversioned one is read with the entry's etag, so a
            // replaced object fails rather than serving other bytes.
            None if validators.versioned_resource_address.is_some() => None,
            None => Some(backing_etag),
        };
        // Read the pinned backing reference through the resolver's Read. A conditional
        // read makes the layers below bypass their caches and the backend validates afresh, so a
        // missing or replaced object fails the precondition. The response reports the overlay
        // address.
        let backing_request = tonic::Request::from_parts(
            request_metadata,
            request_extensions,
            ReadRequest {
                resource_address: validators.backing_address,
                download_preference,
                if_match_etag,
            },
        )
        .into();
        let stream = self.resolver.read(backing_request).await?;
        Ok(Box::pin(stream.map(move |result| {
            result.map(|mut response| {
                if let Some(read_response::ReplyType::ResourceInfo(info)) = response.reply_type.as_mut() {
                    info.resource_address = resource_address.clone();
                }
                response
            })
        })))
    }

    #[instrument(name = "manifest::enumerate", skip_all)]
    async fn enumerate(
        &self,
        request: Request<EnumerateRequest>,
        streaming: StreamingOptions,
    ) -> Result<BoxStream<EnumerateResponseWithContinueToken>> {
        let resource_address = request.get_ref().resource_address.clone();
        let key = match self.classify_address(&resource_address)? {
            AddressClass::NotWorkspace | AddressClass::ManifestFile { .. } => {
                return self.inner.enumerate(request, streaming).await
            },
            AddressClass::WorkspacePath { key } => key,
        };

        let state = self
            .get_manifest_state(&key, |key| {
                self.read_manifest_v1beta2(key, request.metadata().clone(), request.extensions().clone())
            })
            .await?;

        let manifest = match state {
            ManifestState::Loaded(manifest) => manifest,
            ManifestState::Absent => return self.inner.enumerate(request, streaming).await,
            ManifestState::Invalid => return Err(ManifestService::<S>::invalid_manifest_error().into()),
        };

        let prefix = key.object_path.as_deref().unwrap_or("");
        let mut manifest_items: Vec<_> = manifest
            .iter()
            .filter(|(relative_path, _)| {
                if prefix.is_empty() {
                    true
                } else {
                    relative_path.starts_with(prefix)
                }
            })
            .map(|(relative_path, entry_value)| {
                // Report the overlay address (as Stat does) with the backing validator and version.
                let overlay_address = format!("{}/{}", key.workspace_path, encode_relative_path(relative_path));
                Ok((
                    relative_path.clone(),
                    manifest_resource_info(entry_value, &overlay_address)?,
                ))
            })
            .collect::<Result<Vec<_>>>()?;
        manifest_items.sort_by(|a, b| a.0.cmp(&b.0));
        let shadow_paths: HashSet<String> = manifest_items
            .iter()
            .map(|(relative_path, _)| super::normalize_workspace_path(relative_path))
            .collect();

        self.enumerate_merged_v1beta2(key.workspace_path, request, streaming, manifest_items, shadow_paths)
            .await
    }

    #[instrument(name = "manifest::write", skip_all)]
    async fn write(
        &self,
        request: Request<WriteParameters>,
        data_future: BoxFuture<Bytes>,
    ) -> Result<BoxStream<WriteResponse>> {
        let destination = request.get_ref().destination_resource_address.clone();
        let action = self
            .mutation_action_for_path(
                &destination,
                request.metadata().clone(),
                request.extensions().clone(),
                |key, metadata, extensions| self.read_manifest_v1beta2(key, metadata, extensions),
            )
            .await?;

        match action {
            WorkspaceMutationAction::Delegate => self.inner.write(request, data_future).await,
            WorkspaceMutationAction::ManifestFile { workspace_path } => {
                let stream = self.inner.write(request, data_future).await?;
                Ok(
                    self.invalidate_manifest_on_stream_item(workspace_path, stream, |response: &WriteResponse| {
                        matches!(
                            response.write_response_type,
                            Some(write_response::WriteResponseType::ResourceInfo(_))
                        )
                    }),
                )
            },
        }
    }

    #[instrument(name = "manifest::delete", skip_all)]
    async fn delete(&self, request: Request<DeleteRequest>) -> Result<DeleteResponse> {
        let resource_address = request.get_ref().resource_address.clone();
        let action = self
            .mutation_action_for_path(
                &resource_address,
                request.metadata().clone(),
                request.extensions().clone(),
                |key, metadata, extensions| self.read_manifest_v1beta2(key, metadata, extensions),
            )
            .await?;
        let workspace_path = match action {
            WorkspaceMutationAction::Delegate => None,
            WorkspaceMutationAction::ManifestFile { workspace_path } => Some(workspace_path),
        };

        let response = self.inner.delete(request).await?;
        if let Some(workspace_path) = workspace_path {
            self.invalidate_manifest_state(&workspace_path).await;
        }
        Ok(response)
    }

    #[instrument(name = "manifest::abort_multipart_upload", skip_all)]
    async fn abort_multipart_upload(
        &self,
        request: Request<AbortMultipartUploadRequest>,
    ) -> Result<AbortMultipartUploadResponse> {
        let destination = request.get_ref().destination_resource_address.clone();
        self.mutation_action_for_path(
            &destination,
            request.metadata().clone(),
            request.extensions().clone(),
            |key, metadata, extensions| self.read_manifest_v1beta2(key, metadata, extensions),
        )
        .await?;
        self.inner.abort_multipart_upload(request).await
    }

    #[instrument(name = "manifest::complete_multipart_upload", skip_all)]
    async fn complete_multipart_upload(
        &self,
        request: Request<CompleteMultipartUploadRequest>,
    ) -> Result<CompleteMultipartUploadResponse> {
        let destination = request.get_ref().destination_resource_address.clone();
        let action = self
            .mutation_action_for_path(
                &destination,
                request.metadata().clone(),
                request.extensions().clone(),
                |key, metadata, extensions| self.read_manifest_v1beta2(key, metadata, extensions),
            )
            .await?;
        let workspace_path = match action {
            WorkspaceMutationAction::Delegate => None,
            WorkspaceMutationAction::ManifestFile { workspace_path } => Some(workspace_path),
        };

        let response = self.inner.complete_multipart_upload(request).await?;
        if let Some(workspace_path) = workspace_path {
            self.invalidate_manifest_state(&workspace_path).await;
        }
        Ok(response)
    }

    #[instrument(name = "manifest::upload_part", skip_all)]
    async fn upload_part(&self, request: Request<UploadPartRequest>) -> Result<UploadPartResponse> {
        let destination = request.get_ref().destination_resource_address.clone();
        self.mutation_action_for_path(
            &destination,
            request.metadata().clone(),
            request.extensions().clone(),
            |key, metadata, extensions| self.read_manifest_v1beta2(key, metadata, extensions),
        )
        .await?;
        self.inner.upload_part(request).await
    }

    #[instrument(name = "manifest::complete_redirect_upload", skip_all)]
    async fn complete_redirect_upload(
        &self,
        request: Request<CompleteRedirectUploadRequest>,
    ) -> Result<CompleteRedirectUploadResponse> {
        let destination = request.get_ref().destination_resource_address.clone();
        let action = self
            .mutation_action_for_path(
                &destination,
                request.metadata().clone(),
                request.extensions().clone(),
                |key, metadata, extensions| self.read_manifest_v1beta2(key, metadata, extensions),
            )
            .await?;
        let workspace_path = match action {
            WorkspaceMutationAction::Delegate => None,
            WorkspaceMutationAction::ManifestFile { workspace_path } => Some(workspace_path),
        };

        let response = self.inner.complete_redirect_upload(request).await?;
        if let Some(workspace_path) = workspace_path {
            self.invalidate_manifest_state(&workspace_path).await;
        }
        Ok(response)
    }

    #[instrument(name = "manifest::fetch_write_type_info", skip_all)]
    async fn fetch_write_type_info(
        &self,
        request: Request<FetchWriteTypeInfoRequest>,
    ) -> Result<FetchWriteTypeInfoResponse> {
        let destination = request.get_ref().destination_resource_address.clone();
        self.mutation_action_for_path(
            &destination,
            request.metadata().clone(),
            request.extensions().clone(),
            |key, metadata, extensions| self.read_manifest_v1beta2(key, metadata, extensions),
        )
        .await?;
        self.inner.fetch_write_type_info(request).await
    }
    #[instrument(name = "manifest::copy", skip_all)]
    async fn copy(&self, mut request: Request<CopyRequest>) -> Result<CopyResponse> {
        let source = request.get_ref().source_resource_address.clone();
        if let AddressClass::WorkspacePath { key } = self.classify_address(&source)? {
            let object_path = key.object_path.clone();
            let request_metadata = request.metadata().clone();
            let request_extensions = request.extensions().clone();
            let state = self
                .get_manifest_state(&key, |key| {
                    self.read_manifest_v1beta2(key, request_metadata.clone(), request_extensions.clone())
                })
                .await?;
            match state {
                ManifestState::Loaded(manifest) => {
                    if let Some(entry) = object_path.as_ref().and_then(|path| manifest.get(path)) {
                        let validators = entry.backing_validators()?;
                        let backing_address = validators.backing_address.clone();
                        // Compared and forwarded in the strong, quoted form Stat reports.
                        let backing_etag = validators.strong_etag()?;
                        match request.get_ref().if_match_source_etag.as_deref() {
                            Some("") => {
                                return Err(Error::invalid_argument("if_match_source_etag must not be empty").into())
                            },
                            Some(expected) if expected != backing_etag => {
                                return Err(Error::failed_precondition(
                                    "manifest entry etag does not match if_match_source_etag",
                                )
                                .into())
                            },
                            _ => {},
                        }
                        // A manifest entry is read through `resolver`, the chain that authorizes reads
                        // of backing objects. The copy itself mutates the destination, so it goes
                        // through `inner` like every other mutation, where the caches below this layer
                        // invalidate the destination. Stat the backing object through `resolver`
                        // first, as the caller, so a caller who may not read it cannot copy it.
                        let authorize = tonic::Request::from_parts(
                            request.metadata().clone(),
                            request.extensions().clone(),
                            StatRequest {
                                resource_address: backing_address.clone(),
                            },
                        )
                        .into();
                        self.resolver.stat(authorize).await?;
                        // Copy the exact backing instance the entry pins.
                        let source_request = request.get_mut();
                        source_request.source_resource_address = backing_address;
                        source_request.if_match_source_etag = Some(backing_etag);
                    }
                },
                ManifestState::Absent => {},
                ManifestState::Invalid => return Err(ManifestService::<S>::invalid_manifest_error().into()),
            }
        }
        let destination = request.get_ref().destination_resource_address.clone();
        let action = self
            .mutation_action_for_path(
                &destination,
                request.metadata().clone(),
                request.extensions().clone(),
                |key, metadata, extensions| self.read_manifest_v1beta2(key, metadata, extensions),
            )
            .await?;
        let workspace_path = match action {
            WorkspaceMutationAction::Delegate => None,
            WorkspaceMutationAction::ManifestFile { workspace_path } => Some(workspace_path),
        };

        let response = self.inner.copy(request).await?;
        if let Some(workspace_path) = workspace_path {
            self.invalidate_manifest_state(&workspace_path).await;
        }
        Ok(response)
    }

    #[instrument(name = "manifest::move_object", skip_all)]
    async fn move_object(&self, request: Request<MoveRequest>) -> Result<MoveResponse> {
        let source = request.get_ref().source_resource_address.clone();
        let destination = request.get_ref().destination_resource_address.clone();
        // Moving out of or into a workspace is a mutation of both paths, so both are checked.
        let mut workspace_paths = Vec::new();
        for address in [&source, &destination] {
            let action = self
                .mutation_action_for_path(
                    address,
                    request.metadata().clone(),
                    request.extensions().clone(),
                    |key, metadata, extensions| self.read_manifest_v1beta2(key, metadata, extensions),
                )
                .await?;
            if let WorkspaceMutationAction::ManifestFile { workspace_path } = action {
                workspace_paths.push(workspace_path);
            }
        }

        // Invalidate on failure too: a move can overwrite the destination and then fail to delete
        // the source.
        let result = self.inner.move_object(request).await;
        workspace_paths.sort();
        workspace_paths.dedup();
        for workspace_path in workspace_paths {
            self.invalidate_manifest_state(&workspace_path).await;
        }
        result
    }
}

/// Reports a manifest entry under its overlay address, the one a client writes or deletes
/// through, while keeping the backing object's etag and versioned address.
pub(in crate::manifest) fn manifest_resource_info(
    value: &ManifestEntryValue,
    overlay_address: &str,
) -> std::result::Result<ResourceInfo, Error> {
    let mut info = ResourceInfo::try_from(value)?;
    info.resource_address = overlay_address.to_string();
    Ok(info)
}

impl<S, R> ManifestService<S, R>
where
    S: storage_core_builder::traits::fileobject::v1beta2::FileObject,
{
    async fn enumerate_merged_v1beta2(
        &self,
        workspace_path: String,
        request: Request<EnumerateRequest>,
        streaming: StreamingOptions,
        manifest_items: Vec<(String, ResourceInfo)>,
        shadow_paths: HashSet<String>,
    ) -> Result<BoxStream<EnumerateResponseWithContinueToken>> {
        let manifest_count = manifest_items.len();
        match streaming {
            StreamingOptions::Streamed => {
                let mut backend_stream = self.inner.enumerate(request, StreamingOptions::Streamed).await?;
                let mut manifest_stream = manifest_enumerate_stream(self, manifest_items, StreamingOptions::Streamed);

                Ok(Box::pin(async_stream::stream! {
                    while let Some(response) = backend_stream.next().await {
                        match response {
                            Ok(response) => {
                                yield Ok(filter_enumerate_response(&workspace_path, &shadow_paths, response));
                            },
                            Err(e) if manifest_count > 0 && super::is_not_found_error(&e) => break,
                            Err(e) => {
                                yield Err(e);
                                return;
                            },
                        }
                    }
                    while let Some(response) = manifest_stream.next().await {
                        yield response;
                    }
                }))
            },
            StreamingOptions::Paginated(pagination) => {
                match WorkspaceEnumerateToken::from_continuation_handle(pagination.continuation_handle.clone())? {
                    WorkspaceEnumerateToken::Backend { cursor } => {
                        let backend_stream = self
                            .inner
                            .enumerate(
                                request,
                                StreamingOptions::Paginated(Pagination {
                                    continuation_handle: cursor,
                                    max_page_size: pagination.max_page_size,
                                }),
                            )
                            .await?;
                        let mut manifest_stream = wrap_manifest_enumerate_tokens(manifest_enumerate_stream(
                            self,
                            manifest_items,
                            StreamingOptions::Paginated(Pagination {
                                continuation_handle: Some("0".to_string()),
                                max_page_size: pagination.max_page_size,
                            }),
                        ));
                        Ok(Box::pin(async_stream::stream! {
                            let mut yielded_backend_page = false;
                            let mut backend_stream = backend_stream;
                            while let Some(response) = backend_stream.next().await {
                                match response {
                                    Ok(response) => {
                                        yielded_backend_page = true;
                                        let mut response = filter_enumerate_response(&workspace_path, &shadow_paths, response);
                                        response.continue_token = match response.continue_token.take() {
                                            Some(cursor) => WorkspaceEnumerateToken::backend_continue(Some(cursor)),
                                            None if manifest_count > 0 => Some(WorkspaceEnumerateToken::manifest_continue(0)),
                                            None => None,
                                        };
                                        yield Ok(response);
                                    },
                                    Err(e) if manifest_count > 0 && super::is_not_found_error(&e) => {
                                        while let Some(response) = manifest_stream.next().await {
                                            yield response;
                                        }
                                        return;
                                    },
                                    Err(e) => {
                                        yield Err(e);
                                        return;
                                    },
                                }
                            }

                            if !yielded_backend_page && manifest_count > 0 {
                                while let Some(response) = manifest_stream.next().await {
                                    yield response;
                                }
                            }
                        }))
                    },
                    WorkspaceEnumerateToken::Manifest { index } => {
                        Ok(wrap_manifest_enumerate_tokens(manifest_enumerate_stream(
                            self,
                            manifest_items,
                            StreamingOptions::Paginated(Pagination {
                                continuation_handle: Some(index.to_string()),
                                max_page_size: pagination.max_page_size,
                            }),
                        )))
                    },
                }
            },
        }
    }
}

impl<S, R> ManifestService<S, R>
where
    R: storage_core_builder::traits::fileobject::v1beta2::FileObject,
{
    pub async fn read_manifest_v1beta2(
        &self,
        manifest_key: WorkspaceKey,
        metadata: MetadataMap,
        extensions: Extensions,
    ) -> Result<ManifestState> {
        debug_limited!("Reading manifest: {}", manifest_key.manifest_path);

        // The manifest layer is the authoritative cache for the parsed manifest; bypass the caches
        // below for this body read so they can't serve a stale `.manifest` that would defeat
        // activation (§11.1).
        let mut extensions = extensions;
        extensions.insert(CacheControl::NoCache);
        let read_request = tonic::Request::from_parts(
            metadata,
            extensions,
            ReadRequest {
                resource_address: manifest_key.manifest_path.clone(),
                download_preference: Some(DownloadPreference::Body.into()),
                if_match_etag: None,
            },
        )
        .into();
        let mut stream = match self.resolver.read(read_request).await {
            Ok(stream) => stream,
            Err(e) if e.tonic_status().code() == tonic::Code::NotFound => return Ok(ManifestState::Absent),
            Err(e) => return Err(e),
        };

        // The first message should be a ResourceInfo
        let _ = match stream.next().await {
            Some(Ok(response)) => response,
            Some(Err(e)) if e.tonic_status().code() == tonic::Code::NotFound => return Ok(ManifestState::Absent),
            Some(Err(e)) => {
                return Err(e);
            },
            None => {
                return Err(Error::internal("No response from fileobject read").into());
            },
        };

        // Gather the chunks into a single BytesMut
        let mut manifest = BytesMut::new();
        while let Some(response) = stream.next().await {
            let response = response?;
            match response.reply_type {
                Some(read_response::ReplyType::Chunk(chunk)) => {
                    manifest.extend_from_slice(&chunk.chunk);
                },

                _ => {
                    return Err(Error::internal("Unexpected response from fileobject read").into());
                },
            }
        }
        let manifest = manifest.freeze();

        // Parse the JSON blob as a ManifestFile object
        let manifest_file: ManifestFile = match serde_json::from_slice(&manifest) {
            Ok(manifest_file) => manifest_file,
            Err(e) => {
                warn_limited!(
                    workspace_path = %manifest_key.workspace_path,
                    error = %e,
                    "Invalid workspace manifest JSON"
                );
                return Ok(ManifestState::Invalid);
            },
        };

        trace_limited!("Parsed manifest with {} files", manifest_file.files.len());

        let manifest = match manifest_file.into_manifest() {
            Ok(manifest) => manifest,
            Err(e) => {
                warn_limited!(
                    workspace_path = %manifest_key.workspace_path,
                    error = %e,
                    "Invalid workspace manifest"
                );
                return Ok(ManifestState::Invalid);
            },
        };

        Ok(ManifestState::Loaded(manifest))
    }
}

fn manifest_enumerate_stream<S, R>(
    service: &ManifestService<S, R>,
    manifest_items: Vec<(String, ResourceInfo)>,
    streaming: StreamingOptions,
) -> BoxStream<EnumerateResponseWithContinueToken> {
    let items = manifest_items.into_iter().map(|(_relative_path, item)| item).collect();

    service.stream_enumerate_response(items, streaming, |items, continue_token| {
        EnumerateResponseWithContinueToken {
            response: EnumerateResponse { items },
            continue_token,
        }
    })
}

fn filter_enumerate_response(
    workspace_path: &str,
    shadow_paths: &HashSet<String>,
    mut response: EnumerateResponseWithContinueToken,
) -> EnumerateResponseWithContinueToken {
    response.response.items.retain(|item| {
        ManifestService::<()>::workspace_relative_path(workspace_path, &item.resource_address)
            .is_none_or(|relative_path| !shadow_paths.contains(&relative_path))
    });
    response
}

fn wrap_manifest_enumerate_tokens(
    stream: BoxStream<EnumerateResponseWithContinueToken>,
) -> BoxStream<EnumerateResponseWithContinueToken> {
    Box::pin(stream.map(|response| {
        response.map(|mut response| {
            response.continue_token = response
                .continue_token
                .and_then(|token| token.parse::<usize>().ok())
                .map(WorkspaceEnumerateToken::manifest_continue);
            response
        })
    }))
}
