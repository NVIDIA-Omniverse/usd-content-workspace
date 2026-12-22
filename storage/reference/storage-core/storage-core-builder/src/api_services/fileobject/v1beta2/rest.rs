// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use std::sync::atomic::Ordering;

// Third-party imports
use axum::{
    body::Body,
    extract::{Path, Query, State},
    response::Response as AxumResponse,
    routing::*,
};
use futures::StreamExt;
use http::StatusCode;
use storage_core_util::{
    axum::{JsonRequestParts, RequestParts},
    error_limited, log_if_slow,
};
use tracing::instrument;

use crate::api_services::error::{log_http_error, ProblemDetails};
use utoipa::OpenApi;

// Local imports
use super::super::super::REQUEST_ID;
use super::super::utils::collect_body_streamed_future;
use super::types::*;
use super::utils::*;
use crate::api_services::fileobject::v1beta2::FileObject;
use crate::api_services::rest_utils::{empty_response, json_response};
use crate::traits::{
    fileobject::v1beta2::{
        copy_request::DestinationPrecondition as CopyDestinationPrecondition,
        move_request::DestinationPrecondition as MoveDestinationPrecondition, read_response,
        write_response::WriteResponseType, AbortMultipartUploadRequest, CompleteMultipartUploadRequest,
        CompleteRedirectUploadRequest, CompletedUploadPart, CopyRequest, CopyResponse, DeleteRequest, EnumerateRequest,
        FetchWriteTypeInfoRequest, Header, MoveRequest, MoveResponse, ReadRequest, Redirect, ResourceInfo, StatRequest,
        UploadPartRequest, UploadPreference, WriteParameters,
    },
    MetadataMap, Pagination, StreamingOptions,
};
use crate::{ingress::rest::ToRestService, traits::fileobject::v1beta2::FileObject as FileObjectTrait};

/// How a copy or move guards its destination. The REST requests carry
/// `if_match_destination_etag` and `fail_if_exists` as two query parameters, while the proto makes them a
/// `destination_precondition` oneof, so setting both is rejected here.
enum DestinationGuard {
    IfMatchEtag(String),
    FailIfExists,
}

impl From<DestinationGuard> for CopyDestinationPrecondition {
    fn from(guard: DestinationGuard) -> Self {
        match guard {
            DestinationGuard::IfMatchEtag(etag) => Self::IfMatchDestinationEtag(etag),
            DestinationGuard::FailIfExists => Self::FailIfExists(true),
        }
    }
}

impl From<DestinationGuard> for MoveDestinationPrecondition {
    fn from(guard: DestinationGuard) -> Self {
        match guard {
            DestinationGuard::IfMatchEtag(etag) => Self::IfMatchDestinationEtag(etag),
            DestinationGuard::FailIfExists => Self::FailIfExists(true),
        }
    }
}

fn destination_precondition(
    if_match_destination_etag: Option<String>,
    fail_if_exists: Option<bool>,
) -> Result<Option<DestinationGuard>, ProblemDetails> {
    match (if_match_destination_etag, fail_if_exists.unwrap_or(false)) {
        (Some(_), true) => Err(ProblemDetails::from_status(
            StatusCode::BAD_REQUEST,
            &tonic::Status::invalid_argument(
                "if_match_destination_etag and fail_if_exists are mutually exclusive: if_match_destination_etag \
                 requires the destination to exist and match, fail_if_exists requires it not to exist. Set only one.",
            ),
        )),
        (Some(etag), false) => Ok(Some(DestinationGuard::IfMatchEtag(etag))),
        (None, true) => Ok(Some(DestinationGuard::FailIfExists)),
        (None, false) => Ok(None),
    }
}

impl<L> ToRestService for FileObject<L>
where
    L: FileObjectTrait,
{
    fn service(&self) -> axum::Router {
        // Every route is /<api>/{address}/<sub-operation>, with the address a single percent-encoded
        // path segment.
        axum::Router::new()
            .route(
                "/v1beta2/fileobject/{resource_address}",
                head(stat_by_address)
                    .get(read)
                    .put(write_by_address)
                    .delete(delete_by_address),
            )
            .route(
                "/v1beta2/fileobject/{resource_address}/multipart/abort",
                post(abort_multipart_upload),
            )
            .route(
                "/v1beta2/fileobject/{resource_address}/multipart/complete",
                post(complete_multipart_upload),
            )
            .route(
                "/v1beta2/fileobject/{resource_address}/multipart/prepare",
                post(prepare_multipart_upload),
            )
            .route(
                "/v1beta2/fileobject/{resource_address}/redirect/complete",
                post(complete_redirect_upload),
            )
            .route("/v1beta2/fileobject/{resource_address}/copy", post(copy))
            .route("/v1beta2/fileobject/{resource_address}/move", post(move_object))
            .route("/v1beta2/fileobject/{resource_address}/enumerate", get(enumerate))
            .route(
                "/v1beta2/fileobject/{resource_address}/upload-options",
                get(fetch_write_type_info),
            )
            .with_state(self.clone())
    }

    fn openapi(&self) -> Option<crate::ingress::rest::OpenAPI> {
        Some(crate::ingress::rest::OpenAPI::new(
            "fileobject/v1beta2",
            "/v1beta2/fileobject/openapi.json",
            true,
            ApiDoc::openapi(),
        ))
    }
}

