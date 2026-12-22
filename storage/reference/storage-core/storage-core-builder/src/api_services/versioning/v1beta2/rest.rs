// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use std::sync::atomic::Ordering;

use axum::{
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
use utoipa::{IntoParams, OpenApi, ToSchema};

use crate::{
    api_services::rest_utils::json_response,
    ingress::rest::ToRestService,
    traits::{
        versioning::v1beta2::{
            EnumerateVersionsRequest, EnumerateVersionsResponseWithContinueToken, VersionInfo,
            Versioning as VersioningTrait,
        },
        MetadataMap, Pagination, StreamingOptions,
    },
};

use super::super::super::REQUEST_ID;
use super::Versioning;

impl<L> ToRestService for Versioning<L>
where
    L: VersioningTrait,
{
    fn service(&self) -> axum::Router {
        axum::Router::new()
            .route(
                "/v1beta2/versioning/{resource_address}/versions",
                get(enumerate_versions),
            )
            .with_state(self.clone())
    }

    fn openapi(&self) -> Option<crate::ingress::rest::OpenAPI> {
        Some(crate::ingress::rest::OpenAPI::new(
            "versioning/v1beta2",
            "/v1beta2/versioning/openapi.json",
            false,
            ApiDoc::openapi(),
        ))
    }
}

#[utoipa::path(
    get,
    path = "/v1beta2/versioning/{resource_address}/versions",
    params(
        ("resource_address" = String, Path, description = "The address of the object to enumerate versions of"),
        ("query" = EnumerateVersionsQueryParams, Query, description = "Query parameters for the enumerate versions request"),
    ),
    responses(
        (status = 200, description = "Enumerate versions request successful", body = EnumerateVersionsResponse)
    ),
    tag = "v1beta2"
)]
#[instrument(name = "rest::enumerate_versions", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
async fn enumerate_versions<S: VersioningTrait>(
    State(state): State<Versioning<S>>,
    Path(folder_address): Path<String>,
    Query(query): Query<EnumerateVersionsQueryParams>,
    RequestParts(headers, extensions, _): RequestParts,
) -> Result<AxumResponse, ProblemDetails> {
    let _slow = log_if_slow!(guard: "rest::enumerate_versions").with_context(folder_address.as_str());
    let request = EnumerateVersionsRequest {
        resource_address: folder_address.clone(),
    };
    let (continuation_handle, version_id_token) =
        EnumerateVersionsResponse::split_continuation_tokens(query.continuation_handle);
    let mut stream = state
        .versioning
        .enumerate_versions(
            tonic::Request::from_parts(MetadataMap::from_headers(headers), extensions, request).into(),
            StreamingOptions::Paginated(Pagination {
                continuation_handle,
                max_page_size: query.max_page_size,
            }),
            version_id_token,
        )
        .await
        .map_err(|e| log_http_error(e.as_ref(), &folder_address))?;

    let Some(response) = stream.next().await else {
        error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = folder_address, "Failed to receive data from Enumerate stream");
        return Err(ProblemDetails::from(StatusCode::INTERNAL_SERVER_ERROR));
    };

    match response {
        Ok(response) => json_response(StatusCode::OK, &EnumerateVersionsResponse::from(response)),
        Err(e) => Err(log_http_error(e.as_ref(), &folder_address)),
    }
}

#[derive(Debug, Serialize, Deserialize, IntoParams, ToSchema)]
pub struct EnumerateVersionsQueryParams {
    continuation_handle: Option<String>,
    max_page_size: Option<u32>,
}

// The ListItems definition is different between Rest and GRPC, so we need to manually create the Rest version
#[derive(Debug, Serialize, Deserialize, ToSchema)]
pub struct EnumerateVersionsResponse {
    pub items: Vec<VersionInfo>,
    pub next_continuation_handle: Option<String>,
    pub versions_order: String,
}

impl EnumerateVersionsResponse {
    const COMBINED_TOKEN_SEPARATOR: &str = "-~SEPARATOR~-";

