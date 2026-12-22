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
use crate::traits::MetadataMap;
use utoipa::OpenApi;

// Local imports
use super::super::super::REQUEST_ID;
use super::super::utils::collect_body_streamed_future;
use super::types::*;
use super::utils::*;
use crate::api_services::fileobject::canonicalize_identity;
use crate::api_services::fileobject::v1beta::FileObject;
use crate::api_services::rest_utils::{empty_response, json_response};
use crate::traits::{
    fileobject::v1beta::{
        read_from_address_response, read_response, write_response::WriteResponseType, AbortMultipartUploadRequest,
        CompleteMultipartUploadRequest, CompleteRedirectUploadRequest, CompletedUploadPart, DeleteRequest,
        EnumerateRequest, FetchWriteTypeInfoRequest, Header, ReadFromAddressRequest, ReadRequest, Redirect,
        ResourceIdentity, ResourceInfo, StatRequest, UploadPartRequest, UploadPreference, WriteParameters,
    },
    Pagination, StreamingOptions,
};
use crate::{ingress::rest::ToRestService, traits::fileobject::v1beta::FileObject as FileObjectTrait};

impl<L> ToRestService for FileObject<L>
where
    L: FileObjectTrait,
{
    fn service(&self) -> axum::Router {
        axum::Router::new()
            .route(
                "/v1beta/fileobject/by-address/{resource_address}",
                head(stat_by_address)
                    .get(read_by_address)
                    .put(write_by_address)
                    .delete(delete_by_address),
            )
            .route(
                "/v1beta/fileobject/by-address/{resource_address}/multipart/abort",
                post(abort_multipart_upload),
            )
            .route(
                "/v1beta/fileobject/by-address/{resource_address}/multipart/complete",
                post(complete_multipart_upload),
            )
            .route(
                "/v1beta/fileobject/by-address/{resource_address}/multipart/prepare",
                post(prepare_multipart_upload),
            )
            .route(
                "/v1beta/fileobject/by-address/{resource_address}/redirect/complete",
                post(complete_redirect_upload),
            )
            .route(
                "/v1beta/fileobject/by-identity/{resource_identity}",
                get(read_by_identity),
            )
            .route("/v1beta/fileobject/data-objects/{resource_address}", get(enumerate))
            .route(
                "/v1beta/fileobject/upload-options/by-address/{resource_address}",
                get(fetch_write_type_info),
            )
            .with_state(self.clone())
    }

    fn openapi(&self) -> Option<crate::ingress::rest::OpenAPI> {
        Some(crate::ingress::rest::OpenAPI::new(
            "fileobject/v1beta",
            "/v1beta/fileobject/openapi.json",
            true,
            ApiDoc::openapi(),
        ))
    }
}