#[utoipa::path(
    head,
    path = "/v1beta2/fileobject/{resource_address}",
    params(
        ("resource_address" = String, Path, description = "The address of the file object to stat"),
    ),
    responses(
        (status = 204, description = "File object stat successful",
            headers(
                ("x-nvidia-omniverse-storage-metadata" = String, description = "Metadata of the file object encoded in JSON"),
                ("x-nvidia-omniverse-storage-etag" = String, description = "Strong, quoted etag of the file object; always present"),
                ("x-nvidia-omniverse-storage-resource-address" = String, description = "Plain, unversioned address of the file object, percent-encoded"),
                ("x-nvidia-omniverse-storage-versioned-resource-address" = String, description = "Versioned address of the exact instance, where the backend has versions, percent-encoded"),
            ),
        )
    ),
    tag = "v1beta2",
)]
#[instrument(name = "rest::stat_by_address", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn stat_by_address<S: FileObjectTrait>(
    State(state): State<FileObject<S>>,
    Path(resource_address): Path<String>,
    RequestParts(headers, extensions, _): RequestParts,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::stat_by_address").with_context(resource_address.as_str());
    let request = StatRequest {
        resource_address: resource_address.clone(),
    };
    let result = state
        .file_object
        .stat(tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into())
        .await
        .map_err(|e| log_http_error(e.as_ref(), &resource_address))?;
    let Some(resource_info) = result.resource_info else {
        error_limited!(
            code = %StatusCode::INTERNAL_SERVER_ERROR,
            context = resource_address,
            "ResourceInfo is not present in the stat response"
        );
        return Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR));
    };

    let builder = AxumResponse::builder();
    add_headers_from_resource_info(resource_info, builder)?
        .status(StatusCode::NO_CONTENT)
        .body(Body::empty())
        .map_err(|e| {
            error_limited!(
                code = %StatusCode::INTERNAL_SERVER_ERROR,
                context = resource_address,
                error = %e
            );
            ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR)
        })
}

#[utoipa::path(
    get,
    path = "/v1beta2/fileobject/{resource_address}",
    params(
        ("resource_address" = String, Path, description = "The address of the file object to read"),
        ("query" = ReadByAddressQueryParams, Query, description = "Query parameters for the read request"),
    ),
    responses(
        (status = 200, description = "File object read successful, data in body",
            headers(
                ("x-nvidia-omniverse-storage-metadata" = String, description = "Metadata of the file object encoded in JSON"),
                ("x-nvidia-omniverse-storage-etag" = String, description = "Strong, quoted etag of the file object; always present"),
                ("x-nvidia-omniverse-storage-resource-address" = String, description = "Plain, unversioned address of the file object, percent-encoded"),
                ("x-nvidia-omniverse-storage-versioned-resource-address" = String, description = "Versioned address of the exact instance, where the backend has versions, percent-encoded"),
            ),
        ),
        (status = 300, description = "Redirect to an HTTP server via pre-signed URL, returns redirection information as JSON data.",
            headers(
                ("x-nvidia-omniverse-storage-metadata" = String, description = "Metadata of the file object encoded in JSON"),
                ("x-nvidia-omniverse-storage-etag" = String, description = "Strong, quoted etag of the file object; always present"),
                ("x-nvidia-omniverse-storage-resource-address" = String, description = "Plain, unversioned address of the file object, percent-encoded"),
                ("x-nvidia-omniverse-storage-versioned-resource-address" = String, description = "Versioned address of the exact instance, where the backend has versions, percent-encoded"),
            ),
            body = Redirect,
        ),
    ),
    tag = "v1beta2",
)]
#[instrument(name = "rest::read", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn read<S: FileObjectTrait>(
    State(state): State<FileObject<S>>,
    Path(resource_address): Path<String>,
    Query(query): Query<ReadByAddressQueryParams>,
    RequestParts(headers, extensions, _): RequestParts,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::read").with_context(resource_address.as_str());
    let request = ReadRequest {
        resource_address: resource_address.clone(),
        download_preference: query.download_preference.map(|d| d.into()),
        if_match_etag: query.if_match_etag,
    };
    let mut stream = state
        .file_object
        .read(tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into())
        .await
        .map_err(|e| log_http_error(e.as_ref(), &resource_address))?;

    // The first message should be a ResourceInfo
    let response = match stream.next().await {
        Some(Ok(response)) => response,
        Some(Err(e)) => {
            error_limited!(
                code = %e.http_status(),
                context = resource_address,
                error = %e
            );
            return Err(ProblemDetails::from_error(e.as_ref()));
        },
        None => {
            error_limited!(
                code = %StatusCode::INTERNAL_SERVER_ERROR,
                context = resource_address,
                "Failed to receive data from Storage Service stream"
            );
            return Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR));
        },
    };
    let Some(read_response::ReplyType::ResourceInfo(resource_info)) = response.reply_type else {
        error_limited!(
            code = %StatusCode::INTERNAL_SERVER_ERROR,
            context = resource_address,
            "First message from Storage Service stream is not a ResourceInfo"
        );
        return Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR));
    };

    // Create a peekable stream to look at the next message without consuming it
    let mut peek = stream.peekable();
    match std::pin::Pin::new(&mut peek).peek().await {
        Some(Ok(response)) => match &response.reply_type {
            Some(read_response::ReplyType::ResourceInfo(_)) => {
                error_limited!(
                    code = %StatusCode::INTERNAL_SERVER_ERROR,
                    context = resource_address,
                    "Second message from Storage Service stream is a ResourceInfo"
                );
                Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR))
            },
            // A chunk indicates the data is being streamed back to the client
            Some(read_response::ReplyType::Chunk(_)) => {
                let builder = AxumResponse::builder();
                let context_stream = resource_address.clone();
                Ok(add_headers_from_resource_info(resource_info, builder)?
                    .header("Content-Type", "application/octet-stream")
                    // Map the stream to return the bytes from the chunk
                    .body(Body::from_stream(peek.map(move |r| match r {
                        Ok(r) => match r.reply_type {
                            Some(read_response::ReplyType::Chunk(chunk)) => Ok(chunk.chunk),
                            _ => {
                                error_limited!(
                                    code = %StatusCode::INTERNAL_SERVER_ERROR,
                                    context = context_stream,
                                    "Unexpected Non-Chunk message in read response"
                                );
                                Err(Box::new(InternalError {
                                    message: "Unexpected Non-Chunk message in read response".to_string(),
                                }) as axum::BoxError)
                            },
                        },
                        Err(e) => {
                            log_http_error(e.as_ref(), &context_stream);
                            Err(e as axum::BoxError)
                        },
                    })))
                    .map_err(|e| {
                        error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_address, error = %e);
                        ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR)
                    })?)
            },
            // Otherwise it's a redirect
            Some(read_response::ReplyType::Redirect(redirect)) => {
                let builder = AxumResponse::builder();
                Ok(add_headers_from_resource_info(resource_info, builder)?
                    .header("Content-Type", "application/json")
                    .status(StatusCode::MULTIPLE_CHOICES)
                    .body(Body::from(serde_json::to_string(&redirect).map_err(|e| {
                        error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_address, error = %e);
                        ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR)
                    })?))
                    .map_err(|e| {
                        error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_address, error = %e);
                        ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR)
                    })?)
            },
            None => {
                error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_address, "Storage Service stream ended unexpectedly");
                Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR))
            },
        },
        Some(Err(e)) => Err(ProblemDetails::from_error(e.as_ref())),
        None => {
            // If the object is empty, no chunks will be returned, but it's still a valid response
            if let Some(metadata) = resource_info.metadata {
                if let Some(data_object_size) = metadata.data_object_size {
                    if data_object_size == 0 {
                        let builder = AxumResponse::builder();
                        return add_headers_from_resource_info(resource_info, builder)?
                            .status(StatusCode::OK)
                            .body(Body::empty())
                            .map_err(|e| {
                                error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_address, error = %e);
                                ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR)
                            });
                    }
                }
            }
            error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_address, "Storage Service stream ended unexpectedly");
            Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR))
        },
    }
}

