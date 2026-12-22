// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use async_trait::async_trait;

use bytesize::ByteSize;
use snafu::prelude::*;
use storage_core_util::api_types::{ReadPart, ResourceInfo};
use storage_core_util::{debug_limited, trace_limited};
use tracing::instrument;

use crate::traits::{
    error::Result,
    fileobject::v1beta2::{
        read_response, write_response, AbortMultipartUploadRequest, AbortMultipartUploadResponse, Chunk,
        CompleteMultipartUploadRequest, CompleteMultipartUploadResponse, CompleteRedirectUploadRequest,
        CompleteRedirectUploadResponse, CopyRequest, CopyResponse, DeleteRequest, DeleteResponse, EnumerateRequest,
        EnumerateResponse, EnumerateResponseWithContinueToken, FetchWriteTypeInfoRequest, FetchWriteTypeInfoResponse,
        FileObject, MoveRequest, MoveResponse, ReadRequest, ReadResponse, StatRequest, StatResponse, UploadPartRequest,
        UploadPartResponse, UploadPreference, WriteChunksAccepted, WriteParameters, WriteResponse,
        WriteTypeForSizeInterval,
    },
    BoxFuture, BoxStream, Bytes, Request, StreamingOptions,
};

use storage_core_util::{additional_headers::AdditionalHeaders, api_types::WritePart};

use super::{pinned_instance_gone, DestinationPrecondition};
use crate::utils::{
    check_pinned_etag, etag_condition, flatten_fallible, mismatch_is_missing, missing_fails_condition,
    pinned_or_conditional_etag, stream_mismatch_is_missing, stream_missing_fails_condition,
};
use storage_core_util::api_types::v1beta2::strong_etag;

use super::super::{
    error,
    resource::{Address, Identity, WrappedAddressInfo, WrappedResourceInfo},
    service::Storage,
};

#[async_trait]
impl FileObject for Storage {
    fn inner(&self) -> Option<&dyn FileObject> {
        None
    }

    #[instrument(name = "s3::stat", skip_all)]
    async fn stat(&self, mut request: Request<StatRequest>) -> Result<StatResponse> {
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        debug_limited!(?request, ?additional_headers);

        let request = request.into_inner();
        let mut resource_address = Address::parse(&request.resource_address)?;
        let client = self.client(&mut resource_address).await?;

        let resource_info = self.stat_sdk(&client, resource_address, additional_headers).await?;
        // An etag-versioned address names the instance only while the object still has that etag.
        check_pinned_etag(&request.resource_address, &resource_info.etag, pinned_instance_gone)?;
        let response = StatResponse {
            resource_info: Some(resource_info.try_into().map_err(error::Error::from)?),
        };
        debug_limited!(?response);

        Ok(response)
    }

    #[instrument(name = "s3::read", skip_all)]
    async fn read(&self, request: Request<ReadRequest>) -> Result<BoxStream<ReadResponse>> {
        // An etag-versioned address reads like a conditional read on its etag, but an object that
        // no longer has that etag, or is gone, is NOT_FOUND: the address names no instance any more.
        let if_match_etag = etag_condition("if_match_etag", request.get_ref().if_match_etag.as_deref())
            .map_err(error::Error::invalid_argument)?;
        let (if_match_etag, pinned) = pinned_or_conditional_etag(&request.get_ref().resource_address, if_match_etag)
            .map_err(error::Error::precondition_failed)?;
        let stream = self
            .read_v1beta2(request, if_match_etag)
            .await
            .map_err(|e| mismatch_is_missing(pinned, e, pinned_instance_gone))?;
        Ok(stream_mismatch_is_missing(pinned, stream, pinned_instance_gone))
    }

