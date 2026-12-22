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
use storage_core::traits::{async_trait, filefolder::v1beta2::*, BoxStream, Request, Result, StreamingOptions};

use crate::backend::resource_attribution::{
    attribution::{delete_attribution, folder_address_location, record_attribution},
    ResourceAttributionService,
};

#[async_trait]
impl<S: FileFolder> FileFolder for ResourceAttributionService<S> {
    fn inner(&self) -> Option<&dyn FileFolder> {
        None
    }

    fn list<'a: 'b, 'b>(
        &'a self,
        request: Request<ListRequest>,
        streaming: StreamingOptions,
    ) -> BoxFuture<'b, Result<BoxStream<ListResponseWithContinueToken>>> {
        self.inner.list(request, streaming)
    }

    fn list_stat<'a: 'b, 'b>(
        &'a self,
        request: Request<ListStatRequest>,
        streaming: StreamingOptions,
    ) -> BoxFuture<'b, Result<BoxStream<ListStatResponseWithContinueToken>>> {
        self.inner.list_stat(request, streaming)
    }

    // Cleanup runs only after the underlying delete succeeds. Only the deleted folder address is
    // cleaned up; the entries of recursively removed children are left in place, since the layer
    // does not have their addresses without an extra listing.
    async fn delete_folder(&self, request: Request<DeleteFolderRequest>) -> Result<DeleteFolderResponse> {
        let folder_uri = request.get_ref().folder.as_ref().map(|folder| folder.uri.clone());
        let response = self.inner.delete_folder(request).await?;
        if let Some(folder_uri) = folder_uri {
            delete_attribution(&self.metadata, folder_address_location(folder_uri)).await;
        }

        Ok(response)
    }

    async fn create_folder(&self, request: Request<CreateFolderRequest>) -> Result<CreateFolderResponse> {
        let attribution = self.get_attribution(&request);
        let folder_uri = request.get_ref().folder.as_ref().map(|folder| folder.uri.clone());
        let response = self.inner.create_folder(request).await?;
        if let Some(folder_uri) = folder_uri {
            record_attribution(&self.metadata, folder_address_location(folder_uri), attribution).await;
        }

        Ok(response)
    }

    fn get_folder_mode<'a: 'b, 'b>(
        &'a self,
        request: Request<GetFolderModeRequest>,
    ) -> BoxFuture<'b, Result<GetFolderModeResponse>> {
        self.inner.get_folder_mode(request)
    }
}
