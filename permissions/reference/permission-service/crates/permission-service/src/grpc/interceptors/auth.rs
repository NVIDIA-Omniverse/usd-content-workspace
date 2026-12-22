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

use crate::state::AppState;
use permission_auth::access_token::{extract_access_token, AccessTokenError};
use permission_auth::AuthError;
use permission_core::Principal;
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use tonic::metadata::{AsciiMetadataValue, MetadataMap};
use tonic::{Request, Status};
use tonic_async_interceptor::AsyncInterceptor;

#[derive(Clone)]
pub struct AuthInterceptor {
    state: AppState,
}

impl AuthInterceptor {
    pub fn new(state: AppState) -> Self {
        Self { state }
    }

    pub fn authenticate(
        &self,
        mut request: Request<()>,
    ) -> impl Future<Output = Result<Request<()>, Status>> + Send + 'static {
        let state = self.state.clone();

        async move {
            if !state.config.auth.enabled {
                request.extensions_mut().insert(Arc::new(Principal {
                    id: String::new(),
                    info: None,
                }));
                return Ok(request);
            }

            let token = access_token(
                request.metadata(),
                state.config.auth.cookies.enabled_names(),
            )?;

            match permission_auth::verify_user_token(
                token,
                &state.config.auth,
                &state.client,
                &state.auth_cache,
            )
            .await
            {
                Ok(principal) => {
                    request.extensions_mut().insert(principal);
                    Ok(request)
                }
                Err(err) => match err {
                    AuthError::Forbidden() => {
                        tracing::debug!("Failed to verify user token: {}", err);
                        Err(Status::permission_denied("Forbidden"))
                    }
                    AuthError::Unauthorized() => {
                        tracing::debug!("Failed to verify user token: {}", err);
                        Err(Status::unauthenticated("Unauthorized"))
                    }
                    AuthError::NetworkError(_) => {
                        tracing::error!("Failed to verify user token: {}", err);
                        Err(Status::unavailable(UNAVAILABLE_RESPONSE_BODY))
                    }
                    _ => {
                        tracing::error!("Failed to verify user token: {}", err);
                        Err(Status::unauthenticated("Unauthorized"))
                    }
                },
            }
        }
    }
}

/// Canonical message returned when the identity provider cannot verify the
/// token. The detailed cause is logged only, so callers never learn how the
/// identity provider failed.
const UNAVAILABLE_RESPONSE_BODY: &str = "Service Unavailable";

fn access_token<'a>(metadata: &'a MetadataMap, cookie_names: &[String]) -> Result<&'a str, Status> {
    extract_access_token(
        metadata
            .get("authorization")
            .map(AsciiMetadataValue::as_bytes),
        metadata
            .get_all("cookie")
            .iter()
            .map(AsciiMetadataValue::as_bytes),
        cookie_names,
    )
    .map_err(|err| match err {
        AccessTokenError::Missing => {
            tracing::debug!("No authorization header");
            Status::unauthenticated("No authorization header")
        }
        AccessTokenError::InvalidAuthorizationHeader => {
            tracing::debug!("Invalid authorization header format");
            Status::unauthenticated("Invalid authorization header format")
        }
        AccessTokenError::NotBearer => {
            tracing::warn!("{}", err);
            Status::unauthenticated(err.to_string())
        }
    })
}

impl AsyncInterceptor for AuthInterceptor {
    type Future = Pin<Box<dyn Future<Output = Result<Request<()>, Status>> + Send + 'static>>;

    fn call(&mut self, request: Request<()>) -> Self::Future {
        let fut = self.authenticate(request);
        Box::pin(fut)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tonic::Code;

    #[test]
    fn bearer_metadata_is_used() {
        let metadata = metadata(&[("authorization", b"Bearer header-token")]);

        let token = access_token(&metadata, &cookie_names());

        assert_eq!(token.unwrap(), "header-token");
    }

    fn metadata(entries: &[(&'static str, &[u8])]) -> MetadataMap {
        let mut metadata = MetadataMap::new();
        for (key, value) in entries {
            metadata.append(*key, AsciiMetadataValue::try_from(*value).unwrap());
        }
        metadata
    }

    fn cookie_names() -> Vec<String> {
        vec!["primary".to_string(), "fallback".to_string()]
    }

    #[test]
    fn bearer_metadata_is_preferred_over_cookie() {
        let metadata = metadata(&[
            ("authorization", b"Bearer header-token"),
            ("cookie", b"primary=cookie-token"),
        ]);

        let token = access_token(&metadata, &cookie_names());

        assert_eq!(token.unwrap(), "header-token");
    }

    #[test]
    fn cookie_metadata_is_used_without_authorization() {
        let metadata = metadata(&[("cookie", b"theme=dark; primary=cookie-token")]);

        let token = access_token(&metadata, &cookie_names());

        assert_eq!(token.unwrap(), "cookie-token");
    }

    #[test]
    fn every_cookie_metadata_entry_is_read() {
        let metadata = metadata(&[("cookie", b"fallback=second"), ("cookie", b"primary=first")]);

        let token = access_token(&metadata, &cookie_names());

        assert_eq!(token.unwrap(), "first");
    }

    #[test]
    fn cookie_metadata_is_ignored_without_configured_names() {
        let metadata = metadata(&[("cookie", b"primary=cookie-token")]);

        let status = access_token(&metadata, &[]).unwrap_err();

        assert_eq!(status.code(), Code::Unauthenticated);
        assert_eq!(status.message(), "No authorization header");
    }

    #[test]
    fn non_bearer_authorization_is_rejected_even_with_cookie() {
        let metadata = metadata(&[
            ("authorization", b"Basic dXNlcjpwYXNz"),
            ("cookie", b"primary=cookie-token"),
        ]);

        let status = access_token(&metadata, &cookie_names()).unwrap_err();

        assert_eq!(status.code(), Code::Unauthenticated);
        assert_eq!(
            status.message(),
            "Authorization header is not in Bearer format"
        );
    }

    #[test]
    fn unreadable_authorization_is_rejected_even_with_cookie() {
        let metadata = metadata(&[
            ("authorization", b"Bearer t\xf6ken"),
            ("cookie", b"primary=cookie-token"),
        ]);

        let status = access_token(&metadata, &cookie_names()).unwrap_err();

        assert_eq!(status.code(), Code::Unauthenticated);
        assert_eq!(status.message(), "Invalid authorization header format");
    }
}