    #[instrument(name = "s3::enumerate", skip_all)]
    async fn enumerate(
        &self,
        mut request: Request<EnumerateRequest>,
        streaming: StreamingOptions,
    ) -> Result<BoxStream<EnumerateResponseWithContinueToken>> {
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        debug_limited!(?request, ?streaming, ?additional_headers);

        let request = request.into_inner();
        let mut resource_address = Address::parse(&request.resource_address)?;
        let client = self.client(&mut resource_address).await?;

        self.list_sdk(
            &client,
            None,
            resource_address,
            streaming,
            additional_headers,
            move |contents, _, continue_token, resource_address| {
                let contents: Vec<_> = contents.collect();

                // If the response is a single object, and it is the same as the resource address,
                // return a not found error. The filtering in list_sdk would remove this item from the iterator, so we just
                // need to check if the iterator is empty. This is the behavior specified in the Storage API conformance tests.
                if contents.is_empty() {
                    return Err(error::SdkError::not_found("Resource Address not enumerable"))
                        .context(error::Sdk {})?;
                }

                let bucket_address = resource_address.bucket_address()?;
                Ok(EnumerateResponseWithContinueToken {
                    response: EnumerateResponse {
                        items: contents
                            .into_iter()
                            .filter_map(|object| {
                                trace_limited!(?object);
                                if let Some(key) = object.key() {
                                    let wrapped_address_info: WrappedAddressInfo =
                                        (&bucket_address.get_object_address(key), object).into();
                                    Some(wrapped_address_info.0.try_into().map_err(error::Error::from))
                                } else {
                                    None
                                }
                            })
                            .collect::<std::result::Result<_, _>>()?,
                    },
                    continue_token,
                })
            },
        )
        .await
    }

    #[instrument(name = "s3::write", skip_all)]
    async fn write(
        &self,
        mut request: Request<WriteParameters>,
        data_future: BoxFuture<Bytes>,
    ) -> Result<BoxStream<WriteResponse>> {
        debug_limited!(?request);
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        let request = request.into_inner();
        debug_limited!(?request);

        let previous_version =
            if_match_identity(&request.destination_resource_address, request.if_match_etag.as_deref())?;
        if previous_version.is_some() && request.fail_if_exists.unwrap_or(false) {
            return Err(
                error::Error::invalid_argument("if_match_etag and fail_if_exists are mutually exclusive").into(),
            );
        }
        let conditional = request.if_match_etag.is_some();
        // A body write sends If-Match on the PUT itself, so the backend compares atomically.
        let presigned = self.resolve_upload_preference(request.upload_preference, request.data_object_size)
            != storage_core_util::api_types::UploadPreference::Body;
        if let Some(etag) = request.if_match_etag.as_deref().filter(|_| presigned) {
            // A redirect or multipart write only hands out presigned URLs, and the backend checks
            // their If-Match when the client uploads. Compare now so a mismatch fails this call; the
            // If-Match still guards an instance replaced after the stat.
            let mut destination = Address::parse(&request.destination_resource_address)?;
            let client = self.client(&mut destination).await?;
            let current = self
                .stat_sdk(&client, destination, additional_headers.clone())
                .await
                .map_err(|e| missing_fails_condition(true, e, condition_on_missing_object))?;
            if current.etag != etag {
                return Err(error::Error::precondition_failed("if_match_etag does not match the resource").into());
            }
        }
        let stream = self
            .write_sdk(
                Address::parse(&request.destination_resource_address)?,
                previous_version,
                request.fail_if_exists.unwrap_or(false),
                request.data_object_size,
                request.upload_preference,
                data_future,
                additional_headers,
                Default::default(),
                |p| -> Result<WriteResponse> {
                    Ok(WriteResponse {
                        write_response_type: Some(match p {
                            WritePart::WriteChunksAccepted => {
                                write_response::WriteResponseType::WriteChunksAccepted(WriteChunksAccepted {})
                            },
                            WritePart::ResourceInfo(r) => write_response::WriteResponseType::ResourceInfo(
                                r.try_into().map_err(error::Error::from)?,
                            ),
                            WritePart::Redirect(r) => write_response::WriteResponseType::WriteRedirect(r.into()),
                            WritePart::MultipartUpload(m) => {
                                write_response::WriteResponseType::MultipartUpload(m.into())
                            },
                        }),
                    })
                },
            )
            .await
            // The object can disappear after the stat: a conditional PutObject then fails NotFound.
            .map_err(|e| missing_fails_condition(conditional, e, condition_on_missing_object))?;
        Ok(stream_missing_fails_condition(
            conditional,
            flatten_fallible(stream),
            condition_on_missing_object,
        ))
    }