#[utoipa::path(
    head,
    path = "/v1beta/fileobject/by-address/{resource_address}",
    params(
        ("resource_address" = String, Path, description = "The address of the file object to stat"),
    ),
    responses(
        (status = 204, description = "File object stat successful",
            headers(
                ("x-nvidia-omniverse-storage-metadata" = String, description = "Metadata of the file object encoded in JSON"),
                ("x-nvidia-omniverse-storage-resource-identity" = String, description = "Resource identity of the file object"),
            ),
        )
    ),
    tag = "v1beta",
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
    path = "/v1beta/fileobject/by-address/{resource_address}",
    params(
        ("resource_address" = String, Path, description = "The address of the file object to read"),
        ("query" = ReadByAddressQueryParams, Query, description = "Query parameters for the read request"),
    ),
    responses(
        (status = 200, description = "File object read successful, data in body",
            headers(
                ("x-nvidia-omniverse-storage-metadata" = String, description = "Metadata of the file object encoded in JSON"),
                ("x-nvidia-omniverse-storage-resource-identity" = String, description = "Resource identity of the file object"),
            ),
        ),
        (status = 300, description = "Redirect to an HTTP server via pre-signed URL, returns redirection information as JSON data.",
            headers(
                ("x-nvidia-omniverse-storage-metadata" = String, description = "Metadata of the file object encoded in JSON"),
                ("x-nvidia-omniverse-storage-resource-identity" = String, description = "Resource identity of the file object"),
            ),
            body = Redirect,
        ),
    ),
    tag = "v1beta",
)]
#[instrument(name = "rest::read_by_address", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn read_by_address<S: FileObjectTrait>(
    State(state): State<FileObject<S>>,
    Path(resource_address): Path<String>,
    Query(query): Query<ReadByAddressQueryParams>,
    RequestParts(headers, extensions, _): RequestParts,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::read_by_address").with_context(resource_address.as_str());
    let request = ReadFromAddressRequest {
        resource_address: resource_address.clone(),
        download_preference: query.download_preference.map(|d| d.into()),
    };
    let mut stream = state
        .file_object
        .read_from_address(tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into())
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
    let Some(read_from_address_response::ReplyType::ResourceInfo(resource_info)) = response.reply_type else {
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
            Some(read_from_address_response::ReplyType::ResourceInfo(_)) => {
                error_limited!(
                    code = %StatusCode::INTERNAL_SERVER_ERROR,
                    context = resource_address,
                    "Second message from Storage Service stream is a ResourceInfo"
                );
                Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR))
            },
            // A chunk indicates the data is being streamed back to the client
            Some(read_from_address_response::ReplyType::Chunk(_)) => {
                let builder = AxumResponse::builder();
                let context_stream = resource_address.clone();
                Ok(add_headers_from_resource_info(resource_info, builder)?
                    .header("Content-Type", "application/octet-stream")
                    // Map the stream to return the bytes from the chunk
                    .body(Body::from_stream(peek.map(move |r| match r {
                        Ok(r) => match r.reply_type {
                            Some(read_from_address_response::ReplyType::Chunk(chunk)) => Ok(chunk.chunk),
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
            Some(read_from_address_response::ReplyType::Redirect(redirect)) => {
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
    path = "/v1beta/fileobject/by-address/{resource_address}",
    params(
        ("resource_address" = String, Path, description = "The address of the file object to write"),
        ("query" = WriteByAddressQueryParams, Query, description = "Query parameters for the write request"),
    ),
    responses(
        (status = 201, description = "File object write successful", body = ResourceInfo),
        (status = 300, description = "Either a redirect to a different upload location or multipart request properties.", body = WriteResponse),
        (status = 400, description = "Invalid request: fail_if_exists combined with previous_version, or other validation error."),
        (status = 409, description = "Resource already exists at the destination (fail_if_exists=true)."),
        (status = 501, description = "The backend does not support fail_if_exists for write."),
    ),
    tag = "v1beta",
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
        previous_version: query.previous_version.map(|v| ResourceIdentity { encoded_identity: v }),
        fail_if_exists: query.fail_if_exists,
        data_object_size: query.data_object_size,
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
    path = "/v1beta/fileobject/by-address/{resource_address}",
    params(
        ("resource_address" = String, Path, description = "The address of the file object to delete"),
        ("query" = DeleteByAddressQueryParams, Query, description = "Query parameters for the delete request"),
    ),
    responses(
        (status = 204, description = "File object deleted successfully"),
    ),
    tag = "v1beta",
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
        previous_version: query.previous_version.map(|v| ResourceIdentity { encoded_identity: v }),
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
    path = "/v1beta/fileobject/by-address/{resource_address}/multipart/abort",
    request_body(content = AbortMultipartUploadRequestBody, content_type = "application/json"),
    params(
        ("resource_address" = String, Path, description = "The address of the file object to abort multipart upload"),
    ),
    responses(
        (status = 204, description = "Multipart upload aborted successfully")
    ),
    tag = "v1beta",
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
    path = "/v1beta/fileobject/by-address/{resource_address}/multipart/complete",
    request_body(content = CompleteMultipartUploadRequestBody, content_type = "application/json"),
    params(
        ("resource_address" = String, Path, description = "The address of the file object to complete multipart upload"),
    ),
    responses(
        (status = 200, description = "Multipart upload completed successfully", body = ResourceInfo)
    ),
    tag = "v1beta",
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
    path = "/v1beta/fileobject/by-address/{resource_address}/multipart/prepare",
    request_body(content = PrepareMultipartUploadRequestBody, content_type = "application/json"),
    params(
        ("resource_address" = String, Path, description = "The address of the file object to prepare multipart upload"),
    ),
    responses(
        (status = 200, description = "Multipart upload prepared successfully", body = UploadPartResponse)
    ),
    tag = "v1beta",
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
    path = "/v1beta/fileobject/by-address/{resource_address}/multipart/complete",
    request_body(content = CompleteRedirectUploadRequestBody, content_type = "application/json"),
    params(
        ("resource_address" = String, Path, description = "The address of the file object to complete upload"),
    ),
    responses(
        (status = 200, description = "Upload completed successfully", body = ResourceInfo)
    ),
    tag = "v1beta",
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
    path = "/v1beta/fileobject/by-identity/{resource_identity}",
    params(
        ("resource_identity" = String, Path, description = "The identity of the file object to read"),
        ("query" = ReadByIdentityQueryParams, Query, description = "Query parameters for the read request"),
    ),
    responses(
        (status = 200, description = "File object read successful, data in body",
            headers(
                ("x-nvidia-omniverse-storage-metadata" = String, description = "Metadata of the file object encoded in JSON"),
                ("x-nvidia-omniverse-storage-resource-identity" = String, description = "Resource identity of the file object"),
            ),
        ),
        (status = 300, description = "Redirect to an HTTP server via pre-signed URL, returns redirection information as JSON data.",
            headers(
                ("x-nvidia-omniverse-storage-metadata" = String, description = "Metadata of the file object encoded in JSON"),
                ("x-nvidia-omniverse-storage-resource-identity" = String, description = "Resource identity of the file object"),
            ),
            body = Redirect,
        ),
    ),
    tag = "v1beta",
)]
#[instrument(name = "rest::read_by_identity", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn read_by_identity<S: FileObjectTrait>(
    State(state): State<FileObject<S>>,
    Path(resource_identity): Path<String>,
    Query(query): Query<ReadByIdentityQueryParams>,
    RequestParts(headers, extensions, _): RequestParts,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::read_by_identity").with_context(resource_identity.as_str());
    let request = ReadRequest {
        resource_identity: Some(ResourceIdentity {
            encoded_identity: resource_identity.clone(),
        }),
        download_preference: query.download_preference.map(|d| d.into()),
    };
    let mut stream = state
        .file_object
        .read(tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into())
        .await
        .map_err(|e| log_http_error(e.as_ref(), &resource_identity))?;

    // The first message should be a ResourceInfo
    let response = match stream.next().await {
        Some(Ok(response)) => response,
        Some(Err(e)) => {
            return Err(log_http_error(e.as_ref(), &resource_identity));
        },
        None => {
            error_limited!(
                code = %StatusCode::INTERNAL_SERVER_ERROR,
                context = resource_identity,
                "Failed to receive data from Storage Service stream"
            );
            return Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR));
        },
    };
    let Some(read_response::ReplyType::Metadata(metadata)) = response.reply_type else {
        error_limited!(
            code = %StatusCode::INTERNAL_SERVER_ERROR,
            context = resource_identity,
            "First message from Storage Service stream is not Metadata"
        );
        return Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR));
    };
    let response_identity =
        canonicalize_identity(&resource_identity).map_err(|e| log_http_error(&e, &resource_identity))?;

    // Create a peekable stream to look at the next message without consuming it
    let mut peek = stream.peekable();
    match std::pin::Pin::new(&mut peek).peek().await {
        Some(Ok(response)) => match &response.reply_type {
            Some(read_response::ReplyType::Metadata(_)) => {
                error_limited!(
                    code = %StatusCode::INTERNAL_SERVER_ERROR,
                    context = resource_identity,
                    "Second message from Storage Service stream is a Metadata"
                );
                Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR))
            },
            // A chunk indicates the data is being streamed back to the client
            Some(read_response::ReplyType::Chunk(_)) => {
                let builder = AxumResponse::builder();
                let context_stream = resource_identity.clone();
                Ok(add_headers(
                    metadata,
                    ResourceIdentity {
                        encoded_identity: response_identity.clone(),
                    },
                    builder,
                )?
                .header("Content-Type", "application/octet-stream")
                // Map the stream to return the bytes from the chunk
                .body(Body::from_stream(peek.map(move |r| match r {
                    Ok(r) => match r.reply_type {
                        Some(read_response::ReplyType::Chunk(chunk)) => Ok(chunk.chunk),
                        _ => {
                                                            error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = context_stream, "Unexpected error");
                            Err(Box::new(InternalError {
                                message: "Unexpected error".to_string(),
                            }) as axum::BoxError)
                        },
                    },
                                            Err(e) => {
                            log_http_error(e.as_ref(), &context_stream);
                            Err(e as axum::BoxError)
                        },
                })))
                .map_err(|e| {
                    error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_identity, error = %e);
                    ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR)
                })?)
            },
            // Otherwise it's a redirect
            Some(read_response::ReplyType::Redirect(redirect)) => {
                let builder = AxumResponse::builder();
                Ok(add_headers_from_resource_info(
                    ResourceInfo {
                        metadata: Some(metadata),
                        resource_identity: Some(ResourceIdentity {
                            encoded_identity: response_identity.clone(),
                        }),
                    },
                    builder,
                )?
                .status(StatusCode::MULTIPLE_CHOICES)
                .header("Content-Type", "application/json")
                .body(Body::from(serde_json::to_string(&redirect).map_err(|e| {
                    error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_identity, error = %e);
                    ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR)
                })?))
                .map_err(|e| {
                    error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_identity, error = %e);
                    ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR)
                })?)
            },
            None => {
                error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_identity, "Storage Service stream ended unexpectedly");
                Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR))
            },
        },
        Some(Err(e)) => Err(ProblemDetails::from_error(e.as_ref())),
        None => {
            // If the object is empty, no chunks will be returned, but it's still a valid response
            if let Some(data_object_size) = metadata.data_object_size {
                if data_object_size == 0 {
                    let builder = AxumResponse::builder();
                    return add_headers_from_resource_info(
                        ResourceInfo {
                            metadata: Some(metadata),
                            resource_identity: Some(ResourceIdentity {
                                encoded_identity: response_identity.clone(),
                            }),
                        },
                        builder,
                    )?
                    .status(StatusCode::OK)
                    .body(Body::empty())
                    .map_err(|e| {
                        error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_identity, error = %e);
                        ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR)
                    });
                }
            }

            error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_identity, "Storage Service stream ended unexpectedly");
            Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR))
        },
    }
}

