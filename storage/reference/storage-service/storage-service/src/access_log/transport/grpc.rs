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

use std::{
    pin::Pin,
    sync::Arc,
    task::{Context, Poll},
};

use bytes::{Buf, Bytes};
use futures::future::BoxFuture;
use http::{HeaderMap, HeaderName, Request};
use http_body::{Body, Frame, SizeHint};
use tonic::Code;
use tower::{Layer, Service};

use super::{
    operations::Operation,
    utils::{create_context, CompletionGuard},
};
use crate::{
    access_log::types::{AccessLogEmitter, Transport},
    config::AccessLogConfig,
};

const GRPC_STATUS_HEADER: HeaderName = HeaderName::from_static("grpc-status");
const GRPC_STATUS_CANCELLED: u32 = Code::Cancelled as u32;
const GRPC_STATUS_UNKNOWN: u32 = Code::Unknown as u32;

#[derive(Clone)]
pub struct GrpcLayer(pub Arc<AccessLogConfig>, pub AccessLogEmitter);

impl<S> Layer<S> for GrpcLayer {
    type Service = GrpcService<S>;

    fn layer(&self, inner: S) -> Self::Service {
        GrpcService {
            inner,
            config: self.0.clone(),
            emitter: Arc::clone(&self.1),
        }
    }
}

#[derive(Clone)]
pub struct GrpcService<S> {
    inner: S,
    config: Arc<AccessLogConfig>,
    emitter: AccessLogEmitter,
}

impl<S, ReqBody, ResBody> Service<Request<ReqBody>> for GrpcService<S>
where
    S: Service<Request<ReqBody>, Response = http::Response<ResBody>>,
    S::Future: Send + 'static,
    S::Error: Into<tower::BoxError>,
    ResBody: Body<Data = Bytes> + Send + 'static,
    ResBody::Error: Into<tower::BoxError>,
{
    type Response = http::Response<tonic::body::Body>;
    type Error = tower::BoxError;
    type Future = BoxFuture<'static, Result<Self::Response, Self::Error>>;

    fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        self.inner.poll_ready(cx).map_err(Into::into)
    }

    fn call(&mut self, mut request: Request<ReqBody>) -> Self::Future {
        let path = request.uri().path().to_owned();
        let operation = get_operation(&path);
        let context = create_context(
            &self.config,
            Transport::Grpc,
            path,
            operation,
            request.headers(),
            Arc::clone(&self.emitter),
        );
        request.extensions_mut().insert(context.clone());
        let guard = CompletionGuard::new(context.clone(), GRPC_STATUS_CANCELLED);
        let future = self.inner.call(request);

        Box::pin(async move {
            let response = match future.await {
                Ok(response) => response,
                Err(error) => {
                    return match tonic::Status::try_from_error(error.into()) {
                        Ok(status) => {
                            context.finish(status.code() as u32);

                            Ok(status.into_http())
                        },
                        Err(error) => {
                            context.finish(GRPC_STATUS_UNKNOWN);

                            Err(error)
                        },
                    };
                },
            };

            if let Some(status) = grpc_status(response.headers()) {
                context.finish(status);
            }

            Ok(response.map(|body| {
                tonic::body::Body::new(GrpcBody {
                    inner: Box::pin(body),
                    guard,
                    framing: Framing::default(),
                })
            }))
        })
    }
}

struct GrpcBody<B> {
    inner: Pin<Box<B>>,
    guard: CompletionGuard,
    framing: Framing,
}

impl<B: Body<Data = Bytes>> Body for GrpcBody<B> {
    type Data = Bytes;
    type Error = B::Error;

    fn poll_frame(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Result<Frame<Bytes>, Self::Error>>> {
        let this = self.get_mut();
        let frame = this.inner.as_mut().poll_frame(cx);
        if let Some(context) = &this.guard.context {
            match &frame {
                Poll::Ready(Some(Ok(frame))) => {
                    if let Some(data) = frame.data_ref() {
                        context.forwarded(this.framing.count(data));
                    } else if let Some(trailers) = frame.trailers_ref() {
                        context.finish(grpc_status(trailers).unwrap_or(GRPC_STATUS_UNKNOWN));
                    }
                },
                Poll::Ready(None | Some(Err(_))) => context.finish(GRPC_STATUS_CANCELLED),
                Poll::Pending => {},
            }
        }

        frame
    }

    fn is_end_stream(&self) -> bool {
        self.inner.is_end_stream()
    }

    fn size_hint(&self) -> SizeHint {
        self.inner.size_hint()
    }
}

#[derive(Default)]
struct Framing {
    header: [u8; 5],
    header_bytes: usize,
    payload_remaining: usize,
}

impl Framing {
    fn count(&mut self, mut data: &[u8]) -> usize {
        let mut messages = 0;
        while !data.is_empty() {
            if self.header_bytes < 5 {
                let count = (5 - self.header_bytes).min(data.len());
                self.header[self.header_bytes..self.header_bytes + count].copy_from_slice(&data[..count]);
                self.header_bytes += count;
                data.advance(count);
                if self.header_bytes < 5 {
                    break;
                }

                self.payload_remaining =
                    u32::from_be_bytes(self.header[1..5].try_into().expect("four byte length")) as usize;
            }

            let count = self.payload_remaining.min(data.len());
            self.payload_remaining -= count;
            data.advance(count);
            if self.payload_remaining == 0 {
                messages += 1;
                self.header_bytes = 0;
            }
        }

        messages
    }
}

fn grpc_status(headers: &HeaderMap) -> Option<u32> {
    headers
        .get(&GRPC_STATUS_HEADER)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.parse().ok())
}