    #[instrument(name = "s3::delete", skip_all)]
    async fn delete(&self, mut request: Request<DeleteRequest>) -> Result<DeleteResponse> {
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        debug_limited!(?request, ?additional_headers);

        let request = request.into_inner();
        // Checked before the address is looked at, so the answer does not depend on what is there.
        let conditional = request.if_match_etag.is_some();
        let previous_version = if_match_identity(&request.resource_address, request.if_match_etag.as_deref())?;

        let resource_address = Address::parse(&request.resource_address)?;
        trace_limited!(?resource_address);

        match self
            .delete_sdk(resource_address, previous_version, additional_headers)
            .await
        {
            Ok(()) => Ok(DeleteResponse {}),
            // An etag cannot match an object that is not there.
            Err(error::Error::Sdk { source, .. })
                if conditional && matches!(source.as_ref(), error::SdkError::NotFound { .. }) =>
            {
                Err(
                    error::Error::precondition_failed("if_match_etag was set but no resource exists at the address")
                        .into(),
                )
            },
            Err(e) => Err(e.into()),
        }
    }

    #[instrument(name = "s3::abort_multipart_upload", skip_all)]
    async fn abort_multipart_upload(
        &self,
        mut request: Request<AbortMultipartUploadRequest>,
    ) -> Result<AbortMultipartUploadResponse> {
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        debug_limited!(?request, ?additional_headers);

        let request = request.into_inner();

        let destination_resource_address = Address::parse(request.destination_resource_address)?;
        trace_limited!(?destination_resource_address);

        self.abort_multipart_upload_sdk(request.upload_id, destination_resource_address, additional_headers)
            .await?;

        let response = AbortMultipartUploadResponse::default();
        debug_limited!(?response);

        Ok(response)
    }

    #[instrument(name = "s3::complete_multipart_upload", skip_all)]
    async fn complete_multipart_upload(
        &self,
        mut request: Request<CompleteMultipartUploadRequest>,
    ) -> Result<CompleteMultipartUploadResponse> {
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        debug_limited!(?request, ?additional_headers);

        let request = request.into_inner();

        let destination_resource_address = Address::parse(request.destination_resource_address)?;
        trace_limited!(?destination_resource_address);

        let response = self
            .complete_multipart_upload_sdk(
                request.upload_id,
                destination_resource_address,
                request.parts.into_iter().map(|p| p.into()).collect(),
                additional_headers,
            )
            .await?;

        Ok(CompleteMultipartUploadResponse {
            resource_info: Some(response.try_into().map_err(error::Error::from)?),
        })
    }

    #[instrument(name = "s3::upload_part", skip_all)]
    async fn upload_part(&self, mut request: Request<UploadPartRequest>) -> Result<UploadPartResponse> {
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        debug_limited!(?request, ?additional_headers);

        let request = request.into_inner();

        let destination_resource_address = Address::parse(request.destination_resource_address)?;
        trace_limited!(?destination_resource_address);

        let parts = self
            .upload_part_sdk(
                request.upload_id,
                destination_resource_address,
                request.part_number,
                request.part_count,
                additional_headers,
            )
            .await?;

        let response = UploadPartResponse {
            part_write_redirects: parts.into_iter().map(|p| p.into()).collect(),
        };

        Ok(response)
    }

