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

use super::{capture_read_response, sanitize_redirect_url};
use crate::{
    access_log::context::AccessContext,
    backend::access_log::{
        utils::{get_timestamp_metadata, register_streamed_or_paginated_context},
        AccessLogService,
    },
};
use bytes::Bytes;
use futures::StreamExt;
use serde_json::json;
use storage_core::traits::{
    async_trait, fileobject::v1alpha::*, BoxFuture as DataFuture, BoxStream, Request, Result, StreamingOptions,
};

#[async_trait]
impl<S: FileObject> FileObject for AccessLogService<S> {
    fn inner(&self) -> Option<&dyn FileObject> {
        None
    }

    async fn stat(&self, request: Request<StatRequest>) -> Result<StatResponse> {
        let context = AccessContext::register_unary(request.extensions(), get_stat_request_params(request.get_ref()));

        let result = self.inner.stat(request).await;

        result.inspect(|response| context.stage_unary(get_stat_response_detail(response)))
    }

    async fn read(&self, request: Request<ReadRequest>) -> Result<BoxStream<ReadResponse>> {
        let context =
            AccessContext::register_collapsed_stream(request.extensions(), get_read_request_params(request.get_ref()));

        let result = self.inner.read(request).await;

        result.map(|stream| {
            capture_read_response(
                context,
                stream,
                |response| match &response.reply_type {
                    Some(read_response::ReplyType::Metadata(metadata)) => Some(get_metadata(metadata)),
                    _ => None,
                },
                get_read_response_detail,
            )
        })
    }

    async fn read_from_address(
        &self,
        request: Request<ReadFromAddressRequest>,
    ) -> Result<BoxStream<ReadFromAddressResponse>> {
        let context = AccessContext::register_collapsed_stream(
            request.extensions(),
            get_read_from_address_request_params(request.get_ref()),
        );

        let result = self.inner.read_from_address(request).await;

        result.map(|stream| {
            capture_read_response(
                context,
                stream,
                |response| match &response.reply_type {
                    Some(read_from_address_response::ReplyType::ResourceInfo(metadata)) => {
                        Some(get_resource_info_metadata(metadata))
                    },
                    _ => None,
                },
                get_read_from_address_response_detail,
            )
        })
    }

    async fn write(
        &self,
        request: Request<WriteParameters>,
        data_future: DataFuture<Bytes>,
    ) -> Result<BoxStream<WriteResponse>> {
        let context = AccessContext::register_collapsed_stream(
            request.extensions(),
            get_write_parameters_params(request.get_ref()),
        );

        let result = self.inner.write(request, data_future).await;

        result.map(|stream| {
            stream
                .inspect(move |result| {
                    if let Ok(response) = result {
                        if let Some(detail) = get_write_response_detail(response) {
                            context.stage_unary(detail);
                        }
                    }
                })
                .boxed()
        })
    }

    async fn delete(&self, request: Request<DeleteRequest>) -> Result<DeleteResponse> {
        let context = AccessContext::register_unary(request.extensions(), get_delete_request_params(request.get_ref()));

        let result = self.inner.delete(request).await;

        result.inspect(|response| context.stage_unary(get_delete_response_detail(response)))
    }

    async fn abort_multipart_upload(
        &self,
        request: Request<AbortMultipartUploadRequest>,
    ) -> Result<AbortMultipartUploadResponse> {
        let context = AccessContext::register_unary(
            request.extensions(),
            get_abort_multipart_upload_request_params(request.get_ref()),
        );

        let result = self.inner.abort_multipart_upload(request).await;

        result.inspect(|response| context.stage_unary(get_abort_multipart_upload_response_detail(response)))
    }

    async fn complete_multipart_upload(
        &self,
        request: Request<CompleteMultipartUploadRequest>,
    ) -> Result<CompleteMultipartUploadResponse> {
        let context = AccessContext::register_unary(
            request.extensions(),
            get_complete_multipart_upload_request_params(request.get_ref()),
        );

        let result = self.inner.complete_multipart_upload(request).await;

        result.inspect(|response| context.stage_unary(get_complete_multipart_upload_response_detail(response)))
    }

    async fn upload_part(&self, request: Request<UploadPartRequest>) -> Result<UploadPartResponse> {
        let context =
            AccessContext::register_unary(request.extensions(), get_upload_part_request_params(request.get_ref()));

        let result = self.inner.upload_part(request).await;

        result.inspect(|response| context.stage_unary(get_upload_part_response_detail(response)))
    }