    pub fn combine_continuation_tokens(
        continue_token: Option<String>,
        version_id_token: Option<String>,
    ) -> Option<String> {
        if let Some(continue_token) = continue_token {
            if let Some(version_id_token) = version_id_token {
                Some(format!(
                    "{}{}{}",
                    continue_token,
                    Self::COMBINED_TOKEN_SEPARATOR,
                    version_id_token
                ))
            } else {
                Some(continue_token)
            }
        } else {
            None
        }
    }

    pub fn split_continuation_tokens(combined_token: Option<String>) -> (Option<String>, Option<String>) {
        if let Some(combined_token) = combined_token {
            if let Some(index) = combined_token.find(Self::COMBINED_TOKEN_SEPARATOR) {
                let continue_token = &combined_token[..index];
                let version_id_token = &combined_token[index + Self::COMBINED_TOKEN_SEPARATOR.len()..];
                (Some(continue_token.to_string()), Some(version_id_token.to_string()))
            } else {
                (Some(combined_token), None)
            }
        } else {
            (None, None)
        }
    }
}

impl From<EnumerateVersionsResponseWithContinueToken> for EnumerateVersionsResponse {
    fn from(response: EnumerateVersionsResponseWithContinueToken) -> Self {
        let continuation_handle =
            EnumerateVersionsResponse::combine_continuation_tokens(response.continue_token, response.version_id_token);
        Self {
            items: response.response.items,
            next_continuation_handle: continuation_handle,
            versions_order: match response.response.versions_order {
                1 => "newest_first".to_string(),
                2 => "oldest_first".to_string(),
                3 => "by_key".to_string(),
                _ => "unspecified".to_string(),
            },
        }
    }
}

#[derive(OpenApi)]
#[openapi(
    paths(enumerate_versions),
    components(schemas(EnumerateVersionsQueryParams, EnumerateVersionsResponse, VersionInfo)),
    tags(
        (name = "versioning", description = "Storage Service Versioning API")
    )
)]
pub struct ApiDoc;

#[cfg(test)]
mod tests {
    use std::sync::{Arc, Mutex};

    use axum::body::Body;
    use http::Request as HttpRequest;
    use tower::ServiceExt;

    use super::*;
    use crate::traits::{
        error::{Result as StorageResult, UnimplementedError},
        BoxStream, Request,
    };

    /// Caller context a REST middleware attaches to the axum request.
    #[derive(Clone)]
    struct CallerContext;

    /// Records each method that received the caller's [`CallerContext`], then fails the call:
    /// only the hand-over of the extensions matters here.
    #[derive(Clone, Default)]
    struct RecordingVersioning {
        seen: Arc<Mutex<Vec<&'static str>>>,
    }

    #[async_trait::async_trait]
    impl VersioningTrait for RecordingVersioning {
        fn inner(&self) -> Option<&dyn VersioningTrait> {
            None
        }

        async fn enumerate_versions(
            &self,
            request: Request<EnumerateVersionsRequest>,
            _streaming: StreamingOptions,
            _version_id_token: Option<String>,
        ) -> StorageResult<BoxStream<EnumerateVersionsResponseWithContinueToken>> {
            if request.extensions().get::<CallerContext>().is_some() {
                self.seen.lock().unwrap().push("enumerate_versions");
            }
            Err(Box::new(UnimplementedError::new()))
        }
    }

    #[tokio::test]
    async fn every_rest_handler_forwards_request_extensions() {
        let backend = RecordingVersioning::default();
        let seen = backend.seen.clone();
        let router = Versioning::new(backend).service();

        let mut request = HttpRequest::builder()
            .uri("/v1beta2/versioning/s3%3A%2F%2Fbucket%2Fobject/versions")
            .body(Body::empty())
            .unwrap();
        request.extensions_mut().insert(CallerContext);
        router.oneshot(request).await.unwrap();

        assert_eq!(*seen.lock().unwrap(), ["enumerate_versions"]);
    }
}
