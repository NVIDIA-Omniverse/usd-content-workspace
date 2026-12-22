// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

//! Clients for the v1beta2 FileObject, FileFolder and Versioning services.
//!
//! Unlike the v1alpha-shaped [`FileObject`](super::fileobject::FileObject) trait the v1alpha and
//! v1beta clients share, these speak v1beta2 types directly, so tests can see the address and etag
//! fields that only v1beta2 reports.

use bytes::Bytes;
use storage_core::traits::{
    filefolder::v1beta2::{
        CreateFolderRequest, CreateFolderResponse, GetFolderModeRequest, GetFolderModeResponse, ListItem,
        ListStatRequest,
    },
    fileobject::v1beta2::{
        CopyRequest, CopyResponse, DeleteRequest, DeleteResponse, EnumerateRequest, EnumerateResponse, MoveRequest,
        MoveResponse, ReadRequest, ReadResponse, StatRequest, StatResponse, WriteParameters, WriteResponse,
    },
    versioning::v1beta2::{EnumerateVersionsRequest, EnumerateVersionsResponse},
};
use tokio_stream::wrappers::ReceiverStream;
use tonic::Status;

#[tonic::async_trait]
pub trait FileObjectV1Beta2
where
    Self: Send + Sync + 'static,
{
    async fn stat(&mut self, request: StatRequest) -> Result<StatResponse, Status>;

    async fn read(&mut self, request: ReadRequest) -> Result<ReceiverStream<Result<ReadResponse, Status>>, Status>;

    async fn enumerate(
        &mut self,
        request: EnumerateRequest,
    ) -> Result<ReceiverStream<Result<EnumerateResponse, Status>>, Status>;

    /// Writes `data` in the request body. Redirect and multipart uploads are not supported.
    async fn write(&mut self, request: WriteParameters, data: Bytes) -> Result<WriteResponse, Status>;

    async fn delete(&mut self, request: DeleteRequest) -> Result<DeleteResponse, Status>;

    async fn copy(&mut self, request: CopyRequest) -> Result<CopyResponse, Status>;

    async fn move_object(&mut self, request: MoveRequest) -> Result<MoveResponse, Status>;
}

#[tonic::async_trait]
pub trait VersioningV1Beta2
where
    Self: Send + Sync + 'static,
{
    async fn enumerate_versions(
        &mut self,
        request: EnumerateVersionsRequest,
    ) -> Result<ReceiverStream<Result<EnumerateVersionsResponse, Status>>, Status>;
}

#[tonic::async_trait]
pub trait FileFolderV1Beta2
where
    Self: Send + Sync + 'static,
{
    /// Lists every entry of a folder, following continuation pages.
    async fn list_stat(&mut self, request: ListStatRequest) -> Result<Vec<ListItem>, Status>;

    async fn create_folder(&mut self, request: CreateFolderRequest) -> Result<CreateFolderResponse, Status>;

    async fn get_folder_mode(&mut self, request: GetFolderModeRequest) -> Result<GetFolderModeResponse, Status>;
}