#[utoipa::path(
    put,
    path = "/v1beta2/fileobject/{resource_address}",
    params(
        ("resource_address" = String, Path, description = "The address of the file object to write"),
        ("query" = WriteByAddressQueryParams, Query, description = "Query parameters for the write request"),
    ),
    responses(
        (status = 201, description = "File object write successful", body = ResourceInfo),
        (status = 300, description = "Either a redirect to a different upload location or multipart request properties.", body = WriteResponse),
        (status = 400, description = "Bad request."),
        (status = 409, description = "Conflict."),
        (status = 412, description = "Precondition failed."),
        (status = 501, description = "The backend does not support fail_if_exists for write."),
    ),
    tag = "v1beta2",
)]
#[instrument(name = "rest::write_by_address", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn write_by_address<S: FileObjectTrait>(
    State(state): State<FileObject<S>>,
    Path(resource_address): Path<String>,
    Query(query): Query<WriteByAddressQueryParams>,
    RequestParts(headers, extensions, body): RequestParts,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::write_by_address").with_context(resource_address.as_str());
    let params = WriteParameters {
        destination_resource_address: resource_address.clone(),
        upload_preference: query.upload_preference.map(|u| match u.as_str() {
            "body" => UploadPreference::Body as i32,
            "redirect" => UploadPreference::Redirect as i32,
            "multipart" => UploadPreference::Multipart as i32,
            _ => UploadPreference::Unspecified as i32,
        }),
        fail_if_exists: query.fail_if_exists,
        data_object_size: query.data_object_size,
        if_match_etag: query.if_match_etag,
    };
    let mut stream = state
        .file_object
        .write(
            tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, params).into(),
            collect_body_streamed_future(body.into_data_stream(), Some, query.data_object_size as usize),
        )
        .await
        .map_err(|e| log_http_error(e.as_ref(), &resource_address))?;

    match stream.next().await {
        Some(Ok(response)) => match response.write_response_type {
            Some(response) => match response {
                WriteResponseType::WriteChunksAccepted(_) => {
                    // Next message should be a ResourceInfo
                    let response = match stream.next().await {
                        Some(Ok(response)) => response,
                        Some(Err(e)) => {
                            return Err(log_http_error(e.as_ref(), &resource_address));
                        },
                        None => {
                            error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_address, "Unexpected end of stream");
                            return Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR));
                        },
                    };

                    let Some(WriteResponseType::ResourceInfo(resource_info)) = response.write_response_type else {
                        error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_address, "Unexpected ResourceInfo in write response");
                        return Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR));
                    };

                    json_response(StatusCode::CREATED, &resource_info)
                },
                WriteResponseType::WriteRedirect(redirect) => json_response(
                    StatusCode::MULTIPLE_CHOICES,
                    &WriteRedirectResponse {
                        redirect: WriteRedirectProperties::from(redirect),
                    },
                ),
                WriteResponseType::MultipartUpload(multipart_upload) => json_response(
                    StatusCode::MULTIPLE_CHOICES,
                    &MultipartUploadResponse {
                        multipart: CreateMultipartUploadResponse::try_from(multipart_upload)?,
                    },
                ),
                WriteResponseType::ResourceInfo(_) => {
                    error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_address, "Unexpected ResourceInfo in write response");
                    Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR))
                },
            },
            None => {
                error_limited!(
                    code = %StatusCode::INTERNAL_SERVER_ERROR,
                    context = resource_address,
                    "Write response type is not present in the response"
                );
                Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR))
            },
        },
        Some(Err(e)) => Err(log_http_error(e.as_ref(), &resource_address)),
        None => {
            error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_address, "Write stream ended unexpectedly");
            Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR))
        },
    }
}