    #[instrument(name = "s3::complete_redirect_upload", skip_all)]
    async fn complete_redirect_upload(
        &self,
        request: Request<CompleteRedirectUploadRequest>,
    ) -> Result<CompleteRedirectUploadResponse> {
        let request = request.into_inner();

        let destination_resource_address = Address::parse(request.destination_resource_address)?;
        trace_limited!(?destination_resource_address);
        self.check_endpoint_configured(&destination_resource_address.url)
            .await?;

        let response = self
            .complete_redirect_upload_sdk(
                destination_resource_address,
                request.additional_headers.into_iter().map(|h| h.into()).collect(),
            )
            .await?;

        Ok(CompleteRedirectUploadResponse {
            resource_info: Some(response.try_into().map_err(error::Error::from)?),
        })
    }

    #[instrument(name = "s3::fetch_write_type_info", skip_all)]
    async fn fetch_write_type_info(
        &self,
        request: Request<FetchWriteTypeInfoRequest>,
    ) -> Result<FetchWriteTypeInfoResponse> {
        debug_limited!(?request);

        // The conformance tests require that versioned resource addresses are not supported for fetching write type info,
        // even though we don't actually look at the resource address for this call.
        let request = request.into_inner();
        let destination_resource_address = Address::parse(&request.destination_resource_address)?;
        if destination_resource_address.is_versioned() {
            return Err(error::Error::invalid_argument(format!(
                "Versioned resource addresses are not supported for fetching write type info: {}",
                destination_resource_address
            ))
            .into());
        }
        self.check_endpoint_configured(&destination_resource_address.url)
            .await?;

        let response = FetchWriteTypeInfoResponse {
            write_type_intervals: vec![
                WriteTypeForSizeInterval {
                    // only do really small objects over the gRPC channel
                    minimum_data_object_size: 0,
                    maximum_data_object_size: self.config.write_body_size.as_u64(),
                    preferred_upload_method: UploadPreference::Body.into(),
                },
                WriteTypeForSizeInterval {
                    // skip the overhead of multipart medium sized objects
                    minimum_data_object_size: self.config.write_body_size.as_u64(),
                    maximum_data_object_size: self.config.write_redirect_size.as_u64(),
                    preferred_upload_method: UploadPreference::Redirect.into(),
                },
                WriteTypeForSizeInterval {
                    // https://docs.aws.amazon.com/AmazonS3/latest/userguide/qfacts.html
                    minimum_data_object_size: self.config.write_redirect_size.as_u64(),
                    maximum_data_object_size: ByteSize::tib(5).as_u64(),
                    preferred_upload_method: UploadPreference::Multipart.into(),
                },
            ],
        };
        debug_limited!(?response);

        Ok(response)
    }

