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

pub mod v1beta {
    use futures::{
        future::ready,
        stream::{once, BoxStream},
        StreamExt, TryStreamExt,
    };
    use storage_core::{
        ingress::ToGrpcService,
        traits::{async_trait, Request as CoreRequest, StreamingOptions},
    };
    use storage_service_protos::nvidia::omniverse::metadata::v1beta::{
        metadata_service_server::{MetadataService, MetadataServiceServer},
        *,
    };
    use tonic::{Request, Response, Status};
    use tracing::error;

    use crate::{
        api::metadata_api::{adapters::v1beta as adapters, v1beta::Metadata},
        backend::metadata::Metadata as MetadataTrait,
        common::request::RequestExt,
    };

    type ResponseResult<T> = std::result::Result<Response<T>, Status>;

    impl<T: MetadataTrait> ToGrpcService for Metadata<T> {
        type Service = MetadataServiceServer<Metadata<T>>;

        fn file_descriptor_set(&self) -> Option<&[u8]> {
            Some(FILE_DESCRIPTOR_SET)
        }

        fn service(&self) -> Self::Service {
            MetadataServiceServer::new(self.clone())
        }
    }

    #[async_trait]
    impl<T: MetadataTrait> MetadataService for Metadata<T> {
        type GetMetadataBatchStream = BoxStream<'static, Result<GetMetadataBatchResponse, Status>>;
        type UpdateMetadataBatchStream = BoxStream<'static, Result<UpdateMetadataBatchResponse, Status>>;
        type DeleteMetadataBatchStream = BoxStream<'static, Result<DeleteMetadataBatchResponse, Status>>;
        type QueryMetadataStream = BoxStream<'static, Result<QueryMetadataResponse, Status>>;

        async fn get_metadata_batch(
            &self,
            request: Request<GetMetadataBatchRequest>,
        ) -> ResponseResult<Self::GetMetadataBatchStream> {
            let (metadata, extensions, body) = CoreRequest::from(request).into_parts();
            let body = adapters::get_metadata_batch_request(body)
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "get metadata batch request failed"))?;
            let request = CoreRequest::from_parts(metadata, extensions, body);

            let response = self
                .inner
                .get_metadata_batch(request)
                .await
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "get metadata batch request failed"))?;

            Ok(Response::new(
                once(ready(Ok(adapters::get_metadata_batch_response(response)))).boxed(),
            ))
        }

        async fn query_metadata(
            &self,
            request: Request<QueryMetadataRequest>,
        ) -> ResponseResult<Self::QueryMetadataStream> {
            let (metadata, extensions, body) = CoreRequest::from(request).into_parts();
            let body = adapters::query_metadata_request(body)
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "query metadata request failed"))?;
            let request = CoreRequest::from_parts(metadata, extensions, body);

            let response = self
                .inner
                .query_metadata(request, StreamingOptions::Streamed)
                .await
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "query metadata request failed"))?;

            Ok(Response::new(
                response
                    .map_ok(|page| adapters::query_metadata_response(page.response))
                    .map_err(|error| error.tonic_status())
                    .inspect_err(|status| error!(?status, "query metadata request failed"))
                    .boxed(),
            ))
        }

        async fn update_metadata_batch(
            &self,
            request: Request<UpdateMetadataBatchRequest>,
        ) -> ResponseResult<Self::UpdateMetadataBatchStream> {
            let (metadata, extensions, body) = CoreRequest::from(request).into_parts();
            let body = adapters::update_metadata_batch_request(body)
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "update metadata batch request failed"))?;
            let request = CoreRequest::from_parts(metadata, extensions, body);

            let response = self
                .inner
                .update_metadata_batch(request)
                .await
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "update metadata batch request failed"))?;

            Ok(Response::new(
                once(ready(Ok(adapters::update_metadata_batch_response(response)))).boxed(),
            ))
        }

        async fn delete_metadata_batch(
            &self,
            request: Request<DeleteMetadataBatchRequest>,
        ) -> ResponseResult<Self::DeleteMetadataBatchStream> {
            let (metadata, extensions, body) = CoreRequest::from(request).into_parts();
            let body = adapters::delete_metadata_batch_request(body)
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "delete metadata batch request failed"))?;
            let request = CoreRequest::from_parts(metadata, extensions, body);

            let response = self
                .inner
                .delete_metadata_batch(request)
                .await
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "delete metadata batch request failed"))?;

            Ok(Response::new(
                once(ready(Ok(adapters::delete_metadata_batch_response(response)))).boxed(),
            ))
        }
    }
}