#[utoipa::path(
    get,
    path = "/v1beta/upload-options/by-address/{resource_address}",
    params(
        ("resource_address" = String, Path, description = "The address of the file object to fetch upload options"),
    ),
    responses(
        (status = 200, description = "Upload options fetched successfully", body = FetchWriteTypeInfoResponse),
    ),
    tag = "v1beta",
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
    path = "/v1beta/fileobject/data-objects/{resource_address}",
    params(
        ("resource_address" = String, Path, description = "The address of the file object to enumerate"),
        ("query" = EnumerateQueryParams, Query, description = "Query parameters for the enumerate request"),
    ),
    responses(
        (status = 200, description = "Data objects enumerated successfully", body = EnumerateResponse),
    ),
    tag = "v1beta",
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

#[derive(OpenApi)]
#[openapi(
    paths(
        stat_by_address,
        read_by_address,
        write_by_address,
        delete_by_address,
        abort_multipart_upload,
        complete_multipart_upload,
        prepare_multipart_upload,
        complete_redirect_upload,
        read_by_identity,
        fetch_write_type_info,
        enumerate,
    ),
    components(schemas(
        ReadByAddressQueryParams,
        Redirect,
        WriteByAddressQueryParams,
        ResourceInfo,
        WriteResponse,
        DeleteByAddressQueryParams,
        AbortMultipartUploadRequestBody,
        CompleteMultipartUploadRequestBody,
        PrepareMultipartUploadRequestBody,
        UploadPartResponse,
        ReadByIdentityQueryParams,
        FetchWriteTypeInfoResponse,
        EnumerateQueryParams,
        EnumerateResponse,
    ),),
    tags(
        (name = "v1beta", description = "File Object API")
    )
)]
pub struct ApiDoc;
