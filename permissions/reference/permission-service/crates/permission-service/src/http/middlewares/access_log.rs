// SPDX-FileCopyrightText: Copyright 2026 NVIDIA CORPORATION & AFFILIATES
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

//! REST access-log middleware. Installed as the outermost global layer (after
//! routing, around the auth layer, the fallback, and the Swagger UI catch-all) so
//! it records every business access, including requests rejected before the
//! handler (`401`/`403`), unmatched routes (`404`), and method-not-allowed
//! (`405`). It installs the request-scoped collector (see [`crate::access_log`])
//! and emits exactly one set of access lines after the response is available,
//! using the real HTTP status. Handlers record `params` (and an optional success
//! `detail`) through the [`AccessLog`] handle; for failures that never reach a
//! handler the middleware captures the error body as the failure `detail`.
//! Infrastructure and discovery endpoints (`GET /health`, `GET /openapi.json`, and
//! the Swagger UI) are never logged.

use crate::access_log::operations::*;
pub use crate::access_log::AccessLog;
use crate::access_log::{emit_rest, resolve_header_extras, scoped, AccessLogState, AccessTarget};
use crate::state::AppState;
use axum::body::{to_bytes, Body};
use axum::extract::{MatchedPath, Request, State};
use axum::http::Method;
use axum::middleware::Next;
use axum::response::Response;

/// Upper bound on the error body buffered to populate the failure `detail`. Error
/// bodies are the small `ErrorString` payload (max 2048 chars).
const MAX_ERROR_BODY: usize = 8 * 1024;

/// Matched route templates that are never logged, keyed by the `MatchedPath`:
/// the health probe, the OpenAPI document, and the Swagger UI index served at the
/// root. Swagger static assets are served by the root catch-all (see
/// [`is_catch_all`]) and are skipped separately.
const SKIP_OPERATION_PATHS: [&str; 3] = ["/health", "/openapi.json", "/"];

/// The Swagger UI is mounted at the root and installs a wildcard catch-all
/// (`/{*rest}`) that matches every otherwise-unmatched path. A successful response
/// under it is a served UI asset (infra, not logged); an error response is an
/// unknown-route access attempt worth auditing.
fn is_catch_all(path: &str) -> bool {
    path.contains("{*")
}

/// Installs the per-request collector, runs the inner stack, then emits one set of
/// access lines with the real HTTP status. Matched routes log the templated
/// endpoint (`METHOD /template`) and its operation name; unmatched requests (and
/// the Swagger catch-all) log the raw `METHOD /path` and no operation.
pub async fn access_log_middleware(
    State(state): State<AppState>,
    mut request: Request,
    next: Next,
) -> Response {
    let config = state.access_log;
    request.extensions_mut().insert(AccessLog);

    let matched = request
        .extensions()
        .get::<MatchedPath>()
        .map(|path| path.as_str().to_string());

    let skipped = matched
        .as_deref()
        .is_some_and(|path| SKIP_OPERATION_PATHS.contains(&path));
    let operation = matched
        .as_deref()
        .and_then(|path| rest_operation(request.method(), path));
    if skipped || !config.logs(operation) {
        return next.run(request).await;
    }

    let catch_all = matched.as_deref().is_some_and(is_catch_all);
    let endpoint = match (&matched, operation) {
        (Some(path), Some(_)) => format!("{} {}", request.method(), path),
        _ => format!("{} {}", request.method(), request.uri().path()),
    };
    let target = AccessTarget {
        operation,
        endpoint,
    };
    let header_extras = resolve_header_extras(&config, |header| {
        request
            .headers()
            .get(header)
            .and_then(|value| value.to_str().ok())
            .map(str::to_string)
    });

    let state = AccessLogState::new(target, header_extras, config);
    scoped(state, async move {
        let response = next.run(request).await;
        let status = response.status().as_u16();
        if catch_all && status < 400 {
            return response;
        }
        let response = capture_error_detail(response).await;
        emit_rest(status);
        response
    })
    .await
}

