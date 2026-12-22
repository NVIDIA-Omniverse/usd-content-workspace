// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use std::sync::atomic::Ordering;

use axum::{
    body::Body,
    extract::{Path, Query, State},
    response::Response as AxumResponse,
    routing::*,
};
use futures::StreamExt;
use http::StatusCode;
use serde::{Deserialize, Serialize};
use storage_core_util::{axum::RequestParts, error_limited, log_if_slow};
use tracing::instrument;

use crate::api_services::error::{log_http_error, ProblemDetails};
use utoipa::{OpenApi, ToSchema};

use crate::api_services::rest_utils::json_response;
use crate::{
    ingress::rest::ToRestService,
    traits::{
        self,
        filefolder::v1beta2::{
            CreateFolderRequest, DeleteFolderRequest, FolderAddress, GetFolderModeRequest, GetFolderModeResponse,
            ListRequest, ListStatRequest,
        },
        filefolder::v1beta2::{
            FileFolder as FileFolderTrait, ListResponseWithContinueToken, ListStatResponseWithContinueToken,
        },
        fileobject::v1beta2::Metadata,
        MetadataMap, Pagination, StreamingOptions,
    },
};

use super::super::super::REQUEST_ID;
use super::FileFolder;

impl<L> ToRestService for FileFolder<L>
where
    L: traits::filefolder::v1beta2::FileFolder,
{
    fn service(&self) -> axum::Router {
        // Every route is /<api>/{address}/<sub-operation>, with the address a single percent-encoded
        // path segment.
        Router::new()
            .route(
                "/v1beta2/filefolder/{folder_address}",
                put(create_folder).delete(delete_folder),
            )
            .route("/v1beta2/filefolder/{folder_address}/list", get(list))
            .route("/v1beta2/filefolder/{folder_address}/liststat", get(list_stat))
            .route("/v1beta2/filefolder/{folder_address}/folder-mode", get(get_folder_mode))
            .with_state(self.clone())
    }

    fn openapi(&self) -> Option<crate::ingress::rest::OpenAPI> {
        Some(crate::ingress::rest::OpenAPI::new(
            "filefolder/v1beta2",
            "/v1beta2/filefolder/openapi.json",
            false,
            ApiDoc::openapi(),
        ))
    }
}

#[utoipa::path(
    get,
    path = "/v1beta2/filefolder/{folder_address}/list",
    params(
        ("folder_address" = String, Path, description = "The address of the folder to list"),
        ("query" = ListQueryParams, Query, description = "Query parameters for the list request"),
    ),
    responses(
        (status = 200, description = "List request successful", body = ListResponse)
    ),
    tag = "v1beta2"
)]
#[instrument(name = "rest::list", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn list<S: FileFolderTrait>(
    State(state): State<FileFolder<S>>,
    Path(folder_address): Path<String>,
    Query(query): Query<ListQueryParams>,
    RequestParts(headers, extensions, _): RequestParts,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::list").with_context(folder_address.as_str());
    let request = ListRequest {
        folder: Some(FolderAddress {
            uri: folder_address.clone(),
        }),
    };

    let mut stream = state
        .file_folder
        .list(
            tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into(),
            traits::StreamingOptions::Paginated(Pagination {
                continuation_handle: query.continuation_handle,
                max_page_size: query.max_page_size,
            }),
        )
        .await
        .map_err(|e| log_http_error(e.as_ref(), &folder_address))?;

    let Some(response) = stream.next().await else {
        error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = folder_address, "Failed to receive data from List stream");
        return Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR));
    };
    match response {
        Ok(response) => json_response(StatusCode::OK, &ListResponse::from(response)),
        Err(e) => Err(log_http_error(e.as_ref(), &folder_address)),
    }
}

