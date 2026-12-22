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

use bytes::Bytes;
use futures::StreamExt;
use storage_core::traits::{fileobject::v1beta2::*, BoxFuture, BoxStream, Request, Result, StreamingOptions};
use tonic::async_trait;

use crate::{
    backend::{metadata::Metadata, url_remapper::service::UrlRemapperService},
    common::{
        request::RequestExt,
        url_remapper::{
            error::UrlRewriteError, CheckpointMetadataCache, RewriteMode, RewriteResult, RuleTag, UrlRemapper,
        },
    },
    error::UnexpectedError,
};

impl<T: Metadata> UrlRemapper<T> {
    /// Rewrite all urls in a resource info: the plain address and the versioned address. The etag describes the backend object and passes through unchanged.
    pub(in crate::backend::url_remapper) async fn response_rewrite_resource_info_v1beta2(
        &self,
        rule_tag: RuleTag,
        info: ResourceInfo,
        cache: Option<&mut CheckpointMetadataCache>,
    ) -> Result<ResourceInfo> {
        let etag = (!info.etag.is_empty()).then_some(info.etag.as_str());
        let versioned_resource_address = match info.versioned_resource_address {
            Some(address) => Some(
                self.rev_rewrite_versioned_address_with_tag(rule_tag, &address, etag, cache)
                    .await?
                    .map(|(address, _)| address)
                    .unwrap_or(address),
            ),
            None => None,
        };

        Ok(ResourceInfo {
            resource_address: self
                .rev_rewrite_unversioned_url_with_tag(rule_tag, &info.resource_address, RewriteMode::Precise)
                .unwrap_or(info.resource_address),
            versioned_resource_address,
            ..info
        })
    }

    /// Rewrite a read response.
    pub(super) async fn response_rewrite_read_response_v1beta2(
        &self,
        rule_tag: RuleTag,
        response: ReadResponse,
    ) -> Result<ReadResponse> {
        use read_response::ReplyType;

        Ok(ReadResponse {
            reply_type: match response.reply_type {
                Some(ReplyType::ResourceInfo(resource_info)) => Some(ReplyType::ResourceInfo(
                    self.response_rewrite_resource_info_v1beta2(rule_tag, resource_info, None)
                        .await?,
                )),
                other => other,
            },
        })
    }

    /// Rewrite a enumerate response.
    pub(super) fn response_rewrite_enumerate_response_v1beta2(
        &self,
        rule_tag: RuleTag,
        response: EnumerateResponseWithContinueToken,
    ) -> EnumerateResponseWithContinueToken {
        EnumerateResponseWithContinueToken {
            response: EnumerateResponse {
                items: response
                    .response
                    .items
                    .into_iter()
                    .map(|address_info| ResourceInfo {
                        resource_address: self
                            .rev_rewrite_unversioned_url_with_tag(
                                rule_tag,
                                &address_info.resource_address,
                                RewriteMode::Precise,
                            )
                            .unwrap_or(address_info.resource_address),
                        versioned_resource_address: address_info.versioned_resource_address.map(|address| {
                            self.rev_rewrite_unversioned_url_with_tag(rule_tag, &address, RewriteMode::Precise)
                                .unwrap_or(address)
                        }),
                        ..address_info
                    })
                    .collect(),
            },
            ..response
        }
    }

    /// Rewrite a piece of resource info returned from a write, copy or move call: the plain address
    /// and the versioned address. The etag passes through unchanged. This call skips
    /// reverse checkpoint mapping!
    pub(super) fn response_rewrite_write_resource_info_v1beta2(
        &self,
        rule_tag: RuleTag,
        resource_info: ResourceInfo,
    ) -> ResourceInfo {
        let rewrite = |address: String| {
            self.rev_rewrite_unversioned_url_with_tag(rule_tag, &address, RewriteMode::Precise)
                .unwrap_or(address)
        };

        ResourceInfo {
            resource_address: rewrite(resource_info.resource_address),
            versioned_resource_address: resource_info.versioned_resource_address.map(rewrite),
            etag: resource_info.etag,
            metadata: resource_info.metadata,
        }
    }