    async fn complete_redirect_upload(
        &self,
        request: Request<CompleteRedirectUploadRequest>,
    ) -> Result<CompleteRedirectUploadResponse> {
        let context = AccessContext::register_unary(
            request.extensions(),
            get_complete_redirect_upload_request_params(request.get_ref()),
        );

        let result = self.inner.complete_redirect_upload(request).await;

        result.inspect(|response| context.stage_unary(get_complete_redirect_upload_response_detail(response)))
    }

    async fn fetch_write_type_info(
        &self,
        request: Request<FetchWriteTypeInfoRequest>,
    ) -> Result<FetchWriteTypeInfoResponse> {
        let context = AccessContext::register_unary(
            request.extensions(),
            get_fetch_write_type_info_request_params(request.get_ref()),
        );

        let result = self.inner.fetch_write_type_info(request).await;

        result.inspect(|response| context.stage_unary(get_fetch_write_type_info_response_detail(response)))
    }

    async fn enumerate(
        &self,
        request: Request<EnumerateRequest>,
        streaming: StreamingOptions,
    ) -> Result<BoxStream<EnumerateResponseWithContinueToken>> {
        let context = register_streamed_or_paginated_context(
            request.extensions(),
            get_enumerate_request_params(request.get_ref()),
            &streaming,
        );

        let result = self.inner.enumerate(request, streaming).await;

        result.map(|stream| {
            stream
                .inspect(move |result| {
                    if let Ok(response) = result {
                        context.stage_unary(get_enumerate_response_detail(&response.response));
                    }
                })
                .boxed()
        })
    }

    async fn copy(&self, request: Request<CopyRequest>) -> Result<CopyResponse> {
        let context = AccessContext::register_unary(request.extensions(), get_copy_request_params(request.get_ref()));

        let result = self.inner.copy(request).await;

        result.inspect(|response| context.stage_unary(get_copy_response_detail(response)))
    }

    async fn move_object(&self, request: Request<MoveRequest>) -> Result<MoveResponse> {
        let context = AccessContext::register_unary(request.extensions(), get_move_request_params(request.get_ref()));

        let result = self.inner.move_object(request).await;

        result.inspect(|response| context.stage_unary(get_move_response_detail(response)))
    }

    async fn get_optimistic_locking_support(
        &self,
        request: Request<GetOptimisticLockingSupportRequest>,
    ) -> Result<GetOptimisticLockingSupportResponse> {
        let context = AccessContext::register_unary(
            request.extensions(),
            get_get_optimistic_locking_support_request_params(request.get_ref()),
        );

        let result = self.inner.get_optimistic_locking_support(request).await;

        result.inspect(|response| context.stage_unary(get_get_optimistic_locking_support_response_detail(response)))
    }

    async fn get_native_metadata_support(
        &self,
        request: Request<GetNativeMetadataSupportRequest>,
    ) -> Result<GetNativeMetadataSupportResponse> {
        let context = AccessContext::register_unary(
            request.extensions(),
            get_get_native_metadata_support_request_params(request.get_ref()),
        );

        let result = self.inner.get_native_metadata_support(request).await;

        result.inspect(|response| context.stage_unary(get_get_native_metadata_support_response_detail(response)))
    }

    async fn is_read_only(&self, request: Request<IsReadOnlyRequest>) -> Result<IsReadOnlyResponse> {
        let context =
            AccessContext::register_unary(request.extensions(), get_is_read_only_request_params(request.get_ref()));

        let result = self.inner.is_read_only(request).await;

        result.inspect(|response| context.stage_unary(get_is_read_only_response_detail(response)))
    }
}

fn get_stat_request_params(message: &StatRequest) -> serde_json::Value {
    json!({
        "resource": message.resource_address,
        "resource_address": message.resource_address,
    })
}

fn get_stat_response_detail(message: &StatResponse) -> serde_json::Value {
    json!({ "resource_info": message.resource_info.as_ref().map(get_resource_info_metadata) })
}

fn get_read_request_params(message: &ReadRequest) -> serde_json::Value {
    json!({
        "resource": get_resource_identity(&message.resource_identity).unwrap_or_default(),
        "resource_identity": get_resource_identity(&message.resource_identity),
        "download_preference": message.download_preference.map(get_download_preference_metadata),
    })
}

