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

use std::sync::Arc;

use axum::{
    extract::{MatchedPath, OriginalUri},
    http::Method,
    middleware::Next,
    response::Response,
};

use super::{
    operations::Operation,
    utils::{create_context, CompletionGuard},
};
use crate::{
    access_log::types::{AccessLogEmitter, Transport},
    config::AccessLogConfig,
};

pub async fn rest(
    config: Arc<AccessLogConfig>,
    emitter: AccessLogEmitter,
    mut request: axum::extract::Request,
    next: Next,
) -> Response {
    let request_path = request
        .extensions()
        .get::<OriginalUri>()
        .map_or(request.uri(), |uri| &uri.0)
        .path();
    let route = request
        .extensions()
        .get::<MatchedPath>()
        .map_or(request_path, MatchedPath::as_str);
    let context = create_context(
        &config,
        Transport::Rest,
        format!("{} {route}", request.method()),
        get_operation(request.method(), route),
        request.headers(),
        emitter,
    );
    request.extensions_mut().insert(context.clone());

    let mut guard = CompletionGuard::new(context.clone(), 499);
    let response = next.run(request).await;
    context.finish(u32::from(response.status().as_u16()));
    guard.context = None;

    response
}

fn get_operation(method: &Method, route: &str) -> Option<Operation> {
    Some(match (method, route) {
        (&Method::POST, "/v1alpha/fileobject/by-address/{resource_address}/multipart/abort")
        | (&Method::POST, "/v1beta/fileobject/by-address/{resource_address}/multipart/abort")
        | (&Method::POST, "/v1beta2/fileobject/{resource_address}/multipart/abort") => {
            Operation::FileObjectAbortMultipartUpload
        },
        (&Method::GET, "/v1alpha/capabilities/services") | (&Method::GET, "/v1beta/capabilities/services") => {
            Operation::CapabilitiesListServices
        },
        (&Method::POST, "/v1alpha/fileobject/by-address/{resource_address}/multipart/complete")
        | (&Method::POST, "/v1beta/fileobject/by-address/{resource_address}/multipart/complete")
        | (&Method::POST, "/v1beta2/fileobject/{resource_address}/multipart/complete") => {
            Operation::FileObjectCompleteMultipartUpload
        },
        (&Method::POST, "/v1alpha/fileobject/by-address/{resource_address}/redirect/complete")
        | (&Method::POST, "/v1beta/fileobject/by-address/{resource_address}/redirect/complete")
        | (&Method::POST, "/v1beta2/fileobject/{resource_address}/redirect/complete") => {
            Operation::FileObjectCompleteRedirectUpload
        },
        (&Method::POST, "/v1alpha/fileobject/by-identity/{resource_identity}/copy")
        | (&Method::POST, "/v1beta2/fileobject/{resource_address}/copy") => Operation::FileObjectCopy,
        (&Method::PUT, "/v1alpha/filefolder/{folder_address}")
        | (&Method::PUT, "/v1beta2/filefolder/{folder_address}") => Operation::FileFolderCreateFolder,
        (&Method::DELETE, "/v1alpha/fileobject/by-address/{resource_address}")
        | (&Method::DELETE, "/v1beta/fileobject/by-address/{resource_address}")
        | (&Method::DELETE, "/v1beta2/fileobject/{resource_address}") => Operation::FileObjectDelete,
        (&Method::DELETE, "/v1alpha/filefolder/list/{folder_address}")
        | (&Method::DELETE, "/v1beta/filefolder/list/{folder_address}")
        | (&Method::DELETE, "/v1beta2/filefolder/{folder_address}") => Operation::FileFolderDeleteFolder,
        (&Method::DELETE, "/v1alpha/metadata/{uri}/{key}") => Operation::MetadataDeleteMetadata,
        (&Method::DELETE, "/v1alpha/metadata")
        | (&Method::DELETE, "/v1beta/metadata")
        | (&Method::DELETE, "/v1beta2/metadata") => Operation::MetadataDeleteMetadataBatch,
        (&Method::GET, "/v2alpha/services") => Operation::DiscoveryListServices,
        (&Method::GET, "/v1alpha/fileobject/data-objects/{resource_address}")
        | (&Method::GET, "/v1beta/fileobject/data-objects/{resource_address}")
        | (&Method::GET, "/v1beta2/fileobject/{resource_address}/enumerate") => Operation::FileObjectEnumerate,
        (&Method::GET, "/v1alpha/versioning/{resource_address}/versions")
        | (&Method::GET, "/v1beta/versioning/{resource_address}/versions")
        | (&Method::GET, "/v1beta2/versioning/{resource_address}/versions") => Operation::VersioningEnumerateVersions,
        (&Method::GET, "/v1alpha/fileobject/upload-options/by-address/{resource_address}")
        | (&Method::GET, "/v1beta/fileobject/upload-options/by-address/{resource_address}")
        | (&Method::GET, "/v1beta2/fileobject/{resource_address}/upload-options") => {
            Operation::FileObjectFetchWriteTypeInfo
        },
        (&Method::GET, "/v1alpha/filefolder/get-folder-mode/{folder_address}")
        | (&Method::GET, "/v1beta2/filefolder/{folder_address}/folder-mode") => Operation::FileFolderGetFolderMode,
        (&Method::POST, "/v1alpha/metadata/{uri}") => Operation::MetadataGetMetadata,
        (&Method::POST, "/v1alpha/metadata/get")
        | (&Method::POST, "/v1beta/metadata")
        | (&Method::POST, "/v1beta2/metadata") => Operation::MetadataGetMetadataBatch,
        (&Method::GET, "/v1alpha/fileobject/native-metadata-support/{resource_address}") => {
            Operation::FileObjectGetNativeMetadataSupport
        },
        (&Method::GET, "/v1alpha/fileobject/optimistic-locking-support/{resource_address}") => {
            Operation::FileObjectGetOptimisticLockingSupport
        },
        (&Method::GET, "/v1alpha/fileobject/is-read-only/{resource_address}") => Operation::FileObjectIsReadOnly,
        (&Method::GET, "/v1alpha/versioning/is-versioned/{resource_address}") => Operation::VersioningIsVersioned,
        (&Method::GET, "/v1alpha/filefolder/list/{folder_address}")
        | (&Method::GET, "/v1beta/filefolder/list/{folder_address}")
        | (&Method::GET, "/v1beta2/filefolder/{folder_address}/list") => Operation::FileFolderList,
        (&Method::GET, "/v1alpha/capabilities/routes") => Operation::CapabilitiesListRoutes,
        (&Method::GET, "/v1alpha/filefolder/liststat/{folder_address}")
        | (&Method::GET, "/v1beta/filefolder/liststat/{folder_address}")
        | (&Method::GET, "/v1beta2/filefolder/{folder_address}/liststat") => Operation::FileFolderListStat,
        (&Method::GET, "/v1alpha/capabilities/top-level-addresses")
        | (&Method::GET, "/v1beta/capabilities/top-level-addresses") => Operation::CapabilitiesListTopLevelAddresses,
        (&Method::POST, "/v1alpha/fileobject/by-address/{resource_address}/move")
        | (&Method::POST, "/v1beta2/fileobject/{resource_address}/move") => Operation::FileObjectMove,
        (&Method::POST, "/v1alpha/metadata/query")
        | (&Method::POST, "/v1beta/metadata/query")
        | (&Method::POST, "/v1beta2/metadata/query") => Operation::MetadataQueryMetadata,
        (&Method::GET, "/v1alpha/fileobject/by-identity/{resource_identity}")
        | (&Method::GET, "/v1beta/fileobject/by-identity/{resource_identity}")
        | (&Method::GET, "/v1beta2/fileobject/{resource_address}") => Operation::FileObjectRead,
        (&Method::GET, "/v1alpha/fileobject/by-address/{resource_address}")
        | (&Method::GET, "/v1beta/fileobject/by-address/{resource_address}") => Operation::FileObjectReadFromAddress,
        (&Method::HEAD, "/v1alpha/fileobject/by-address/{resource_address}")
        | (&Method::HEAD, "/v1beta/fileobject/by-address/{resource_address}")
        | (&Method::HEAD, "/v1beta2/fileobject/{resource_address}") => Operation::FileObjectStat,
        (&Method::PUT, "/v1alpha/metadata/{uri}/{key}") => Operation::MetadataUpdateMetadata,
        (&Method::POST, "/v1alpha/metadata")
        | (&Method::PUT, "/v1beta/metadata")
        | (&Method::PUT, "/v1beta2/metadata") => Operation::MetadataUpdateMetadataBatch,
        (&Method::POST, "/v1alpha/fileobject/by-address/{resource_address}/multipart/prepare")
        | (&Method::POST, "/v1beta/fileobject/by-address/{resource_address}/multipart/prepare")
        | (&Method::POST, "/v1beta2/fileobject/{resource_address}/multipart/prepare") => {
            Operation::FileObjectUploadPart
        },
        (&Method::PUT, "/v1alpha/fileobject/by-address/{resource_address}")
        | (&Method::PUT, "/v1beta/fileobject/by-address/{resource_address}")
        | (&Method::PUT, "/v1beta2/fileobject/{resource_address}") => Operation::FileObjectWrite,
        _ => return None,
    })
}
