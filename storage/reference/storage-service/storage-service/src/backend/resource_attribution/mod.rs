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

//! Records who created and who last modified a resource, and when, as extended metadata.
//!
//! The layer is stacked only when enabled. When a resource is created or overwritten through
//! `write`, the multipart and redirect upload completions, `copy`, `move` or `create_folder`, it:
//!
//! - sets `created_timestamp` (seconds since the Unix epoch, default namespace) once, so later
//!   writes keep the original creation time;
//! - sets `created_by` (`system` namespace) together with `created_timestamp`, so resources that
//!   existed before the layer, such as migrated ones, are not given the creator of a later write;
//! - sets `modified_timestamp` (`system` namespace) on every such call, and `modified_by` (`system`
//!   namespace) to the caller, or removes it when the caller is unknown, so it never names someone
//!   who did not make the latest change.
//!
//! The user ids come from the request header configured by `user_id_header`, which a trusted proxy
//! sets. Deleting a resource, or moving it away, removes these entries from its address. Recording
//! and cleanup are best-effort: a metadata failure never fails the storage call the client just made.

use serde::Deserialize;
use storage_core::layer::Layer;
use storage_core::traits::Request;

use crate::backend::metadata::any::AnyMetadata;
use crate::backend::resource_attribution::attribution::Attribution;
use crate::common::forward_headers::RequestHeaderName;

mod attribution;
mod filefolder;
mod fileobject;

/// The metadata namespace of the entries the service maintains itself.
pub const SYSTEM_NAMESPACE: &str = "system";

/// The header the Envoy auth extension sets to the authenticated user id.
const DEFAULT_USER_ID_HEADER: RequestHeaderName = RequestHeaderName::from_static("user-id");

/// `[resource_attribution]` configuration section.
#[derive(Clone, Debug, Deserialize)]
#[serde(default)]
pub struct Config {
    pub enabled: bool,
    /// The request header that carries the authenticated user id.
    pub user_id_header: RequestHeaderName,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            enabled: false,
            user_id_header: DEFAULT_USER_ID_HEADER,
        }
    }
}

pub struct ResourceAttributionLayer {
    metadata: AnyMetadata,
    user_id_header: RequestHeaderName,
}

impl ResourceAttributionLayer {
    pub fn new(metadata: AnyMetadata, user_id_header: RequestHeaderName) -> Self {
        Self {
            metadata,
            user_id_header,
        }
    }
}

impl<S> Layer<S> for ResourceAttributionLayer {
    type Service = ResourceAttributionService<S>;

    fn layer(&self, inner: S) -> Self::Service {
        ResourceAttributionService {
            inner,
            metadata: self.metadata.clone(),
            user_id_header: self.user_id_header.clone(),
        }
    }
}

#[derive(Clone)]
pub struct ResourceAttributionService<S> {
    inner: S,
    metadata: AnyMetadata,
    user_id_header: RequestHeaderName,
}

impl<S> ResourceAttributionService<S> {
    fn get_attribution<T>(&self, request: &Request<T>) -> Attribution {
        request
            .metadata()
            .as_ref()
            .get(self.user_id_header.as_header_name())
            .and_then(|value| value.to_str().ok())
            .filter(|value| !value.is_empty())
            .map_or(Attribution::Unknown, |user_id| Attribution::User(user_id.to_owned()))
    }
}