#[utoipa::path(
    delete,
    path = "/v1beta2/fileobject/{resource_address}",
    params(
        ("resource_address" = String, Path, description = "The address of the file object to delete"),
        ("query" = DeleteByAddressQueryParams, Query, description = "Query parameters for the delete request"),
    ),
    responses(
        (status = 204, description = "File object deleted successfully"),
        (status = 400, description = "Bad request."),
        (status = 412, description = "Precondition failed."),
    ),
    tag = "v1beta2",
)]
#[instrument(name = "rest::delete_by_address", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn delete_by_address<S: FileObjectTrait>(
    State(state): State<FileObject<S>>,
    Path(resource_address): Path<String>,
    Query(query): Query<DeleteByAddressQueryParams>,
    RequestParts(headers, extensions, _): RequestParts,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::delete_by_address").with_context(resource_address.as_str());
    let request = DeleteRequest {
        resource_address: resource_address.clone(),
        if_match_etag: query.if_match_etag,
    };
    state
        .file_object
        .delete(tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into())
        .await
        .map_err(|e| log_http_error(e.as_ref(), &resource_address))?;
    empty_response(StatusCode::NO_CONTENT)
}

#[utoipa::path(
    post,
    path = "/v1beta2/fileobject/{resource_address}/multipart/abort",
    request_body(content = AbortMultipartUploadRequestBody, content_type = "application/json"),
    params(
        ("resource_address" = String, Path, description = "The address of the file object to abort multipart upload"),
    ),
    responses(
        (status = 204, description = "Multipart upload aborted successfully")
    ),
    tag = "v1beta2",
)]
#[instrument(name = "rest::abort_multipart_upload", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn abort_multipart_upload<S: FileObjectTrait>(
    State(state): State<FileObject<S>>,
    Path(resource_address): Path<String>,
    JsonRequestParts(headers, extensions, payload): JsonRequestParts<AbortMultipartUploadRequestBody>,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::abort_multipart_upload").with_context(resource_address.as_str());
    let request = AbortMultipartUploadRequest {
        upload_id: payload.upload_id,
        destination_resource_address: resource_address.clone(),
    };
    state
        .file_object
        .abort_multipart_upload(
            tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into(),
        )
        .await
        .map_err(|e| log_http_error(e.as_ref(), &resource_address))?;
    empty_response(StatusCode::NO_CONTENT)
}

#[utoipa::path(
    post,
    path = "/v1beta2/fileobject/{resource_address}/multipart/complete",
    request_body(content = CompleteMultipartUploadRequestBody, content_type = "application/json"),
    params(
        ("resource_address" = String, Path, description = "The address of the file object to complete multipart upload"),
    ),
    responses(
        (status = 200, description = "Multipart upload completed successfully", body = ResourceInfo)
    ),
    tag = "v1beta2",
)]
#[instrument(name = "rest::complete_multipart_upload", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn complete_multipart_upload<S: FileObjectTrait>(
    State(state): State<FileObject<S>>,
    Path(resource_address): Path<String>,
    JsonRequestParts(headers, extensions, payload): JsonRequestParts<CompleteMultipartUploadRequestBody>,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::complete_multipart_upload").with_context(resource_address.as_str());
    let request = CompleteMultipartUploadRequest {
        upload_id: payload.upload_id,
        destination_resource_address: resource_address.clone(),
        parts: payload
            .parts
            .into_iter()
            .map(|p| CompletedUploadPart {
                part_number: p.part_number,
                headers: p
                    .additional_headers
                    .into_iter()
                    .map(|h| Header {
                        name: h.name,
                        value: h.value,
                    })
                    .collect(),
            })
            .collect(),
    };
    let result = state
        .file_object
        .complete_multipart_upload(
            tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into(),
        )
        .await
        .map_err(|e| log_http_error(e.as_ref(), &resource_address))?;

    match result.resource_info {
        Some(resource_info) => json_response(StatusCode::OK, &resource_info),
        None => {
            error_limited!(
                code = %StatusCode::INTERNAL_SERVER_ERROR,
                context = resource_address,
                "ResourceInfo is not present in the complete multipart upload response"
            );
            Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR))
        },
    }
}