    #[instrument(name = "s3::copy", skip_all)]
    async fn copy(&self, mut request: Request<CopyRequest>) -> Result<CopyResponse> {
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        debug_limited!(?request, ?additional_headers);
        let request = request.into_inner();
        let if_match_source_etag = etag_condition("if_match_source_etag", request.if_match_source_etag.as_deref())
            .map_err(error::Error::invalid_argument)?;
        let if_match_destination_etag =
            etag_condition("if_match_destination_etag", request.if_match_destination_etag())
                .map_err(error::Error::invalid_argument)?;
        let destination = Address::parse(&request.destination_resource_address)?;
        // A versioned destination is INVALID_ARGUMENT whatever the source: check it before the
        // source stat below can answer NOT_FOUND.
        if destination.is_versioned() {
            return Err(error::Error::invalid_argument(format!(
                "Versioned resource addresses are not supported for copy destination: {destination}"
            ))
            .into());
        }
        // The source may be versioned, to copy an exact instance. copy_sdk sends the caller's etag
        // as x-amz-copy-source-if-match, so a source that no longer matches fails with
        // FAILED_PRECONDITION instead of copying other bytes.
        let (source_etag, pinned) = pinned_or_conditional_etag(&request.source_resource_address, if_match_source_etag)
            .map_err(error::Error::precondition_failed)?;
        let pinned_etag = source_etag.clone().filter(|_| pinned);
        if let Some(etag) = &pinned_etag {
            // An etag-versioned source that no longer has its etag, or is gone, names no instance:
            // NOT_FOUND rather than the FAILED_PRECONDITION of a caller-supplied etag.
            if !self
                .has_pinned_etag(&request.source_resource_address, etag, additional_headers.clone())
                .await?
            {
                return Err(pinned_instance_gone());
            }
        }
        let mut source = Identity::parse_at_address(&request.source_resource_address)?;
        source.etag = source_etag;
        let copied = self
            .copy_sdk_with_precondition(
                source,
                destination,
                if_match_destination_etag.map(|etag| DestinationPrecondition::IfMatchEtag(etag.to_string())),
                request.fail_if_exists(),
                additional_headers.clone(),
                false,
            )
            .await;
        let resource_identity = match (copied, &pinned_etag) {
            // An overwrite between the stat and the copy fails the source condition. A
            // FAILED_PRECONDITION may also be the destination's: the source's current etag tells
            // them apart.
            (Err(error), Some(etag)) if error.tonic_status().code() == tonic::Code::FailedPrecondition => {
                if self
                    .has_pinned_etag(&request.source_resource_address, etag, additional_headers)
                    .await?
                {
                    return Err(error);
                }
                return Err(pinned_instance_gone());
            },
            (copied, _) => copied?,
        };
        Ok(CopyResponse {
            resource_info: Some(
                WrappedResourceInfo::from(&resource_identity)
                    .0
                    .try_into()
                    .map_err(error::Error::from)?,
            ),
        })
    }

    #[instrument(name = "s3::move_object", skip_all)]
    async fn move_object(&self, mut request: Request<MoveRequest>) -> Result<MoveResponse> {
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        debug_limited!(?request, ?additional_headers);
        let request = request.into_inner();
        let if_match_source_etag = etag_condition("if_match_source_etag", request.if_match_source_etag.as_deref())
            .map_err(error::Error::invalid_argument)?;
        let if_match_destination_etag =
            etag_condition("if_match_destination_etag", request.if_match_destination_etag())
                .map_err(error::Error::invalid_argument)?;
        let source = Address::parse(&request.source_resource_address)?;
        let destination = Address::parse(&request.destination_resource_address)?;
        // A versioned destination is INVALID_ARGUMENT whatever the source, as on Azure: check it
        // before move_object_sdk can stat a missing source. A versioned source is rejected there
        // before any call.
        if destination.is_versioned() {
            return Err(error::Error::invalid_argument(format!(
                "Versioned resource addresses are not supported for move destination: {destination}"
            ))
            .into());
        }
        // With an etag the source is asserted rather than statted: move_object_sdk copies with
        // x-amz-copy-source-if-match and deletes the source with If-Match on that etag.
        let source_id = if_match_source_etag.map(|etag| Identity {
            resource_address: source.clone(),
            etag: Some(etag.to_string()),
            version_id: None,
        });
        let resource_identity = self
            .move_object_sdk_with_precondition(
                source,
                destination,
                source_id,
                if_match_destination_etag.map(|etag| DestinationPrecondition::IfMatchEtag(etag.to_string())),
                request.fail_if_exists(),
                additional_headers,
            )
            .await?;
        Ok(MoveResponse {
            resource_info: Some(
                WrappedResourceInfo::from(&resource_identity)
                    .0
                    .try_into()
                    .map_err(error::Error::from)?,
            ),
        })
    }
}

impl Storage {
    /// Whether the object at `address` still has the strong `etag` an etag-versioned address
    /// names; a missing object does not.
    async fn has_pinned_etag(
        &self,
        address: &str,
        etag: &str,
        additional_headers: Option<AdditionalHeaders>,
    ) -> Result<bool> {
        let mut plain = Address::parse(address)?;
        let client = self.client(&mut plain).await?;
        match self.stat_sdk(&client, plain, additional_headers).await {
            Ok(current) => Ok(strong_etag(&current.etag, address).ok().as_deref() == Some(etag)),
            Err(error) if error.tonic_status().code() == tonic::Code::NotFound => Ok(false),
            Err(error) => Err(error),
        }
    }