pub mod v1beta2 {
    use futures::{
        future::ready,
        stream::{once, BoxStream},
        StreamExt, TryStreamExt,
    };
    use storage_core::{
        ingress::ToGrpcService,
        traits::{async_trait, Request as CoreRequest, StreamingOptions},
    };
    use storage_service_protos::nvidia::omniverse::metadata::v1beta2::{
        metadata_service_server::{MetadataService, MetadataServiceServer},
        *,
    };
    use tonic::{Request, Response, Status};
    use tracing::error;

    use crate::{
        api::metadata_api::{adapters::v1beta2 as adapters, v1beta2::Metadata},
        backend::metadata::Metadata as MetadataTrait,
        common::request::RequestExt,
    };

    type ResponseResult<T> = std::result::Result<Response<T>, Status>;

    impl<T: MetadataTrait> ToGrpcService for Metadata<T> {
        type Service = MetadataServiceServer<Metadata<T>>;

        fn file_descriptor_set(&self) -> Option<&[u8]> {
            Some(FILE_DESCRIPTOR_SET)
        }

        fn service(&self) -> Self::Service {
            MetadataServiceServer::new(self.clone())
        }
    }

    #[async_trait]
    impl<T: MetadataTrait> MetadataService for Metadata<T> {
        type GetMetadataBatchStream = BoxStream<'static, Result<GetMetadataBatchResponse, Status>>;
        type UpdateMetadataBatchStream = BoxStream<'static, Result<UpdateMetadataBatchResponse, Status>>;
        type DeleteMetadataBatchStream = BoxStream<'static, Result<DeleteMetadataBatchResponse, Status>>;
        type QueryMetadataStream = BoxStream<'static, Result<QueryMetadataResponse, Status>>;

        async fn get_metadata_batch(
            &self,
            request: Request<GetMetadataBatchRequest>,
        ) -> ResponseResult<Self::GetMetadataBatchStream> {
            let (metadata, extensions, body) = CoreRequest::from(request).into_parts();
            let body = adapters::get_metadata_batch_request(body)
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "get metadata batch request failed"))?;
            let request = CoreRequest::from_parts(metadata, extensions, body);

            let response = self
                .inner
                .get_metadata_batch(request)
                .await
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "get metadata batch request failed"))?;

            Ok(Response::new(
                once(ready(Ok(adapters::get_metadata_batch_response(response)))).boxed(),
            ))
        }

        async fn query_metadata(
            &self,
            request: Request<QueryMetadataRequest>,
        ) -> ResponseResult<Self::QueryMetadataStream> {
            let (metadata, extensions, body) = CoreRequest::from(request).into_parts();
            let body = adapters::query_metadata_request(body)
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "query metadata request failed"))?;

            let response = self
                .inner
                .query_metadata(
                    CoreRequest::from_parts(metadata, extensions, body),
                    StreamingOptions::Streamed,
                )
                .await
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "query metadata request failed"))?;

            Ok(Response::new(
                response
                    .map_ok(|page| adapters::query_metadata_response(page.response))
                    .map_err(|error| error.tonic_status())
                    .inspect_err(|status| error!(?status, "query metadata request failed"))
                    .boxed(),
            ))
        }

        async fn update_metadata_batch(
            &self,
            request: Request<UpdateMetadataBatchRequest>,
        ) -> ResponseResult<Self::UpdateMetadataBatchStream> {
            let (metadata, extensions, body) = CoreRequest::from(request).into_parts();
            let body = adapters::update_metadata_batch_request(body)
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "update metadata batch request failed"))?;
            let request = CoreRequest::from_parts(metadata, extensions, body);

            let response = self
                .inner
                .update_metadata_batch(request)
                .await
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "update metadata batch request failed"))?;

            Ok(Response::new(
                once(ready(Ok(adapters::update_metadata_batch_response(response)))).boxed(),
            ))
        }

        async fn delete_metadata_batch(
            &self,
            request: Request<DeleteMetadataBatchRequest>,
        ) -> ResponseResult<Self::DeleteMetadataBatchStream> {
            let (metadata, extensions, body) = CoreRequest::from(request).into_parts();
            let body = adapters::delete_metadata_batch_request(body)
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "delete metadata batch request failed"))?;
            let request = CoreRequest::from_parts(metadata, extensions, body);

            let response = self
                .inner
                .delete_metadata_batch(request)
                .await
                .map_err(|error| error.tonic_status())
                .inspect_err(|status| error!(?status, "delete metadata batch request failed"))?;

            Ok(Response::new(
                once(ready(Ok(adapters::delete_metadata_batch_response(response)))).boxed(),
            ))
        }
    }
}