fn get_read_response_detail(metadata: serde_json::Value, message: &ReadResponse) -> Option<serde_json::Value> {
    use read_response::ReplyType;

    match &message.reply_type {
        Some(ReplyType::Chunk(_)) => Some(get_read_chunk_response_detail(metadata)),
        Some(ReplyType::Redirect(redirect)) => Some(get_read_redirect_response_detail(metadata, redirect)),
        _ => None,
    }
}

fn get_read_chunk_response_detail(metadata: serde_json::Value) -> serde_json::Value {
    json!({ "metadata": metadata })
}

fn get_read_redirect_response_detail(metadata: serde_json::Value, redirect: &Redirect) -> serde_json::Value {
    json!({
        "metadata": metadata,
        "redirect": get_read_redirect_metadata(redirect),
    })
}

fn get_read_from_address_request_params(message: &ReadFromAddressRequest) -> serde_json::Value {
    json!({
        "resource": message.resource_address,
        "resource_address": message.resource_address,
        "download_preference": message.download_preference.map(get_download_preference_metadata),
    })
}

fn get_read_from_address_response_detail(
    metadata: serde_json::Value,
    message: &ReadFromAddressResponse,
) -> Option<serde_json::Value> {
    use read_from_address_response::ReplyType;

    match &message.reply_type {
        Some(ReplyType::Chunk(_)) => Some(get_read_from_address_chunk_response_detail(metadata)),
        Some(ReplyType::Redirect(redirect)) => Some(get_read_from_address_redirect_response_detail(metadata, redirect)),
        _ => None,
    }
}

fn get_read_from_address_chunk_response_detail(metadata: serde_json::Value) -> serde_json::Value {
    json!({ "resource_info": metadata })
}

fn get_read_from_address_redirect_response_detail(
    metadata: serde_json::Value,
    redirect: &Redirect,
) -> serde_json::Value {
    json!({
        "resource_info": metadata,
        "redirect": get_read_redirect_metadata(redirect),
    })
}

fn get_write_parameters_params(message: &WriteParameters) -> serde_json::Value {
    json!({
        "resource": message.destination_resource_address,
        "destination_resource_address": message.destination_resource_address,
        "previous_version": get_resource_identity(&message.previous_version),
        "data_object_size": message.data_object_size,
        "upload_preference": message.upload_preference.map(get_upload_preference_metadata),
        "fail_if_exists": message.fail_if_exists,
        "native_metadata_len": message.native_metadata.len(),
    })
}

fn get_write_response_detail(message: &WriteResponse) -> Option<serde_json::Value> {
    use write_response::WriteResponseType;

    Some(match message.write_response_type.as_ref()? {
        WriteResponseType::WriteChunksAccepted(_) => return None,
        WriteResponseType::ResourceInfo(info) => json!({ "resource_info": get_resource_info_metadata(info) }),
        WriteResponseType::WriteRedirect(redirect) => {
            json!({ "write_redirect": get_write_redirect_metadata(redirect) })
        },
        WriteResponseType::MultipartUpload(multipart) => {
            json!({ "multipart_upload": get_multipart_upload_metadata(multipart) })
        },
    })
}

fn get_delete_request_params(message: &DeleteRequest) -> serde_json::Value {
    json!({
        "resource": message.resource_address,
        "resource_address": message.resource_address,
        "previous_version": get_resource_identity(&message.previous_version),
    })
}

fn get_delete_response_detail(_message: &DeleteResponse) -> serde_json::Value {
    json!({})
}

fn get_abort_multipart_upload_request_params(message: &AbortMultipartUploadRequest) -> serde_json::Value {
    json!({
        "resource": message.destination_resource_address,
        "upload_id": message.upload_id,
        "destination_resource_address": message.destination_resource_address,
    })
}

fn get_abort_multipart_upload_response_detail(_message: &AbortMultipartUploadResponse) -> serde_json::Value {
    json!({})
}

fn get_complete_multipart_upload_request_params(message: &CompleteMultipartUploadRequest) -> serde_json::Value {
    json!({
        "resource": message.destination_resource_address,
        "upload_id": message.upload_id,
        "destination_resource_address": message.destination_resource_address,
        "parts": message.parts.iter().map(get_completed_upload_part_params).collect::<Vec<_>>(),
    })
}