#[utoipa::path(
    post,
    path = "/v1beta2/fileobject/{resource_address}/multipart/prepare",
    request_body(content = PrepareMultipartUploadRequestBody, content_type = "application/json"),
    params(
        ("resource_address" = String, Path, description = "The address of the file object to prepare multipart upload"),
    ),
    responses(
        (status = 200, description = "Multipart upload prepared successfully", body = UploadPartResponse)
    ),
    tag = "v1beta2",
)]
#[instrument(name = "rest::prepare_multipart_upload", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn prepare_multipart_upload<S: FileObjectTrait>(
    State(state): State<FileObject<S>>,
    Path(resource_address): Path<String>,
    JsonRequestParts(headers, extensions, payload): JsonRequestParts<PrepareMultipartUploadRequestBody>,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::prepare_multipart_upload").with_context(resource_address.as_str());
    let request = UploadPartRequest {
        upload_id: payload.upload_id,
        destination_resource_address: resource_address.clone(),
        part_number: payload.part_number,
        part_count: payload.part_count,
    };
    let result = state
        .file_object
        .upload_part(tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into())
        .await
        .map_err(|e| log_http_error(e.as_ref(), &resource_address))?;

    json_response(StatusCode::OK, &UploadPartResponse::from(result))
}

#[utoipa::path(
    post,
    path = "/v1beta2/fileobject/{resource_address}/redirect/complete",
    request_body(content = CompleteRedirectUploadRequestBody, content_type = "application/json"),
    params(
        ("resource_address" = String, Path, description = "The address of the file object to complete upload"),
    ),
    responses(
        (status = 200, description = "Upload completed successfully", body = ResourceInfo)
    ),
    tag = "v1beta2",
)]
#[instrument(name = "rest::complete_redirect_upload", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn complete_redirect_upload<S: FileObjectTrait>(
    State(state): State<FileObject<S>>,
    Path(resource_address): Path<String>,
    JsonRequestParts(headers, extensions, payload): JsonRequestParts<CompleteRedirectUploadRequestBody>,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::complete_redirect_upload").with_context(resource_address.as_str());
    let request = CompleteRedirectUploadRequest {
        destination_resource_address: resource_address.clone(),
        additional_headers: payload
            .additional_headers
            .into_iter()
            .map(|h| Header {
                name: h.name,
                value: h.value,
            })
            .collect(),
    };
    let result = state
        .file_object
        .complete_redirect_upload(
            tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into(),
        )
        .await
        .map_err(|e| log_http_error(e.as_ref(), &resource_address))?;

    match result.resource_info {
        Some(resource_info) => json_response(StatusCode::OK, &resource_info),
        None => {
            error_limited!(
                code = %StatusCode::INTERNAL_SERVER_ERROR,
                context = resource_address,
                "ResourceInfo is not present in the complete multipart upload response"
            );
            Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR))
        },
    }
}

#[utoipa::path(
    get,
    path = "/v1beta2/fileobject/{resource_address}/upload-options",
    params(
        ("resource_address" = String, Path, description = "The address of the file object to fetch upload options"),
    ),
    responses(
        (status = 200, description = "Upload options fetched successfully", body = FetchWriteTypeInfoResponse),
    ),
    tag = "v1beta2",
)]
#[instrument(name = "rest::fetch_write_type_info", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn fetch_write_type_info<S: FileObjectTrait>(
    State(state): State<FileObject<S>>,
    Path(resource_address): Path<String>,
    RequestParts(headers, extensions, _): RequestParts,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::fetch_write_type_info").with_context(resource_address.as_str());
    let request = FetchWriteTypeInfoRequest {
        destination_resource_address: resource_address.clone(),
    };
    let result = state
        .file_object
        .fetch_write_type_info(
            tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into(),
        )
        .await
        .map_err(|e| log_http_error(e.as_ref(), &resource_address))?;

    let write_type_info = FetchWriteTypeInfoResponse::from(result);
    json_response(StatusCode::OK, &write_type_info)
}

#[utoipa::path(
    get,
    path = "/v1beta2/fileobject/{resource_address}/enumerate",
    params(
        ("resource_address" = String, Path, description = "The address of the file object to enumerate"),
        ("query" = EnumerateQueryParams, Query, description = "Query parameters for the enumerate request"),
    ),
    responses(
        (status = 200, description = "Data objects enumerated successfully", body = EnumerateResponse),
    ),
    tag = "v1beta2",
)]
#[instrument(name = "rest::enumerate", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn enumerate<S: FileObjectTrait>(
    State(state): State<FileObject<S>>,
    Path(resource_address): Path<String>,
    Query(query): Query<EnumerateQueryParams>,
    RequestParts(headers, extensions, _): RequestParts,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::enumerate").with_context(resource_address.as_str());
    let request = EnumerateRequest {
        resource_address: resource_address.clone(),
    };
    let mut stream = state
        .file_object
        .enumerate(
            tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into(),
            StreamingOptions::Paginated(Pagination {
                continuation_handle: query.continuation_handle,
                max_page_size: query.max_page_size,
            }),
        )
        .await
        .map_err(|e| log_http_error(e.as_ref(), &resource_address))?;

    let Some(response) = stream.next().await else {
        error_limited!(
            code = %StatusCode::INTERNAL_SERVER_ERROR,
            context = resource_address,
            "Failed to receive data from ListStat stream"
        );
        return Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR));
    };
    match response {
        Ok(response) => {
            let enum_response = EnumerateResponse {
                items: response.response.items,
                next_continuation_handle: response.continue_token,
            };
            json_response(StatusCode::OK, &enum_response)
        },
        Err(e) => Err(log_http_error(e.as_ref(), &resource_address)),
    }
}