#[utoipa::path(
    get,
    path = "/v1beta2/filefolder/{folder_address}/liststat",
    params(
        ("folder_address" = String, Path, description = "The address of the folder to list"),
        ("query" = ListStatQueryParams, Query, description = "Query parameters for the list stat request"),
    ),
    responses(
        (status = 200, description = "List stat request successful", body = ListStatResponse)
    ),
    tag = "v1beta2"
)]
#[instrument(name = "rest::list_stat", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn list_stat<S: FileFolderTrait>(
    State(state): State<FileFolder<S>>,
    Path(folder_address): Path<String>,
    Query(query): Query<ListStatQueryParams>,
    RequestParts(headers, extensions, _): RequestParts,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::list_stat").with_context(folder_address.as_str());
    let request = ListStatRequest {
        folder: Some(FolderAddress {
            uri: folder_address.clone(),
        }),
    };

    let mut stream = state
        .file_folder
        .list_stat(
            tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into(),
            StreamingOptions::Paginated(Pagination {
                continuation_handle: query.continuation_handle,
                max_page_size: query.max_page_size,
            }),
        )
        .await
        .map_err(|e| log_http_error(e.as_ref(), &folder_address))?;

    let Some(response) = stream.next().await else {
        error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = folder_address, "Failed to receive data from ListStat stream");
        return Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR));
    };
    match response {
        Ok(response) => json_response(StatusCode::OK, &ListStatResponse::from(response)),
        Err(e) => Err(log_http_error(e.as_ref(), &folder_address)),
    }
}

#[utoipa::path(
    delete,
    path = "/v1beta2/filefolder/{folder_address}",
    params(("folder_address" = String, Path, description = "The address of the folder to delete")),
    responses(
        (status = 204, description = "Delete folder request successful")
    ),
    tag = "v1beta2"
)]
#[instrument(name = "rest::delete_folder", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn delete_folder<S: FileFolderTrait>(
    State(state): State<FileFolder<S>>,
    Path(folder_address): Path<String>,
    RequestParts(headers, extensions, _): RequestParts,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::delete_folder").with_context(folder_address.as_str());
    let request = DeleteFolderRequest {
        folder: Some(FolderAddress {
            uri: folder_address.clone(),
        }),
    };
    state
        .file_folder
        .delete_folder(tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into())
        .await
        .map_err(|e| log_http_error(e.as_ref(), &folder_address))?;

    AxumResponse::builder()
        .status(StatusCode::NO_CONTENT)
        .body(Body::empty())
        .map_err(|e| {
            error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = folder_address, error = %e);
            ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR)
        })
}

#[utoipa::path(
    put,
    path = "/v1beta2/filefolder/{folder_address}",
    params(("folder_address" = String, Path, description = "The address of the folder to create")),
    responses(
        (status = 204, description = "Create folder request successful"),
        (status = 400, description = "Bad request."),
        (status = 409, description = "Conflict.")
    ),
    tag = "v1beta2"
)]
#[instrument(name = "rest::create_folder", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn create_folder<S: FileFolderTrait>(
    State(state): State<FileFolder<S>>,
    Path(folder_address): Path<String>,
    RequestParts(headers, extensions, _): RequestParts,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::create_folder").with_context(folder_address.as_str());
    let request = CreateFolderRequest {
        folder: Some(FolderAddress {
            uri: folder_address.clone(),
        }),
    };
    state
        .file_folder
        .create_folder(tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into())
        .await
        .map_err(|e| {
            // The backends fail with PRECONDITION_FAILED when a file is at the folder address, which
            // the API reports as CONFLICT.
            let mut details = ProblemDetails::from_error(e.as_ref());
            if e.http_status() == StatusCode::PRECONDITION_FAILED {
                details.status = StatusCode::CONFLICT.as_u16();
                details.title = StatusCode::CONFLICT.canonical_reason().unwrap_or("Conflict");
            }
            error_limited!(code = details.status, context = folder_address, error = %e);
            details
        })?;

    AxumResponse::builder()
        .status(StatusCode::NO_CONTENT)
        .body(Body::empty())
        .map_err(|e| {
            error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = folder_address, error = %e);
            ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR)
        })
}