    /// A v1beta2 read conditional on `if_match_etag`: the caller's, or the one an etag-versioned
    /// address names.
    async fn read_v1beta2(
        &self,
        mut request: Request<ReadRequest>,
        if_match_etag: Option<String>,
    ) -> Result<BoxStream<ReadResponse>> {
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        let cached_resource_info = request
            .extensions_mut()
            .remove::<crate::traits::fileobject::v1beta2::ResourceInfo>();
        debug_limited!(?request, ?additional_headers, ?cached_resource_info);

        let request = request.into_inner();
        let if_match_etag = if_match_etag.as_deref();
        let mut resource_address = Address::parse(&request.resource_address)?;
        let client = self.client(&mut resource_address).await?;

        let conditional = if_match_etag.is_some();

        // A conditional read needs a fresh stat: cached metadata can describe another instance
        // even when the conditional GET below returns the bytes the caller asked for.
        let resource_info: ResourceInfo = match cached_resource_info.filter(|_| !conditional) {
            Some(resource_info) => resource_info.try_into().map_err(error::Error::from)?,
            None => self
                .stat_sdk(&client, resource_address, additional_headers.clone())
                .await
                .map_err(|e| missing_fails_condition(conditional, e, condition_on_missing_object))?,
        };
        let mut read_identity = None;
        if let Some(etag) = if_match_etag {
            // A redirect only presigns, so compare here: otherwise a mismatch would succeed with a
            // redirect and surface only as the backend's 412 when the client follows it.
            if resource_info.etag != etag {
                return Err(error::Error::precondition_failed("if_match_etag does not match the resource").into());
            }
            // Read the address with the caller's etag, not the stat's version, so the GET (or the
            // presigned URL) carries If-Match against an instance replaced after the stat. The
            // reported ResourceInfo keeps the stat's identity, version-id included.
            let mut identity = Identity::parse_at_address(&request.resource_address)?;
            identity.etag = Some(etag.to_string());
            read_identity = Some(identity);
        }
        debug_limited!(?resource_info, ?read_identity);

        let stream = self
            .read_sdk(
                &client,
                resource_info,
                read_identity,
                request.download_preference,
                additional_headers,
                |part| -> Result<ReadResponse> {
                    Ok(ReadResponse {
                        reply_type: Some(match part {
                            ReadPart::Redirect(r) => read_response::ReplyType::Redirect(r.into()),
                            ReadPart::ResourceInfo(r) => {
                                read_response::ReplyType::ResourceInfo(r.try_into().map_err(error::Error::from)?)
                            },
                            ReadPart::Chunk(c) => read_response::ReplyType::Chunk(Chunk { chunk: c }),
                        }),
                    })
                },
            )
            .await
            // The object can disappear between the stat and the GET.
            .map_err(|e| missing_fails_condition(conditional, e, condition_on_missing_object))?;
        Ok(stream_missing_fails_condition(
            conditional,
            flatten_fallible(stream),
            condition_on_missing_object,
        ))
    }
}

/// The error a v1beta2 conditional (`if_match_etag`) operation fails with when nothing is at the
/// address.
fn condition_on_missing_object() -> crate::traits::StorageError {
    error::Error::precondition_failed("if_match_etag was set but no resource exists at the address").into()
}

/// Folds a v1beta2 `if_match_etag` into an identity on `address`, so the backend sends it as
/// If-Match. An explicitly empty etag is rejected.
fn if_match_identity(address: &str, if_match_etag: Option<&str>) -> std::result::Result<Option<String>, error::Error> {
    etag_condition("if_match_etag", if_match_etag)
        .map_err(error::Error::invalid_argument)?
        .map(|etag| {
            Ok(Identity {
                resource_address: Address::parse(address)?,
                etag: Some(etag.to_string()),
                version_id: None,
            }
            .to_string())
        })
        .transpose()
}