#[utoipa::path(
    post,
    path = "/v1beta2/fileobject/{resource_address}/copy",
    params(
        ("resource_address" = String, Path, description = "The address of the file object to copy from"),
        ("query" = TransferQueryParams, Query, description = "Conditions of the copy"),
    ),
    request_body = CopyRequestBody,
    responses(
        (status = 201, description = "Copy request successful", body = CopyResponse),
        (status = 400, description = "Bad request."),
        (status = 409, description = "Conflict."),
        (status = 412, description = "Precondition failed."),
    ),
    tag = "v1beta2"
)]
#[instrument(name = "rest::copy", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn copy<S: FileObjectTrait>(
    State(state): State<FileObject<S>>,
    Path(resource_address): Path<String>,
    Query(query): Query<TransferQueryParams>,
    JsonRequestParts(headers, extensions, payload): JsonRequestParts<CopyRequestBody>,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::copy").with_context(resource_address.as_str());
    let context = format!("{} -> {}", resource_address, payload.destination_resource_address);
    let request = CopyRequest {
        source_resource_address: resource_address,
        destination_precondition: destination_precondition(query.if_match_destination_etag, query.fail_if_exists)?
            .map(CopyDestinationPrecondition::from),
        destination_resource_address: payload.destination_resource_address,
        if_match_source_etag: query.if_match_source_etag,
    };
    let result = state
        .file_object
        .copy(tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into())
        .await
        .map_err(|e| log_http_error(e.as_ref(), &context))?;

    json_response(StatusCode::CREATED, &result)
}

#[utoipa::path(
    post,
    operation_id = "move",
    path = "/v1beta2/fileobject/{resource_address}/move",
    params(
        ("resource_address" = String, Path, description = "The address of the file object to move"),
        ("query" = TransferQueryParams, Query, description = "Conditions of the move"),
    ),
    request_body = MoveRequestBody,
    responses(
        (status = 201, description = "Move request successful", body = MoveResponse),
        (status = 400, description = "Bad request."),
        (status = 409, description = "Conflict."),
        (status = 412, description = "Precondition failed."),
    ),
    tag = "v1beta2"
)]
#[instrument(name = "rest::move_object", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn move_object<S: FileObjectTrait>(
    State(state): State<FileObject<S>>,
    Path(resource_address): Path<String>,
    Query(query): Query<TransferQueryParams>,
    JsonRequestParts(headers, extensions, payload): JsonRequestParts<MoveRequestBody>,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::move_object").with_context(resource_address.as_str());
    let context = format!("{} -> {}", resource_address, payload.destination_resource_address);
    let request = MoveRequest {
        source_resource_address: resource_address,
        destination_precondition: destination_precondition(query.if_match_destination_etag, query.fail_if_exists)?
            .map(MoveDestinationPrecondition::from),
        destination_resource_address: payload.destination_resource_address,
        if_match_source_etag: query.if_match_source_etag,
    };
    let result = state
        .file_object
        .move_object(tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into())
        .await
        .map_err(|e| log_http_error(e.as_ref(), &context))?;

    json_response(StatusCode::CREATED, &result)
}

#[derive(OpenApi)]
#[openapi(
    paths(
        stat_by_address,
        read,
        write_by_address,
        delete_by_address,
        abort_multipart_upload,
        complete_multipart_upload,
        prepare_multipart_upload,
        complete_redirect_upload,
        fetch_write_type_info,
        enumerate,
        copy,
        move_object,
    ),
    components(schemas(
        ReadByAddressQueryParams,
        DeleteByAddressQueryParams,
        TransferQueryParams,
        Redirect,
        WriteByAddressQueryParams,
        ResourceInfo,
        WriteResponse,
                AbortMultipartUploadRequestBody,
        CompleteMultipartUploadRequestBody,
        PrepareMultipartUploadRequestBody,
        UploadPartResponse,
        FetchWriteTypeInfoResponse,
        EnumerateQueryParams,
        EnumerateResponse,
        CopyRequestBody,
        CopyResponse,
        MoveRequestBody,
        MoveResponse,
    ),),
    tags(
        (name = "v1beta2", description = "File Object API")
    )
)]
pub struct ApiDoc;

#[cfg(test)]
mod tests {
    use std::sync::{Arc, Mutex};

    use axum::body::Body;
    use http::{header::CONTENT_TYPE, Method, Request as HttpRequest};
    use tower::ServiceExt;

    use super::*;
    use crate::traits::{
        error::{Result as StorageResult, UnimplementedError},
        fileobject::v1beta2::{
            AbortMultipartUploadResponse, CompleteMultipartUploadResponse, CompleteRedirectUploadResponse, CopyRequest,
            DeleteResponse, EnumerateResponseWithContinueToken, FetchWriteTypeInfoResponse, MoveRequest, ReadResponse,
            StatResponse, UploadPartResponse as UploadPartGrpcResponse, WriteResponse as WriteGrpcResponse,
        },
        BoxFuture, BoxStream, Bytes, Request,
    };

    /// Caller context a REST middleware attaches to the axum request.
    #[derive(Clone)]
    struct CallerContext;