fn get_complete_multipart_upload_response_detail(message: &CompleteMultipartUploadResponse) -> serde_json::Value {
    json!({ "resource_info": message.resource_info.as_ref().map(get_resource_info_metadata) })
}

fn get_upload_part_request_params(message: &UploadPartRequest) -> serde_json::Value {
    json!({
        "resource": message.destination_resource_address,
        "upload_id": message.upload_id,
        "destination_resource_address": message.destination_resource_address,
        "part_number": message.part_number,
        "part_count": message.part_count,
    })
}

fn get_upload_part_response_detail(message: &UploadPartResponse) -> serde_json::Value {
    json!({
        "part_write_redirects": message.part_write_redirects.iter().map(get_write_redirect_metadata).collect::<Vec<_>>(),
    })
}

fn get_complete_redirect_upload_request_params(message: &CompleteRedirectUploadRequest) -> serde_json::Value {
    json!({
        "resource": message.destination_resource_address,
        "destination_resource_address": message.destination_resource_address,
        "additional_headers": message.additional_headers.iter().map(get_header_metadata).collect::<Vec<_>>(),
    })
}

fn get_complete_redirect_upload_response_detail(message: &CompleteRedirectUploadResponse) -> serde_json::Value {
    json!({ "resource_info": message.resource_info.as_ref().map(get_resource_info_metadata) })
}

fn get_fetch_write_type_info_request_params(message: &FetchWriteTypeInfoRequest) -> serde_json::Value {
    json!({
        "resource": message.destination_resource_address,
        "destination_resource_address": message.destination_resource_address,
    })
}

fn get_fetch_write_type_info_response_detail(message: &FetchWriteTypeInfoResponse) -> serde_json::Value {
    json!({
        "write_type_intervals": message.write_type_intervals.iter().map(get_write_type_interval_metadata).collect::<Vec<_>>(),
    })
}

fn get_enumerate_request_params(message: &EnumerateRequest) -> serde_json::Value {
    json!({
        "resource": message.resource_address,
        "resource_address": message.resource_address,
    })
}

fn get_enumerate_response_detail(message: &EnumerateResponse) -> serde_json::Value {
    json!({ "items_len": message.items.len() })
}

fn get_copy_request_params(message: &CopyRequest) -> serde_json::Value {
    json!({
        "resource": message.destination_resource_address,
        "source_resource_identity": get_resource_identity(&message.source_resource_identity),
        "destination_resource_address": message.destination_resource_address,
        "previous_version": get_resource_identity(&message.previous_version),
        "fail_if_exists": message.fail_if_exists,
    })
}

fn get_copy_response_detail(message: &CopyResponse) -> serde_json::Value {
    json!({
        "resource_identity": get_resource_identity(&message.resource_identity),
    })
}

fn get_move_request_params(message: &MoveRequest) -> serde_json::Value {
    json!({
        "resource": message.destination_resource_address,
        "source_resource_address": message.source_resource_address,
        "source_previous_version": get_resource_identity(&message.source_previous_version),
        "destination_resource_address": message.destination_resource_address,
        "destination_previous_version": get_resource_identity(&message.destination_previous_version),
        "fail_if_exists": message.fail_if_exists,
    })
}

fn get_move_response_detail(message: &MoveResponse) -> serde_json::Value {
    json!({
        "resource_identity": get_resource_identity(&message.resource_identity),
    })
}

fn get_get_optimistic_locking_support_request_params(
    message: &GetOptimisticLockingSupportRequest,
) -> serde_json::Value {
    json!({ "resource_address": message.resource_address })
}

fn get_get_optimistic_locking_support_response_detail(
    message: &GetOptimisticLockingSupportResponse,
) -> serde_json::Value {
    json!({
        "supports_write": message.supports_write,
        "supports_delete": message.supports_delete,
        "supports_copy": message.supports_copy,
        "supports_move": message.supports_move,
        "supports_write_fail_if_exists": message.supports_write_fail_if_exists,
        "supports_copy_fail_if_exists": message.supports_copy_fail_if_exists,
        "supports_move_fail_if_exists": message.supports_move_fail_if_exists,
    })
}

fn get_get_native_metadata_support_request_params(message: &GetNativeMetadataSupportRequest) -> serde_json::Value {
    json!({ "resource_address": message.resource_address })
}