    /// Rewrite a write response.
    pub(super) fn response_rewrite_write_response_v1beta2(
        &self,
        rule_tag: RuleTag,
        response: WriteResponse,
    ) -> Result<WriteResponse> {
        use write_response::WriteResponseType;

        if let Some(WriteResponseType::ResourceInfo(resource_info)) = response.write_response_type {
            Ok(WriteResponse {
                write_response_type: Some(WriteResponseType::ResourceInfo(
                    self.response_rewrite_write_resource_info_v1beta2(rule_tag, resource_info),
                )),
            })
        } else {
            Ok(response)
        }
    }
}

#[async_trait]
impl<T: Metadata, S: FileObject> FileObject for UrlRemapperService<T, S> {
    fn inner(&self) -> Option<&dyn FileObject> {
        Some(&self.inner)
    }

    async fn stat(&self, request: Request<StatRequest>) -> Result<StatResponse> {
        let RewriteResult::Mapped(address, rule_tag) = self
            .mapper
            .fwd_rewrite_versioned_url(&request.get_ref().resource_address, RewriteMode::Precise)
            .await
            .map_err(UrlRewriteError::into_invalid_argument_error)?
        else {
            return self.inner.stat(request).await;
        };

        let stat_result = self
            .inner
            .stat(request.map(|_| StatRequest {
                resource_address: address,
            }))
            .await?;
        let resource_info = stat_result
            .resource_info
            .ok_or_else(UnexpectedError::resource_info_missing)?;

        Ok(StatResponse {
            resource_info: Some(
                self.mapper
                    .response_rewrite_resource_info_v1beta2(rule_tag, resource_info, None)
                    .await?,
            ),
        })
    }

    async fn read(&self, request: Request<ReadRequest>) -> Result<BoxStream<ReadResponse>> {
        let RewriteResult::Mapped(address, rule_tag) = self
            .mapper
            .fwd_rewrite_versioned_url(&request.get_ref().resource_address, RewriteMode::Precise)
            .await
            .map_err(UrlRewriteError::into_invalid_argument_error)?
        else {
            return self.inner.read(request).await;
        };

        let stream = self
            .inner
            .read(request.map(|message| ReadRequest {
                resource_address: address,
                ..message
            }))
            .await?;

        Ok(Box::pin({
            let mapper = self.mapper.clone();
            stream.then(move |response_or_error| {
                let mapper = mapper.clone();
                async move {
                    match response_or_error {
                        Ok(response) => mapper.response_rewrite_read_response_v1beta2(rule_tag, response).await,
                        Err(error) => Err(error),
                    }
                }
            })
        }))
    }

    async fn write(
        &self,
        request: Request<WriteParameters>,
        data_future: BoxFuture<Bytes>,
    ) -> Result<BoxStream<WriteResponse>> {
        let RewriteResult::Mapped(destination_resource_address, rule_tag) = self
            .mapper
            .fwd_rewrite_unversioned_url(&request.get_ref().destination_resource_address, RewriteMode::Precise)
        else {
            return self.inner.write(request, data_future).await;
        };

        let stream = self
            .inner
            .write(
                request.map(|message| WriteParameters {
                    destination_resource_address,
                    ..message
                }),
                data_future,
            )
            .await?;

        Ok(Box::pin({
            let mapper = self.mapper.clone();
            stream.then(move |response_or_error| {
                let response = response_or_error
                    .map(|response| mapper.response_rewrite_write_response_v1beta2(rule_tag, response));
                async move { response? }
            })
        }))
    }

    async fn delete(&self, request: Request<DeleteRequest>) -> Result<DeleteResponse> {
        let RewriteResult::Mapped(resource_address, _) = self
            .mapper
            .fwd_rewrite_unversioned_url(&request.get_ref().resource_address, RewriteMode::Precise)
        else {
            return self.inner.delete(request).await;
        };

        self.inner
            .delete(request.map(|message| DeleteRequest {
                resource_address,
                ..message
            }))
            .await
    }