    /// Records each method that received the caller's [`CallerContext`], then fails the call:
    /// only the hand-over of the extensions matters here.
    #[derive(Clone, Default)]
    struct RecordingFileObject {
        seen: Arc<Mutex<Vec<&'static str>>>,
        /// Every request message received, as `{method} {message:?}`.
        requests: Arc<Mutex<Vec<String>>>,
    }

    impl RecordingFileObject {
        fn record<T: std::fmt::Debug, R>(&self, request: &Request<T>, method: &'static str) -> StorageResult<R> {
            if request.extensions().get::<CallerContext>().is_some() {
                self.seen.lock().unwrap().push(method);
            }
            self.requests
                .lock()
                .unwrap()
                .push(format!("{method} {:?}", request.get_ref()));
            Err(Box::new(UnimplementedError::new()))
        }
    }

    #[async_trait::async_trait]
    impl FileObjectTrait for RecordingFileObject {
        fn inner(&self) -> Option<&dyn FileObjectTrait> {
            None
        }

        async fn stat(&self, request: Request<StatRequest>) -> StorageResult<StatResponse> {
            self.record(&request, "stat")
        }

        async fn read(&self, request: Request<ReadRequest>) -> StorageResult<BoxStream<ReadResponse>> {
            self.record(&request, "read")
        }

        async fn write(
            &self,
            request: Request<WriteParameters>,
            _data_future: BoxFuture<Bytes>,
        ) -> StorageResult<BoxStream<WriteGrpcResponse>> {
            self.record(&request, "write")
        }

        async fn delete(&self, request: Request<DeleteRequest>) -> StorageResult<DeleteResponse> {
            self.record(&request, "delete")
        }

        async fn abort_multipart_upload(
            &self,
            request: Request<AbortMultipartUploadRequest>,
        ) -> StorageResult<AbortMultipartUploadResponse> {
            self.record(&request, "abort_multipart_upload")
        }

        async fn complete_multipart_upload(
            &self,
            request: Request<CompleteMultipartUploadRequest>,
        ) -> StorageResult<CompleteMultipartUploadResponse> {
            self.record(&request, "complete_multipart_upload")
        }

        async fn upload_part(&self, request: Request<UploadPartRequest>) -> StorageResult<UploadPartGrpcResponse> {
            self.record(&request, "upload_part")
        }

        async fn complete_redirect_upload(
            &self,
            request: Request<CompleteRedirectUploadRequest>,
        ) -> StorageResult<CompleteRedirectUploadResponse> {
            self.record(&request, "complete_redirect_upload")
        }

        async fn fetch_write_type_info(
            &self,
            request: Request<FetchWriteTypeInfoRequest>,
        ) -> StorageResult<FetchWriteTypeInfoResponse> {
            self.record(&request, "fetch_write_type_info")
        }

        async fn enumerate(
            &self,
            request: Request<EnumerateRequest>,
            _streaming: StreamingOptions,
        ) -> StorageResult<BoxStream<EnumerateResponseWithContinueToken>> {
            self.record(&request, "enumerate")
        }

        async fn copy(&self, request: Request<CopyRequest>) -> StorageResult<CopyResponse> {
            self.record(&request, "copy")
        }

        async fn move_object(&self, request: Request<MoveRequest>) -> StorageResult<MoveResponse> {
            self.record(&request, "move_object")
        }
    }

    /// The published spec must name the routes the router serves: a documented path that is not
    /// served 404s for clients generated from the spec.
    #[tokio::test]
    async fn every_documented_operation_is_served() {
        // Tells an unrouted request apart from a handler error, which can carry any status.
        let unrouted = || async { http::StatusCode::IM_A_TEAPOT };
        let router = FileObject::new(RecordingFileObject::default())
            .service()
            .fallback(unrouted)
            .method_not_allowed_fallback(unrouted);
        let doc = ApiDoc::openapi();
        let mut documented = 0;
        for (path, item) in &doc.paths.paths {
            let uri = path.replace("{resource_address}", "s3%3A%2F%2Fbucket%2Fobject");
            for (method, operation) in [
                (Method::HEAD, &item.head),
                (Method::GET, &item.get),
                (Method::PUT, &item.put),
                (Method::POST, &item.post),
                (Method::DELETE, &item.delete),
            ] {
                if operation.is_none() {
                    continue;
                }
                documented += 1;
                let request = HttpRequest::builder()
                    .method(method.clone())
                    .uri(&uri)
                    .body(Body::empty())
                    .unwrap();
                let status = router.clone().oneshot(request).await.unwrap().status();
                assert_ne!(
                    status,
                    http::StatusCode::IM_A_TEAPOT,
                    "{method} {path} is documented but not served"
                );
            }
        }
        // One per handler: two operations documented under the same path and method would collapse into one.
        assert_eq!(documented, 12);
    }

