// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use std::sync::atomic::Ordering;

use futures::{Stream, StreamExt};
use tonic::{Request, Response, Status};
use tracing::instrument;
use tracing_futures::Instrument;

use storage_core_util::log_if_slow;

use crate::{
    api_services::error::log_grpc_error,
    api_services::slow_stream::SlowGuardedStream,
    ingress::grpc::ToGrpcService,
    traits::{
        async_trait,
        filefolder::v1beta2::{
            file_folder_service_server::{FileFolderService, FileFolderServiceServer},
            CreateFolderRequest, CreateFolderResponse, DeleteFolderRequest, DeleteFolderResponse,
            FileFolder as FileFolderTrait, FolderAddress, GetFolderModeRequest, GetFolderModeResponse, ListRequest,
            ListResponse, ListStatRequest, ListStatResponse, FILE_DESCRIPTOR_SET,
        },
        StreamingOptions,
    },
};

use super::super::super::REQUEST_ID;
use super::FileFolder;

impl<L> ToGrpcService for FileFolder<L>
where
    L: FileFolderTrait,
{
    type Service = FileFolderServiceServer<FileFolder<L>>;

    fn service(&self) -> Self::Service {
        FileFolderServiceServer::new(self.clone())
    }

    fn file_descriptor_set(&self) -> Option<&[u8]> {
        Some(FILE_DESCRIPTOR_SET)
    }
}

/// The URI of the request's `folder`. The field is an optional message, so a client can leave it
/// out; that is a malformed request, not a reason to panic the handler.
fn required_folder_uri(folder: Option<&FolderAddress>) -> Result<String, Status> {
    folder
        .map(|folder| folder.uri.clone())
        .ok_or_else(|| Status::invalid_argument("folder is required"))
}

#[async_trait]
impl<T: FileFolderTrait> FileFolderService for FileFolder<T> {
    type ListStream = std::pin::Pin<Box<dyn Stream<Item = Result<ListResponse, Status>> + Send + 'static>>;

    #[instrument(name = "grpc::list", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
    async fn list(&self, request: Request<ListRequest>) -> Result<Response<Self::ListStream>, Status> {
        let context = required_folder_uri(request.get_ref().folder.as_ref())?;
        let guard = log_if_slow!(guard: "grpc::list").with_context(context.as_str());
        let stream = self
            .file_folder
            .list(request.into(), StreamingOptions::Streamed)
            .await
            .map_err(|e| log_grpc_error(e.as_ref(), &context))?
            .map(move |r| match r {
                Ok(r) => Ok(r.response),
                Err(e) => Err(log_grpc_error(e.as_ref(), &context)),
            })
            .in_current_span();
        Ok(Response::new(Box::pin(SlowGuardedStream::new(stream, guard))))
    }

    type ListStatStream = std::pin::Pin<Box<dyn Stream<Item = Result<ListStatResponse, Status>> + Send + 'static>>;
    #[instrument(name = "grpc::list_stat", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
    async fn list_stat(&self, request: Request<ListStatRequest>) -> Result<Response<Self::ListStatStream>, Status> {
        let context = required_folder_uri(request.get_ref().folder.as_ref())?;
        let guard = log_if_slow!(guard: "grpc::list_stat").with_context(context.as_str());
        let stream = self
            .file_folder
            .list_stat(request.into(), StreamingOptions::Streamed)
            .await
            .map_err(|e| log_grpc_error(e.as_ref(), &context))?
            .map(move |r| match r {
                Ok(r) => Ok(r.response),
                Err(e) => Err(log_grpc_error(e.as_ref(), &context)),
            })
            .in_current_span();
        Ok(Response::new(Box::pin(SlowGuardedStream::new(stream, guard))))
    }

    #[instrument(name = "grpc::delete_folder", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
    async fn delete_folder(
        &self,
        request: Request<DeleteFolderRequest>,
    ) -> Result<Response<DeleteFolderResponse>, Status> {
        let context = required_folder_uri(request.get_ref().folder.as_ref())?;
        let _slow = log_if_slow!(guard: "grpc::delete_folder").with_context(context.as_str());
        Ok(Response::new(
            self.file_folder
                .delete_folder(request.into())
                .await
                .map_err(|e| log_grpc_error(e.as_ref(), &context))?,
        ))
    }

