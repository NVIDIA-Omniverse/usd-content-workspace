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

use futures::future::BoxFuture;
use snafu::IntoError;
use storage_core::layer::Layer;

use crate::{
    backend::metadata::{
        batch::{BatchRequestEntry, BatchResponse, BatchResponseEntry},
        canonicalization::error::Error,
        *,
    },
    common::request::RequestExt,
};

mod error;
pub mod location;

pub use error::CanonicalizationError;

pub struct UriCanonicalization;

// WARNING: the resource URIs this layer produces for the layers below it are not RFC 3986 compliant. Their paths and
// query values are percent-encoded with WHATWG-based sets, which leave characters such as `[`, `]`, `|` and `^`
// unencoded, to keep the keys stored by earlier releases. Layers below must not parse these values as RFC 3986 URIs.
// TODO: make the URI format consistent across layers, for example by moving the encoding into the metadata backend
// clients, so that every layer above them preserves the RFC 3986 format of request URIs.
impl<S> Layer<S> for UriCanonicalization {
    type Service = UriCanonicalizationService<S>;

    fn layer(&self, inner: S) -> Self::Service {
        UriCanonicalizationService { inner }
    }
}

pub struct UriCanonicalizationService<T> {
    inner: T,
}

impl<T> UriCanonicalizationService<T> {
    async fn canonicalize_batch_and_invoke<'a, ReqE, ResE, ResT, I>(
        &self,
        mut requests: Vec<ReqE>,
        invoke: I,
    ) -> Result<ResT>
    where
        ReqE: BatchRequestEntry,
        ResE: BatchResponseEntry,
        ResT: BatchResponse<ResponseEntry = ResE>,
        I: FnOnce(Vec<ReqE>) -> BoxFuture<'a, Result<ResT>> + 'a,
    {
        let mut errors = Vec::new();
        let mut response_map: Option<Vec<u32>> = None;
        let mut request_index = 0u32;
        requests.retain_mut(|request| {
            let retain = if let Err(error) = canonicalize_resource_location_inplace(request.resource_location_mut()) {
                errors.push(ResE::from_error_entry(request_index, create_batch_error_entry(&error)));
                false
            } else {
                true
            };

            if retain {
                if let Some(response_map) = response_map.as_mut() {
                    response_map.push(request_index);
                }
            } else {
                if response_map.is_none() {
                    response_map = Some((0..request_index).collect());
                }
            }

            request_index += 1;

            retain
        });

        if requests.is_empty() {
            return Ok(ResT::from_entries(errors));
        }

        let mut response = invoke(requests).await?;
        if let Some(response_map) = response_map {
            response.update_request_indexes(&response_map);
        }

        response.extend(errors);

        Ok(response)
    }
}

#[async_trait::async_trait]
impl<T: Metadata> Metadata for UriCanonicalizationService<T> {
    fn inner(&self) -> Option<&dyn Metadata> {
        None
    }

    async fn get_metadata_batch(&self, request: Request<GetMetadataBatchRequest>) -> Result<GetMetadataBatchResponse> {
        let (metadata, extensions, request) = request.into_parts();
        self.canonicalize_batch_and_invoke(request.requests, |requests| {
            self.inner.get_metadata_batch(Request::from_parts(
                metadata,
                extensions,
                GetMetadataBatchRequest { requests },
            ))
        })
        .await
    }

    async fn query_metadata(
        &self,
        mut request: Request<QueryMetadataRequest>,
        options: StreamingOptions,
    ) -> Result<BoxStream<QueryMetadataResponsePage>> {
        canonicalize_resource_location_inplace(&mut request.get_mut().resource_location)?;
        self.inner.query_metadata(request, options).await
    }

    async fn update_metadata_batch(
        &self,
        request: Request<UpdateMetadataBatchRequest>,
    ) -> Result<UpdateMetadataBatchResponse> {
        let (metadata, extensions, request) = request.into_parts();
        self.canonicalize_batch_and_invoke(request.requests, |requests| {
            self.inner.update_metadata_batch(Request::from_parts(
                metadata,
                extensions,
                UpdateMetadataBatchRequest { requests },
            ))
        })
        .await
    }

    async fn delete_metadata_batch(
        &self,
        request: Request<DeleteMetadataBatchRequest>,
    ) -> Result<DeleteMetadataBatchResponse> {
        let (metadata, extensions, request) = request.into_parts();
        self.canonicalize_batch_and_invoke(request.requests, |requests| {
            self.inner.delete_metadata_batch(Request::from_parts(
                metadata,
                extensions,
                DeleteMetadataBatchRequest { requests },
            ))
        })
        .await
    }
}

#[track_caller]
fn canonicalize_resource_location_inplace(location: &mut ResourceLocation) -> Result<(), Error> {
    *location =
        location::canonicalize(location).map_err(|source| error::error::ResourceUriInvalid.into_error(source))?;

    Ok(())
}

fn create_batch_error_entry(error: &Error) -> BatchErrorEntry {
    BatchErrorEntry {
        code: batch_error_entry::Code::InvalidArgument as i32,
        message: error.to_string(),
    }
}