    #[tokio::test]
    async fn every_rest_handler_forwards_request_extensions() {
        let backend = RecordingFileObject::default();
        let seen = backend.seen.clone();
        let router = FileObject::new(backend).service();

        let object = "/v1beta2/fileobject/s3%3A%2F%2Fbucket%2Fobject";
        let json = |body: &str| Some(body.to_string());
        let calls: [(Method, String, Option<String>); 12] = [
            (Method::HEAD, object.to_string(), None),
            (Method::GET, object.to_string(), None),
            (Method::PUT, format!("{object}?data_object_size=0"), None),
            (Method::DELETE, object.to_string(), None),
            (
                Method::POST,
                format!("{object}/multipart/abort"),
                json(r#"{"upload_id":"u"}"#),
            ),
            (
                Method::POST,
                format!("{object}/multipart/complete"),
                json(r#"{"upload_id":"u","parts":[]}"#),
            ),
            (
                Method::POST,
                format!("{object}/multipart/prepare"),
                json(r#"{"upload_id":"u","part_number":1}"#),
            ),
            (
                Method::POST,
                format!("{object}/redirect/complete"),
                json(r#"{"additional_headers":[]}"#),
            ),
            (
                Method::POST,
                format!("{object}/copy"),
                json(r#"{"destination_resource_address":"s3://bucket/copy"}"#),
            ),
            (
                Method::POST,
                format!("{object}/move"),
                json(r#"{"destination_resource_address":"s3://bucket/moved"}"#),
            ),
            (
                Method::GET,
                "/v1beta2/fileobject/s3%3A%2F%2Fbucket%2Fobject/enumerate".to_string(),
                None,
            ),
            (
                Method::GET,
                "/v1beta2/fileobject/s3%3A%2F%2Fbucket%2Fobject/upload-options".to_string(),
                None,
            ),
        ];

        for (method, uri, body) in calls {
            let mut request = HttpRequest::builder().method(method).uri(&uri);
            if body.is_some() {
                request = request.header(CONTENT_TYPE, "application/json");
            }
            let mut request = request.body(body.map_or_else(Body::empty, Body::from)).unwrap();
            request.extensions_mut().insert(CallerContext);
            router.clone().oneshot(request).await.unwrap();
        }

        let mut seen = seen.lock().unwrap().clone();
        seen.sort_unstable();
        assert_eq!(
            seen,
            [
                "abort_multipart_upload",
                "complete_multipart_upload",
                "complete_redirect_upload",
                "copy",
                "delete",
                "enumerate",
                "fetch_write_type_info",
                "move_object",
                "read",
                "stat",
                "upload_part",
                "write",
            ]
        );
    }

    /// The conditions are query parameters, taken verbatim: the etag keeps its quotes, an empty
    /// value reaches the service (which answers 400), and the If-Match header is not read.
    #[tokio::test]
    async fn conditions_are_read_from_the_query() {
        let backend = RecordingFileObject::default();
        let requests = backend.requests.clone();
        let router = FileObject::new(backend).service();
        let object = "/v1beta2/fileobject/s3%3A%2F%2Fbucket%2Fobject";
        let etag = "%22e1%22";
        let calls = [
            (Method::GET, format!("{object}?if_match_etag={etag}"), None),
            (Method::DELETE, format!("{object}?if_match_etag="), None),
            (
                Method::PUT,
                format!("{object}?data_object_size=0&if_match_etag={etag}"),
                None,
            ),
            (
                Method::POST,
                format!("{object}/copy?if_match_source_etag={etag}&if_match_destination_etag={etag}"),
                Some(r#"{"destination_resource_address":"s3://bucket/copy"}"#),
            ),
            (
                Method::POST,
                format!("{object}/move?fail_if_exists=true"),
                Some(r#"{"destination_resource_address":"s3://bucket/moved"}"#),
            ),
        ];
        for (method, uri, body) in calls {
            let mut request = HttpRequest::builder()
                .method(method)
                .uri(&uri)
                .header(http::header::IF_MATCH, "\"ignored\"");
            if body.is_some() {
                request = request.header(CONTENT_TYPE, "application/json");
            }
            let request = request.body(body.map_or_else(Body::empty, Body::from)).unwrap();
            router.clone().oneshot(request).await.unwrap();
        }

        let requests = requests.lock().unwrap().clone();
        assert_eq!(requests.len(), 5, "{requests:#?}");
        assert!(requests[0].starts_with("read ") && requests[0].contains(r#"if_match_etag: Some("\"e1\"")"#));
        assert!(requests[1].starts_with("delete ") && requests[1].contains(r#"if_match_etag: Some("")"#));
        assert!(requests[2].starts_with("write ") && requests[2].contains(r#"if_match_etag: Some("\"e1\"")"#));
        assert!(requests[3].starts_with("copy "));
        assert!(requests[3].contains(r#"if_match_source_etag: Some("\"e1\"")"#));
        assert!(requests[3].contains(r#"IfMatchDestinationEtag("\"e1\"")"#));
        assert!(requests[4].starts_with("move_object ") && requests[4].contains("FailIfExists(true)"));
        assert!(
            requests.iter().all(|request| !request.contains("ignored")),
            "{requests:#?}"
        );
    }

    /// if_match_destination_etag and fail_if_exists=true together are rejected before the service.
    #[tokio::test]
    async fn destination_etag_with_fail_if_exists_is_bad_request() {
        let backend = RecordingFileObject::default();
        let requests = backend.requests.clone();
        let router = FileObject::new(backend).service();
        let request = HttpRequest::builder()
            .method(Method::POST)
            .uri("/v1beta2/fileobject/s3%3A%2F%2Fbucket%2Fobject/copy?if_match_destination_etag=%22e1%22&fail_if_exists=true")
            .header(CONTENT_TYPE, "application/json")
            .body(Body::from(r#"{"destination_resource_address":"s3://bucket/copy"}"#))
            .unwrap();
        let response = router.oneshot(request).await.unwrap();
        assert_eq!(response.status(), http::StatusCode::BAD_REQUEST);
        assert!(requests.lock().unwrap().is_empty());
    }
}