    #[instrument(name = "grpc::create_folder", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
    async fn create_folder(
        &self,
        request: Request<CreateFolderRequest>,
    ) -> Result<Response<CreateFolderResponse>, Status> {
        let context = required_folder_uri(request.get_ref().folder.as_ref())?;
        let _slow = log_if_slow!(guard: "grpc::create_folder").with_context(context.as_str());
        Ok(Response::new(
            self.file_folder
                .create_folder(request.into())
                .await
                .map_err(|e| log_grpc_error(e.as_ref(), &context))?,
        ))
    }

    #[instrument(name = "grpc::get_folder_mode", skip_all, fields(request_id = REQUEST_ID.fetch_add(1, Ordering::Relaxed)))]
    async fn get_folder_mode(
        &self,
        request: Request<GetFolderModeRequest>,
    ) -> Result<Response<GetFolderModeResponse>, Status> {
        let context = required_folder_uri(request.get_ref().folder.as_ref())?;
        let _slow = log_if_slow!(guard: "grpc::get_folder_mode").with_context(context.as_str());
        Ok(Response::new(
            self.file_folder
                .get_folder_mode(request.into())
                .await
                .map_err(|e| log_grpc_error(e.as_ref(), &context))?,
        ))
    }
}

#[cfg(test)]
mod tests {
    use tonic::Code;

    use super::*;
    use crate::traits::{
        error::{Result as StorageResult, UnimplementedError},
        filefolder::v1beta2::{ListResponseWithContinueToken, ListStatResponseWithContinueToken},
        BoxStream, Request as StorageRequest,
    };

    /// Fails every call: a request without `folder` must be rejected before it gets here.
    #[derive(Clone, Default)]
    struct Unreachable;

    #[async_trait]
    impl FileFolderTrait for Unreachable {
        fn inner(&self) -> Option<&dyn FileFolderTrait> {
            None
        }

        async fn list(
            &self,
            _: StorageRequest<ListRequest>,
            _: StreamingOptions,
        ) -> StorageResult<BoxStream<ListResponseWithContinueToken>> {
            Err(Box::new(UnimplementedError::new()))
        }

        async fn list_stat(
            &self,
            _: StorageRequest<ListStatRequest>,
            _: StreamingOptions,
        ) -> StorageResult<BoxStream<ListStatResponseWithContinueToken>> {
            Err(Box::new(UnimplementedError::new()))
        }

        async fn delete_folder(&self, _: StorageRequest<DeleteFolderRequest>) -> StorageResult<DeleteFolderResponse> {
            Err(Box::new(UnimplementedError::new()))
        }

        async fn create_folder(&self, _: StorageRequest<CreateFolderRequest>) -> StorageResult<CreateFolderResponse> {
            Err(Box::new(UnimplementedError::new()))
        }

        async fn get_folder_mode(
            &self,
            _: StorageRequest<GetFolderModeRequest>,
        ) -> StorageResult<GetFolderModeResponse> {
            Err(Box::new(UnimplementedError::new()))
        }
    }

    #[tokio::test]
    async fn a_request_without_folder_is_invalid_argument() {
        let service = FileFolder::new(Unreachable);

        let list = FileFolderService::list(&service, Request::new(ListRequest::default())).await;
        let list_stat = FileFolderService::list_stat(&service, Request::new(ListStatRequest::default())).await;
        let delete_folder =
            FileFolderService::delete_folder(&service, Request::new(DeleteFolderRequest::default())).await;
        let create_folder =
            FileFolderService::create_folder(&service, Request::new(CreateFolderRequest::default())).await;
        let get_folder_mode =
            FileFolderService::get_folder_mode(&service, Request::new(GetFolderModeRequest::default())).await;

        assert_eq!(list.err().map(|status| status.code()), Some(Code::InvalidArgument));
        assert_eq!(list_stat.err().map(|status| status.code()), Some(Code::InvalidArgument));
        assert_eq!(
            delete_folder.err().map(|status| status.code()),
            Some(Code::InvalidArgument)
        );
        assert_eq!(
            create_folder.err().map(|status| status.code()),
            Some(Code::InvalidArgument)
        );
        assert_eq!(
            get_folder_mode.err().map(|status| status.code()),
            Some(Code::InvalidArgument)
        );
    }
}