pub(crate) fn rest_operation(method: &Method, template: &str) -> Option<&'static str> {
    let method = if method == Method::HEAD {
        Method::GET.as_str()
    } else {
        method.as_str()
    };
    let operation = match (method, template) {
        ("POST", "/v1beta/authorization/") => AUTHORIZATION,
        ("POST", "/v1beta/authorization/batch/") => AUTHORIZATION_BATCH,
        ("POST", "/v1beta/diagnostics/authorize/") => DIAGNOSTICS_AUTHORIZE,
        ("POST", "/v1beta/diagnostics/authorize/batch/") => DIAGNOSTICS_AUTHORIZE_BATCH,
        ("GET", "/v1beta/policies/") => LIST_POLICIES,
        ("GET", "/v1beta/policies/{id}") => GET_POLICY,
        ("PUT", "/v1beta/policies/") => PUT_POLICY,
        ("PUT", "/v1beta/policies/batch/") => PUT_POLICY_BATCH,
        ("DELETE", "/v1beta/policies/{id}") => DELETE_POLICY,
        ("GET", "/v1beta/services/") => LIST_SERVICES,
        ("GET", "/v1beta/services/{service}/") => GET_SERVICE,
        ("PUT", "/v1beta/services/{service}/") => PUT_SERVICE,
        ("DELETE", "/v1beta/services/{service}/") => DELETE_SERVICE,
        ("GET", "/v1beta/services/{service}/actions/") => LIST_SERVICE_ACTIONS,
        ("PUT", "/v1beta/services/{service}/actions/") => REPLACE_SERVICE_ACTIONS,
        ("PUT", "/v1beta/services/{service}/actions/{action}/") => PUT_SERVICE_ACTION,
        ("DELETE", "/v1beta/services/{service}/actions/{action}/") => DELETE_SERVICE_ACTION,
        ("GET", "/v1beta/services/{service}/resource-types/") => LIST_RESOURCE_TYPES,
        ("PUT", "/v1beta/services/{service}/resource-types/") => REPLACE_RESOURCE_TYPES,
        ("GET", "/v1beta/services/{service}/resource-types/{type}/") => GET_RESOURCE_TYPE,
        ("PUT", "/v1beta/services/{service}/resource-types/{type}/") => PUT_RESOURCE_TYPE,
        ("DELETE", "/v1beta/services/{service}/resource-types/{type}/") => DELETE_RESOURCE_TYPE,
        ("GET", "/v1beta/idp/keys/") => GET_IDP_KEYS,
        _ => return None,
    };
    Some(operation)
}

/// For error responses that carry no handler-recorded failure, buffers the
/// (bounded) response body and records it as the whole-call failure `detail` so
/// pre-handler rejections still carry a reason. The body is rebuilt unchanged.
async fn capture_error_detail(response: Response) -> Response {
    if !(response.status().is_client_error() || response.status().is_server_error()) {
        return response;
    }

    let (parts, body) = response.into_parts();
    let Ok(bytes) = to_bytes(body, MAX_ERROR_BODY).await else {
        return Response::from_parts(parts, Body::empty());
    };

    let message = std::str::from_utf8(&bytes)
        .unwrap_or_default()
        .trim()
        .trim_matches('"');
    if !message.is_empty() {
        AccessLog.record_failure(message);
    }

    Response::from_parts(parts, Body::from(bytes))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    const OPENAPI_METHODS: [&str; 8] = [
        "get", "put", "post", "delete", "head", "patch", "options", "trace",
    ];

    #[test]
    fn every_business_route_maps_to_its_openapi_operation_id() {
        let (_, api) = crate::http::routes();
        let doc = serde_json::to_value(api).unwrap();
        let mut checked = 0;
        let mut reported = std::collections::BTreeSet::new();
        for (path, item) in doc["paths"].as_object().unwrap() {
            if SKIP_OPERATION_PATHS.contains(&path.as_str()) {
                continue;
            }
            for (method, spec) in item.as_object().unwrap() {
                if !OPENAPI_METHODS.contains(&method.as_str()) {
                    continue;
                }
                let method = Method::from_bytes(method.to_ascii_uppercase().as_bytes()).unwrap();
                let operation = rest_operation(&method, path);
                assert!(operation.is_some(), "{method} {path} has no operation");
                if let Some(operation_id) = spec.get("operationId").and_then(Value::as_str) {
                    assert_eq!(operation, Some(operation_id), "{method} {path}");
                }
                reported.extend(operation);
                checked += 1;
            }
        }
        assert!(checked > 0);
        let known: std::collections::BTreeSet<_> = ALL.iter().copied().collect();
        assert_eq!(
            reported, known,
            "operations::ALL must list exactly the operations of the business routes"
        );
    }

    #[test]
    fn head_resolves_like_get() {
        assert_eq!(
            rest_operation(&Method::HEAD, "/v1beta/policies/"),
            Some(LIST_POLICIES)
        );
    }

    #[test]
    fn unknown_route_has_no_operation() {
        assert_eq!(rest_operation(&Method::GET, "/v1beta/unknown/"), None);
        assert_eq!(rest_operation(&Method::POST, "/v1beta/policies/"), None);
    }
}