    async fn abort_multipart_upload(
        &self,
        request: Request<AbortMultipartUploadRequest>,
    ) -> Result<AbortMultipartUploadResponse> {
        let resource_address = self
            .mapper
            .fwd_rewrite_unversioned_url(&request.get_ref().destination_resource_address, RewriteMode::Precise);

        self.inner
            .abort_multipart_upload(request.map(|message| AbortMultipartUploadRequest {
                destination_resource_address: resource_address.unwrap_or(message.destination_resource_address),
                ..message
            }))
            .await
    }

    async fn complete_multipart_upload(
        &self,
        request: Request<CompleteMultipartUploadRequest>,
    ) -> Result<CompleteMultipartUploadResponse> {
        let RewriteResult::Mapped(destination_resource_address, rule_tag) = self
            .mapper
            .fwd_rewrite_unversioned_url(&request.get_ref().destination_resource_address, RewriteMode::Precise)
        else {
            return self.inner.complete_multipart_upload(request).await;
        };

        let response = self
            .inner
            .complete_multipart_upload(request.map(|message| CompleteMultipartUploadRequest {
                destination_resource_address,
                ..message
            }))
            .await?;

        Ok(CompleteMultipartUploadResponse {
            resource_info: response.resource_info.map(|resource_info| {
                self.mapper
                    .response_rewrite_write_resource_info_v1beta2(rule_tag, resource_info)
            }),
        })
    }

    async fn upload_part(&self, request: Request<UploadPartRequest>) -> Result<UploadPartResponse> {
        let resource_address = self
            .mapper
            .fwd_rewrite_unversioned_url(&request.get_ref().destination_resource_address, RewriteMode::Precise);

        self.inner
            .upload_part(request.map(|message| UploadPartRequest {
                destination_resource_address: resource_address.unwrap_or(message.destination_resource_address),
                ..message
            }))
            .await
    }

    async fn complete_redirect_upload(
        &self,
        request: Request<CompleteRedirectUploadRequest>,
    ) -> Result<CompleteRedirectUploadResponse> {
        let RewriteResult::Mapped(destination_resource_address, rule_tag) = self
            .mapper
            .fwd_rewrite_unversioned_url(&request.get_ref().destination_resource_address, RewriteMode::Precise)
        else {
            return self.inner.complete_redirect_upload(request).await;
        };

        let response = self
            .inner
            .complete_redirect_upload(request.map(|message| CompleteRedirectUploadRequest {
                destination_resource_address,
                ..message
            }))
            .await?;

        Ok(CompleteRedirectUploadResponse {
            resource_info: response.resource_info.map(|resource_info| {
                self.mapper
                    .response_rewrite_write_resource_info_v1beta2(rule_tag, resource_info)
            }),
        })
    }

    async fn fetch_write_type_info(
        &self,
        request: Request<FetchWriteTypeInfoRequest>,
    ) -> Result<FetchWriteTypeInfoResponse> {
        let resource_address = self
            .mapper
            .fwd_rewrite_unversioned_url(&request.get_ref().destination_resource_address, RewriteMode::Precise);

        self.inner
            .fetch_write_type_info(request.map(|message| FetchWriteTypeInfoRequest {
                destination_resource_address: resource_address.unwrap_or(message.destination_resource_address),
            }))
            .await
    }