fn get_operation(path: &str) -> Option<Operation> {
    Some(match path {
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/AbortMultipartUpload"
        | "/nvidia.omniverse.storage.fileobject.v1beta.FileObjectService/AbortMultipartUpload"
        | "/nvidia.omniverse.storage.fileobject.v1beta2.FileObjectService/AbortMultipartUpload" => {
            Operation::FileObjectAbortMultipartUpload
        },
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/CompleteMultipartUpload"
        | "/nvidia.omniverse.storage.fileobject.v1beta.FileObjectService/CompleteMultipartUpload"
        | "/nvidia.omniverse.storage.fileobject.v1beta2.FileObjectService/CompleteMultipartUpload" => {
            Operation::FileObjectCompleteMultipartUpload
        },
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/CompleteRedirectUpload"
        | "/nvidia.omniverse.storage.fileobject.v1beta.FileObjectService/CompleteRedirectUpload"
        | "/nvidia.omniverse.storage.fileobject.v1beta2.FileObjectService/CompleteRedirectUpload" => {
            Operation::FileObjectCompleteRedirectUpload
        },
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/Copy"
        | "/nvidia.omniverse.storage.fileobject.v1beta2.FileObjectService/Copy" => Operation::FileObjectCopy,
        "/nvidia.omniverse.storage.filefolder.v1alpha.FileFolderService/CreateFolder"
        | "/nvidia.omniverse.storage.filefolder.v1beta2.FileFolderService/CreateFolder" => {
            Operation::FileFolderCreateFolder
        },
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/Delete"
        | "/nvidia.omniverse.storage.fileobject.v1beta.FileObjectService/Delete"
        | "/nvidia.omniverse.storage.fileobject.v1beta2.FileObjectService/Delete" => Operation::FileObjectDelete,
        "/nvidia.omniverse.storage.filefolder.v1alpha.FileFolderService/DeleteFolder"
        | "/nvidia.omniverse.storage.filefolder.v1beta.FileFolderService/DeleteFolder"
        | "/nvidia.omniverse.storage.filefolder.v1beta2.FileFolderService/DeleteFolder" => {
            Operation::FileFolderDeleteFolder
        },
        "/nvidia.omniverse.storage.metadata.v1alpha.MetadataService/DeleteMetadata" => {
            Operation::MetadataDeleteMetadata
        },
        "/nvidia.omniverse.metadata.v1beta.MetadataService/DeleteMetadataBatch"
        | "/nvidia.omniverse.metadata.v1beta2.MetadataService/DeleteMetadataBatch"
        | "/nvidia.omniverse.storage.metadata.v1alpha.MetadataService/DeleteMetadataBatch" => {
            Operation::MetadataDeleteMetadataBatch
        },
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/Enumerate"
        | "/nvidia.omniverse.storage.fileobject.v1beta.FileObjectService/Enumerate"
        | "/nvidia.omniverse.storage.fileobject.v1beta2.FileObjectService/Enumerate" => Operation::FileObjectEnumerate,
        "/nvidia.omniverse.storage.versioning.v1alpha.VersioningService/EnumerateVersions"
        | "/nvidia.omniverse.storage.versioning.v1beta.VersioningService/EnumerateVersions"
        | "/nvidia.omniverse.storage.versioning.v1beta2.VersioningService/EnumerateVersions" => {
            Operation::VersioningEnumerateVersions
        },
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/FetchWriteTypeInfo"
        | "/nvidia.omniverse.storage.fileobject.v1beta.FileObjectService/FetchWriteTypeInfo"
        | "/nvidia.omniverse.storage.fileobject.v1beta2.FileObjectService/FetchWriteTypeInfo" => {
            Operation::FileObjectFetchWriteTypeInfo
        },
        "/nvidia.omniverse.storage.filefolder.v1alpha.FileFolderService/GetFolderMode"
        | "/nvidia.omniverse.storage.filefolder.v1beta2.FileFolderService/GetFolderMode" => {
            Operation::FileFolderGetFolderMode
        },
        "/nvidia.omniverse.storage.metadata.v1alpha.MetadataService/GetMetadata" => Operation::MetadataGetMetadata,
        "/nvidia.omniverse.metadata.v1beta.MetadataService/GetMetadataBatch"
        | "/nvidia.omniverse.metadata.v1beta2.MetadataService/GetMetadataBatch"
        | "/nvidia.omniverse.storage.metadata.v1alpha.MetadataService/GetMetadataBatch" => {
            Operation::MetadataGetMetadataBatch
        },
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/GetNativeMetadataSupport" => {
            Operation::FileObjectGetNativeMetadataSupport
        },
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/GetOptimisticLockingSupport" => {
            Operation::FileObjectGetOptimisticLockingSupport
        },
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/IsReadOnly" => Operation::FileObjectIsReadOnly,
        "/nvidia.omniverse.storage.versioning.v1alpha.VersioningService/IsVersioned" => {
            Operation::VersioningIsVersioned
        },
        "/nvidia.omniverse.storage.filefolder.v1alpha.FileFolderService/List"
        | "/nvidia.omniverse.storage.filefolder.v1beta.FileFolderService/List"
        | "/nvidia.omniverse.storage.filefolder.v1beta2.FileFolderService/List" => Operation::FileFolderList,
        "/nvidia.omniverse.storage.capabilities.v1alpha.CapabilitiesService/ListRoutes" => {
            Operation::CapabilitiesListRoutes
        },
        "/nvidia.omniverse.discovery.capabilities.v2alpha.CapabilitiesService/ListServices" => {
            Operation::DiscoveryListServices
        },
        "/nvidia.omniverse.storage.capabilities.v1alpha.CapabilitiesService/ListServices"
        | "/nvidia.omniverse.storage.capabilities.v1beta.CapabilitiesService/ListServices" => {
            Operation::CapabilitiesListServices
        },
        "/nvidia.omniverse.storage.filefolder.v1alpha.FileFolderService/ListStat"
        | "/nvidia.omniverse.storage.filefolder.v1beta.FileFolderService/ListStat"
        | "/nvidia.omniverse.storage.filefolder.v1beta2.FileFolderService/ListStat" => Operation::FileFolderListStat,
        "/nvidia.omniverse.storage.capabilities.v1alpha.CapabilitiesService/ListTopLevelAddresses"
        | "/nvidia.omniverse.storage.capabilities.v1beta.CapabilitiesService/ListTopLevelAddresses" => {
            Operation::CapabilitiesListTopLevelAddresses
        },
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/Move"
        | "/nvidia.omniverse.storage.fileobject.v1beta2.FileObjectService/Move" => Operation::FileObjectMove,
        "/nvidia.omniverse.metadata.v1beta.MetadataService/QueryMetadata"
        | "/nvidia.omniverse.metadata.v1beta2.MetadataService/QueryMetadata"
        | "/nvidia.omniverse.storage.metadata.v1alpha.MetadataService/QueryMetadata" => {
            Operation::MetadataQueryMetadata
        },
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/Read"
        | "/nvidia.omniverse.storage.fileobject.v1beta.FileObjectService/Read"
        | "/nvidia.omniverse.storage.fileobject.v1beta2.FileObjectService/Read" => Operation::FileObjectRead,
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/ReadFromAddress"
        | "/nvidia.omniverse.storage.fileobject.v1beta.FileObjectService/ReadFromAddress" => {
            Operation::FileObjectReadFromAddress
        },
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/Stat"
        | "/nvidia.omniverse.storage.fileobject.v1beta.FileObjectService/Stat"
        | "/nvidia.omniverse.storage.fileobject.v1beta2.FileObjectService/Stat" => Operation::FileObjectStat,
        "/nvidia.omniverse.storage.metadata.v1alpha.MetadataService/UpdateMetadata" => {
            Operation::MetadataUpdateMetadata
        },
        "/nvidia.omniverse.metadata.v1beta.MetadataService/UpdateMetadataBatch"
        | "/nvidia.omniverse.metadata.v1beta2.MetadataService/UpdateMetadataBatch"
        | "/nvidia.omniverse.storage.metadata.v1alpha.MetadataService/UpdateMetadataBatch" => {
            Operation::MetadataUpdateMetadataBatch
        },
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/UploadPart"
        | "/nvidia.omniverse.storage.fileobject.v1beta.FileObjectService/UploadPart"
        | "/nvidia.omniverse.storage.fileobject.v1beta2.FileObjectService/UploadPart" => {
            Operation::FileObjectUploadPart
        },
        "/nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService/Write"
        | "/nvidia.omniverse.storage.fileobject.v1beta.FileObjectService/Write"
        | "/nvidia.omniverse.storage.fileobject.v1beta2.FileObjectService/Write" => Operation::FileObjectWrite,
        _ => return None,
    })
}