#[utoipa::path(
    get,
    path = "/v1beta2/filefolder/{folder_address}/folder-mode",
    params(("folder_address" = String, Path, description = "The address of the folder to get the mode of")),
    responses(
        (status = 200, description = "Get folder mode request successful", body = GetFolderModeResponse),
        (status = 400, description = "Bad request.")
    ),
    tag = "v1beta2"
)]
#[instrument(name = "rest::get_folder_mode", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn get_folder_mode<S: FileFolderTrait>(
    State(state): State<FileFolder<S>>,
    Path(folder_address): Path<String>,
    RequestParts(headers, extensions, _): RequestParts,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::get_folder_mode").with_context(folder_address.as_str());
    let request = GetFolderModeRequest {
        folder: Some(FolderAddress {
            uri: folder_address.clone(),
        }),
    };
    let result = state
        .file_folder
        .get_folder_mode(tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into())
        .await
        .map_err(|e| log_http_error(e.as_ref(), &folder_address))?;

    json_response(StatusCode::OK, &result)
}

#[derive(Debug, Serialize, Deserialize, ToSchema)]
pub struct ListQueryParams {
    continuation_handle: Option<String>,
    max_page_size: Option<u32>,
}

#[derive(Debug, Serialize, Deserialize, ToSchema)]
pub struct ListStatQueryParams {
    continuation_handle: Option<String>,
    max_page_size: Option<u32>,
}

// The ListItems definition is different between Rest and GRPC, so we need to manually create the Rest version
#[derive(Debug, Serialize, Deserialize, ToSchema)]
pub struct ListResponse {
    pub subfolder_addresses: Vec<String>,
    pub sub_resource_addresses: Vec<String>,
    pub next_continuation_handle: Option<String>,
}

impl From<ListResponseWithContinueToken> for ListResponse {
    fn from(response: ListResponseWithContinueToken) -> Self {
        Self {
            subfolder_addresses: response
                .response
                .subfolder_addresses
                .into_iter()
                .map(|f| f.uri)
                .collect(),
            sub_resource_addresses: response.response.sub_resource_addresses,
            next_continuation_handle: response.continue_token,
        }
    }
}

#[derive(Debug, Serialize, Deserialize, ToSchema)]
pub struct ListItem {
    /// The plain, unversioned address of the file object.
    pub resource_address: String,
    pub metadata: Option<Metadata>,
    /// ETag of the listed instance, the same strong, quoted value a Stat of the file reports.
    pub etag: String,
    /// Versioned address of the listed instance, where the backend has one.
    #[serde(default)]
    pub versioned_resource_address: Option<String>,
}

#[derive(Debug, Serialize, Deserialize, ToSchema)]
pub struct ListStatResponse {
    pub subfolder_addresses: Vec<String>,
    pub entries: Vec<ListItem>,
    pub next_continuation_handle: Option<String>,
}

impl From<ListStatResponseWithContinueToken> for ListStatResponse {
    fn from(response: ListStatResponseWithContinueToken) -> Self {
        Self {
            subfolder_addresses: response
                .response
                .subfolder_addresses
                .into_iter()
                .map(|f| f.uri)
                .collect(),
            entries: response
                .response
                .entries
                .into_iter()
                .map(|item| {
                    let (metadata, etag, versioned_resource_address) = match item.resource_info {
                        Some(info) => (info.metadata, info.etag, info.versioned_resource_address),
                        None => (None, String::new(), None),
                    };
                    ListItem {
                        resource_address: item.resource_address,
                        metadata,
                        etag,
                        versioned_resource_address,
                    }
                })
                .collect(),
            next_continuation_handle: response.continue_token,
        }
    }
}

#[derive(OpenApi)]
#[openapi(
    paths(create_folder, get_folder_mode, list, list_stat, delete_folder),
    components(schemas(ListQueryParams, ListStatQueryParams, ListResponse, ListStatResponse)),
    tags(
        (name = "filefolder", description = "Storage Service File Folder API")
    )
)]
pub struct ApiDoc;