    async fn enumerate(
        &self,
        request: Request<EnumerateRequest>,
        streaming: StreamingOptions,
    ) -> Result<BoxStream<EnumerateResponseWithContinueToken>> {
        let RewriteResult::Mapped(address, rule_tag) = self
            .mapper
            .fwd_rewrite_unversioned_url(&request.get_ref().resource_address, RewriteMode::Fuzzy)
        else {
            return self.inner.enumerate(request, streaming).await;
        };

        let stream = self
            .inner
            .enumerate(
                request.map(|_| EnumerateRequest {
                    resource_address: address,
                }),
                streaming,
            )
            .await?;

        Ok(Box::pin({
            let mapper = self.mapper.clone();
            stream.then(move |response_or_error| {
                let response_or_error = response_or_error
                    .map(|response| mapper.response_rewrite_enumerate_response_v1beta2(rule_tag, response));
                async move { response_or_error }
            })
        }))
    }
    async fn copy(&self, request: Request<CopyRequest>) -> Result<CopyResponse> {
        let (source, destination) = self
            .request_rewrite_copy_or_move(
                &request.get_ref().source_resource_address,
                &request.get_ref().destination_resource_address,
            )
            .await?;
        if source.is_none() && destination.is_none() {
            return self.inner.copy(request).await;
        }

        let rule_tag = destination.as_ref().map(|(_, rule_tag)| *rule_tag);
        let response = self
            .inner
            .copy(request.map(|message| {
                CopyRequest {
                    source_resource_address: source.unwrap_or(message.source_resource_address),
                    destination_resource_address: destination
                        .map(|(address, _)| address)
                        .unwrap_or(message.destination_resource_address),
                    ..message
                }
            }))
            .await?;

        Ok(CopyResponse {
            resource_info: self.response_rewrite_copy_or_move_resource_info(rule_tag, response.resource_info),
        })
    }

    async fn move_object(&self, request: Request<MoveRequest>) -> Result<MoveResponse> {
        let (source, destination) = self
            .request_rewrite_copy_or_move(
                &request.get_ref().source_resource_address,
                &request.get_ref().destination_resource_address,
            )
            .await?;
        if source.is_none() && destination.is_none() {
            return self.inner.move_object(request).await;
        }

        let rule_tag = destination.as_ref().map(|(_, rule_tag)| *rule_tag);
        let response = self
            .inner
            .move_object(request.map(|message| {
                MoveRequest {
                    source_resource_address: source.unwrap_or(message.source_resource_address),
                    destination_resource_address: destination
                        .map(|(address, _)| address)
                        .unwrap_or(message.destination_resource_address),
                    ..message
                }
            }))
            .await?;

        Ok(MoveResponse {
            resource_info: self.response_rewrite_copy_or_move_resource_info(rule_tag, response.resource_info),
        })
    }
}

impl<T: Metadata, S: FileObject> UrlRemapperService<T, S> {
    /// Rewrite the source and destination of a Copy or Move request. The source
    /// may be a versioned address; the destination is a plain one. Each is `None` when no rule maps it.
    async fn request_rewrite_copy_or_move(
        &self,
        source: &str,
        destination: &str,
    ) -> Result<(Option<String>, Option<(String, RuleTag)>)> {
        let source = match self
            .mapper
            .fwd_rewrite_versioned_url(source, RewriteMode::Precise)
            .await
            .map_err(UrlRewriteError::into_invalid_argument_error)?
        {
            RewriteResult::Mapped(address, _) => Some(address),
            RewriteResult::Unchanged => None,
        };
        let destination = match self
            .mapper
            .fwd_rewrite_unversioned_url(destination, RewriteMode::Precise)
        {
            RewriteResult::Mapped(address, rule_tag) => Some((address, rule_tag)),
            RewriteResult::Unchanged => None,
        };

        Ok((source, destination))
    }

    /// Rewrite the destination ResourceInfo a Copy or Move returns, when a rule
    /// mapped the destination.
    fn response_rewrite_copy_or_move_resource_info(
        &self,
        rule_tag: Option<RuleTag>,
        resource_info: Option<ResourceInfo>,
    ) -> Option<ResourceInfo> {
        match (rule_tag, resource_info) {
            (Some(rule_tag), Some(resource_info)) => Some(
                self.mapper
                    .response_rewrite_write_resource_info_v1beta2(rule_tag, resource_info),
            ),
            (_, resource_info) => resource_info,
        }
    }
}