fn get_get_native_metadata_support_response_detail(message: &GetNativeMetadataSupportResponse) -> serde_json::Value {
    json!({
        "supports_native_metadata": message.supports_native_metadata,
    })
}

fn get_is_read_only_request_params(message: &IsReadOnlyRequest) -> serde_json::Value {
    json!({
        "resource": message.resource_address,
        "resource_address": message.resource_address,
    })
}

fn get_is_read_only_response_detail(message: &IsReadOnlyResponse) -> serde_json::Value {
    json!({
        "is_read_only": message.is_read_only,
    })
}

fn get_completed_upload_part_params(message: &CompletedUploadPart) -> serde_json::Value {
    json!({
        "part_number": message.part_number,
        "headers": message.headers.iter().map(get_header_metadata).collect::<Vec<_>>(),
    })
}

fn get_resource_identity(identity: &Option<ResourceIdentity>) -> Option<&str> {
    identity.as_ref().map(|identity| identity.encoded_identity.as_str())
}

fn get_resource_info_metadata(message: &ResourceInfo) -> serde_json::Value {
    json!({
        "resource_identity": get_resource_identity(&message.resource_identity),
        "metadata": message.metadata.as_ref().map(get_metadata),
    })
}

fn get_metadata(message: &Metadata) -> serde_json::Value {
    json!({
        "data_object_size": message.data_object_size,
        "last_modified_timestamp": message.last_modified_timestamp.as_ref().map(get_timestamp_metadata),
        "native_metadata_len": message.native_metadata.len(),
    })
}

fn get_header_metadata(message: &Header) -> serde_json::Value {
    json!({
        "name": message.name,
        "value": message.value,
    })
}

fn get_write_redirect_metadata(message: &WriteRedirectProperties) -> serde_json::Value {
    json!({
        "redirect_target_url": sanitize_redirect_url(&message.redirect_target_url),
        "method": get_upload_method_metadata(message.method),
        "additional_headers": message.additional_headers.iter().map(get_header_metadata).collect::<Vec<_>>(),
        "completion_header_names": message.completion_header_names,
    })
}

fn get_multipart_upload_metadata(message: &CreateMultipartUploadResponse) -> serde_json::Value {
    json!({
        "upload_id": message.upload_id,
        "first_part_write_redirect": message.first_part_write_redirect.as_ref().map(get_write_redirect_metadata),
        "maximum_parts_number": message.maximum_parts_number,
        "minimum_size_per_part": message.minimum_size_per_part,
        "maximum_size_per_part": message.maximum_size_per_part,
    })
}

fn get_write_type_interval_metadata(message: &WriteTypeForSizeInterval) -> serde_json::Value {
    json!({
        "minimum_data_object_size": message.minimum_data_object_size,
        "maximum_data_object_size": message.maximum_data_object_size,
        "preferred_upload_method": get_upload_preference_metadata(message.preferred_upload_method),
    })
}

fn get_read_redirect_metadata(message: &Redirect) -> serde_json::Value {
    json!({
        "redirect_target_url": sanitize_redirect_url(&message.redirect_target_url),
        "method": message.method,
        "additional_headers": message.additional_headers.iter().map(get_header_metadata).collect::<Vec<_>>(),
    })
}

fn get_download_preference_metadata(value: i32) -> serde_json::Value {
    match DownloadPreference::try_from(value) {
        Ok(DownloadPreference::Body) => json!("body"),
        Ok(DownloadPreference::Redirect) => json!("redirect"),
        Ok(DownloadPreference::Unspecified) | Err(_) => json!(value),
    }
}

fn get_upload_preference_metadata(value: i32) -> serde_json::Value {
    match UploadPreference::try_from(value) {
        Ok(UploadPreference::Body) => json!("body"),
        Ok(UploadPreference::Redirect) => json!("redirect"),
        Ok(UploadPreference::Multipart) => json!("multipart"),
        Ok(UploadPreference::Unspecified) | Err(_) => json!(value),
    }
}

fn get_upload_method_metadata(value: i32) -> serde_json::Value {
    match UploadMethod::try_from(value) {
        Ok(UploadMethod::Post) => json!("post"),
        Ok(UploadMethod::Put) => json!("put"),
        Ok(UploadMethod::Unspecified) | Err(_) => json!(value),
    }
}