#[cfg(test)]
mod tests {
    use std::sync::{Arc, Mutex};

    use axum::body::Body;
    use http::{Method, Request as HttpRequest};
    use tower::ServiceExt;

    use super::*;
    use crate::traits::{
        error::{Result as StorageResult, UnimplementedError},
        filefolder::v1beta2::{CreateFolderResponse, DeleteFolderResponse},
        BoxStream, Request,
    };

    /// Caller context a REST middleware attaches to the axum request.
    #[derive(Clone)]
    struct CallerContext;

    /// Records each method that received the caller's [`CallerContext`], then fails the call:
    /// only the hand-over of the extensions matters here.
    #[derive(Clone, Default)]
    struct RecordingFileFolder {
        seen: Arc<Mutex<Vec<&'static str>>>,
    }

    impl RecordingFileFolder {
        fn record<T, R>(&self, request: &Request<T>, method: &'static str) -> StorageResult<R> {
            if request.extensions().get::<CallerContext>().is_some() {
                self.seen.lock().unwrap().push(method);
            }
            Err(Box::new(UnimplementedError::new()))
        }
    }

    #[async_trait::async_trait]
    impl FileFolderTrait for RecordingFileFolder {
        fn inner(&self) -> Option<&dyn FileFolderTrait> {
            None
        }

        async fn list(
            &self,
            request: Request<ListRequest>,
            _streaming: StreamingOptions,
        ) -> StorageResult<BoxStream<ListResponseWithContinueToken>> {
            self.record(&request, "list")
        }

        async fn list_stat(
            &self,
            request: Request<ListStatRequest>,
            _streaming: StreamingOptions,
        ) -> StorageResult<BoxStream<ListStatResponseWithContinueToken>> {
            self.record(&request, "list_stat")
        }

        async fn delete_folder(&self, request: Request<DeleteFolderRequest>) -> StorageResult<DeleteFolderResponse> {
            self.record(&request, "delete_folder")
        }

        async fn create_folder(&self, request: Request<CreateFolderRequest>) -> StorageResult<CreateFolderResponse> {
            self.record(&request, "create_folder")
        }

        async fn get_folder_mode(
            &self,
            request: Request<GetFolderModeRequest>,
        ) -> StorageResult<GetFolderModeResponse> {
            self.record(&request, "get_folder_mode")
        }
    }

    #[tokio::test]
    async fn every_rest_handler_forwards_request_extensions() {
        let backend = RecordingFileFolder::default();
        let seen = backend.seen.clone();
        let router = FileFolder::new(backend).service();

        let calls = [
            (Method::GET, "/v1beta2/filefolder/s3%3A%2F%2Fbucket%2Ffolder%2F/list"),
            (Method::DELETE, "/v1beta2/filefolder/s3%3A%2F%2Fbucket%2Ffolder%2F"),
            (
                Method::GET,
                "/v1beta2/filefolder/s3%3A%2F%2Fbucket%2Ffolder%2F/liststat",
            ),
            (Method::PUT, "/v1beta2/filefolder/s3%3A%2F%2Fbucket%2Ffolder%2F"),
            (
                Method::GET,
                "/v1beta2/filefolder/s3%3A%2F%2Fbucket%2Ffolder%2F/folder-mode",
            ),
        ];

        for (method, uri) in calls {
            let mut request = HttpRequest::builder()
                .method(method)
                .uri(uri)
                .body(Body::empty())
                .unwrap();
            request.extensions_mut().insert(CallerContext);
            router.clone().oneshot(request).await.unwrap();
        }

        let mut seen = seen.lock().unwrap().clone();
        seen.sort_unstable();
        assert_eq!(
            seen,
            ["create_folder", "delete_folder", "get_folder_mode", "list", "list_stat"]
        );
    }
}
