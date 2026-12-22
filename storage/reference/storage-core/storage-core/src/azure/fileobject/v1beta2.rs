// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use storage_core_util::additional_headers::AdditionalHeaders;
use storage_core_util::api_types::ResourceInfo;
use storage_core_util::debug_limited;
use tracing::instrument;
use url::Url;

use crate::utils::{
    check_pinned_etag, etag_condition, flatten_fallible, mismatch_is_missing, missing_fails_condition,
    pinned_or_conditional_etag, stream_mismatch_is_missing, stream_missing_fails_condition,
};
use storage_core_util::api_types::v1beta2::strong_etag;

use crate::{
    azure::{
        error::{Error, SdkError},
        fileobject::{pinned_instance_gone, ReadPart, WritePart},
        resource::{Address, ContainerAddress, Identity, WrappedAddressInfo},
        service::Storage,
    },
    traits::{
        error::Result,
        fileobject::v1beta2::{
            read_response, write_response, AbortMultipartUploadRequest, AbortMultipartUploadResponse, Chunk,
            CompleteMultipartUploadRequest, CompleteMultipartUploadResponse, CompleteRedirectUploadRequest,
            CompleteRedirectUploadResponse, CopyRequest, CopyResponse, DeleteRequest, DeleteResponse, EnumerateRequest,
            EnumerateResponse, EnumerateResponseWithContinueToken, FetchWriteTypeInfoRequest,
            FetchWriteTypeInfoResponse, FileObject as FileObjectTrait, MoveRequest, MoveResponse, ReadRequest,
            ReadResponse, StatRequest, StatResponse, UploadPartRequest, UploadPartResponse, UploadPreference,
            WriteChunksAccepted, WriteParameters, WriteResponse, WriteTypeForSizeInterval,
        },
        BoxFuture, BoxStream, Bytes, Request, StreamingOptions,
    },
};

#[tonic::async_trait]
impl FileObjectTrait for Storage {
    fn inner(&self) -> Option<&dyn FileObjectTrait> {
        None
    }

    #[instrument(name = "azure::stat", skip_all)]
    async fn stat(&self, mut request: Request<StatRequest>) -> Result<StatResponse> {
        debug_limited!(?request);
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        let resource_address = request.into_inner().resource_address;
        let resource_info = self.stat_internal(&resource_address, additional_headers).await?;
        // An etag-versioned address names the instance only while the blob still has that etag.
        check_pinned_etag(&resource_address, &resource_info.etag, pinned_instance_gone)?;
        let response = StatResponse {
            resource_info: Some(resource_info.try_into().map_err(Error::from)?),
        };
        debug_limited!(?response);
        Ok(response)
    }

    #[instrument(name = "azure::read", skip_all)]
    async fn read(&self, request: Request<ReadRequest>) -> Result<BoxStream<ReadResponse>> {
        // An etag-versioned address reads like a conditional read on its etag, but a blob that no
        // longer has that etag, or is gone, is NOT_FOUND: the address names no instance any more.
        let if_match_etag = etag_condition("if_match_etag", request.get_ref().if_match_etag.as_deref())
            .map_err(Error::invalid_argument)?;
        let (if_match_etag, pinned) = pinned_or_conditional_etag(&request.get_ref().resource_address, if_match_etag)
            .map_err(Error::precondition_failed)?;
        let stream = self
            .read_v1beta2(request, if_match_etag)
            .await
            .map_err(|e| mismatch_is_missing(pinned, e, pinned_instance_gone))?;
        Ok(stream_mismatch_is_missing(pinned, stream, pinned_instance_gone))
    }

    #[instrument(name = "azure::write", skip_all)]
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
            return Err(Error::invalid_argument("if_match_etag and fail_if_exists are mutually exclusive").into());
        }
        let conditional = request.if_match_etag.is_some();
        // A body write sends If-Match on the PUT itself, so the backend compares atomically.
        let presigned = self.resolve_upload_preference(request.upload_preference, request.data_object_size)?
            != storage_core_util::api_types::UploadPreference::Body;
        if let Some(etag) = request.if_match_etag.as_deref().filter(|_| presigned) {
            // A redirect or multipart write only hands out SAS URLs, and the backend checks their
            // If-Match when the client uploads or commits. Compare now so a mismatch fails this call;
            // the If-Match still guards an instance replaced after the stat.
            let current = self
                .stat_internal(request.destination_resource_address.clone(), additional_headers.clone())
                .await
                .map_err(|e| missing_fails_condition(true, e, condition_on_missing_object))?;
            if current.etag != etag {
                return Err(Error::precondition_failed("if_match_etag does not match the resource").into());
            }
        }
        let stream = self
            .write_internal(
                request.destination_resource_address,
                previous_version.as_deref(),
                request.fail_if_exists.unwrap_or(false),
                request.data_object_size,
                request.upload_preference,
                data_future,
                additional_headers,
                // v1beta2 has no native metadata field.
                Default::default(),
                |p| -> Result<WriteResponse> {
                    Ok(WriteResponse {
                        write_response_type: Some(match p {
                            WritePart::WriteChunksAccepted => {
                                write_response::WriteResponseType::WriteChunksAccepted(WriteChunksAccepted {})
                            },
                            WritePart::ResourceInfo(r) => {
                                write_response::WriteResponseType::ResourceInfo(r.try_into().map_err(Error::from)?)
                            },
                            WritePart::Redirect(r) => write_response::WriteResponseType::WriteRedirect(r.into()),
                            WritePart::MultipartUpload(m) => {
                                write_response::WriteResponseType::MultipartUpload(m.into())
                            },
                        }),
                    })
                },
            )
            .await
            // The blob can disappear after the stat: a conditional Put Blob then fails NotFound.
            .map_err(|e| missing_fails_condition(conditional, e, condition_on_missing_object))?;
        Ok(stream_missing_fails_condition(
            conditional,
            flatten_fallible(stream),
            condition_on_missing_object,
        ))
    }

    #[instrument(name = "azure::delete", skip_all)]
    async fn delete(&self, mut request: Request<DeleteRequest>) -> Result<DeleteResponse> {
        debug_limited!(?request);
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        let request = request.into_inner();

        // Checked before the address is looked at, so the answer does not depend on what is there.
        let previous_version = if_match_identity(&request.resource_address, request.if_match_etag.as_deref())?;

        self.delete_internal_with(
            request.resource_address.as_str(),
            previous_version.as_deref(),
            additional_headers,
            // An etag cannot match a blob that is not there; an unconditional delete stays idempotent.
            request.if_match_etag.is_some(),
        )
        .await?;

        Ok(DeleteResponse {})
    }

    #[instrument(name = "azure::complete_multipart_upload", skip_all)]
    async fn complete_multipart_upload(
        &self,
        mut request: Request<CompleteMultipartUploadRequest>,
    ) -> Result<CompleteMultipartUploadResponse> {
        debug_limited!(?request);
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        let request = request.into_inner();

        let resource_info = self
            .complete_multipart_upload_internal(
                request.upload_id.as_str(),
                request.destination_resource_address.as_str(),
                request.parts.into_iter().map(|p| p.into()).collect(),
                additional_headers,
            )
            .await?;

        let response = CompleteMultipartUploadResponse {
            resource_info: Some(resource_info.try_into().map_err(Error::from)?),
        };
        Ok(response)
    }

    #[instrument(name = "azure::abort_multipart_upload", skip_all)]
    async fn abort_multipart_upload(
        &self,
        request: Request<AbortMultipartUploadRequest>,
    ) -> Result<AbortMultipartUploadResponse> {
        debug_limited!(?request);
        let request = request.into_inner();
        // The abort itself is a no-op (see below), but strict mode must still reject
        // requests for endpoints that are not configured so the endpoint allowlist is
        // enforced consistently across every address-bearing RPC.
        let url = Url::parse(&request.destination_resource_address).map_err(Error::from)?;
        self.check_endpoint_configured(&url).await?;
        // NOTE: There's no safe way to abort a multipart upload because we can't
        // safely clear the uncommitted block list because someone else could also
        // be performing a multipart upload and we don't want to remove their blocks.
        // So for now do nothing and let garbage collection take care of it
        let response = AbortMultipartUploadResponse::default();
        Ok(response)
    }

    #[instrument(name = "azure::upload_part", skip_all)]
    async fn upload_part(&self, mut request: Request<UploadPartRequest>) -> Result<UploadPartResponse> {
        debug_limited!(?request);
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        let request = request.into_inner();

        let parts = self
            .upload_part_internal(
                request.upload_id.as_str(),
                request.destination_resource_address.as_str(),
                request.part_number,
                request.part_count,
                additional_headers,
            )
            .await?;

        Ok(UploadPartResponse {
            part_write_redirects: parts.into_iter().map(|p| p.into()).collect(),
        })
    }

    #[instrument(name = "azure::complete_redirect_upload", skip_all)]
    async fn complete_redirect_upload(
        &self,
        request: Request<CompleteRedirectUploadRequest>,
    ) -> Result<CompleteRedirectUploadResponse> {
        debug_limited!(?request);
        let request = request.into_inner();

        let url = Url::parse(&request.destination_resource_address).map_err(Error::from)?;
        self.check_endpoint_configured(&url).await?;

        let resource_info = self.complete_redirect_upload_internal(
            request.destination_resource_address.as_str(),
            request.additional_headers.into_iter().map(|h| h.into()).collect(),
        )?;

        Ok(CompleteRedirectUploadResponse {
            resource_info: Some(resource_info.try_into().map_err(Error::from)?),
        })
    }

    #[instrument(name = "azure::fetch_write_type_info", skip_all)]
    async fn fetch_write_type_info(
        &self,
        request: Request<FetchWriteTypeInfoRequest>,
    ) -> Result<FetchWriteTypeInfoResponse> {
        debug_limited!(?request);
        let request = request.into_inner();

        // The conformance tests require that versioned resource addresses are not supported for fetching write type info,
        // even though we don't actually look at the resource address for this call.
        let address = Address::parse_blob(Url::parse(&request.destination_resource_address).map_err(Error::from)?)?;
        if address.is_versioned() {
            return Err(Error::invalid_argument(format!(
                "Versioned resource addresses are not supported for fetching write type info: {}",
                address
            ))
            .into());
        }
        self.check_endpoint_configured(&address.resource_address).await?;

        Ok(FetchWriteTypeInfoResponse {
            write_type_intervals: vec![
                WriteTypeForSizeInterval {
                    minimum_data_object_size: 0,
                    maximum_data_object_size: self.config.write_body_max_size.as_u64(),
                    preferred_upload_method: UploadPreference::Body.into(),
                },
                WriteTypeForSizeInterval {
                    minimum_data_object_size: self.config.write_body_max_size.as_u64(),
                    maximum_data_object_size: self.config.write_redirect_max_size.as_u64(),
                    preferred_upload_method: UploadPreference::Redirect.into(),
                },
                WriteTypeForSizeInterval {
                    minimum_data_object_size: self.config.write_redirect_max_size.as_u64(),
                    // 50,000 4MiB blocks is the limit for a multipart upload.
                    // That's approximately 190.7 TiB
                    maximum_data_object_size: 50000 * 4 * 1024 * 1024,
                    preferred_upload_method: UploadPreference::Multipart.into(),
                },
            ],
        })
    }

    #[instrument(name = "azure::enumerate", skip_all)]
    async fn enumerate(
        &self,
        mut request: Request<EnumerateRequest>,
        streaming: StreamingOptions,
    ) -> Result<BoxStream<EnumerateResponseWithContinueToken>> {
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();

        debug_limited!(?request);
        let request = request.into_inner();
        let url = Url::parse(&request.resource_address).map_err(Error::from)?;
        let container_address = ContainerAddress::try_from_url(&url)?;
        let resource_address = Address::parse_prefix(url)?;
        self.list_internal(
            None,
            resource_address,
            false,
            streaming,
            additional_headers,
            move |blobs, _, next_marker, resource_address| {
                // Collect the blobs so we can check length and iterate
                let blobs: Vec<_> = blobs.collect();

                // If the response is a single object, and it is the same as the resource address,
                // return a not found error. This is the behavior specified in the Storage API conformance tests.
                if blobs.len() == 1 && blobs[0].name == resource_address.prefix() {
                    return Err(Error::from(SdkError::not_found("Resource Address not enumerable")).into());
                }

                Ok(EnumerateResponseWithContinueToken {
                    response: EnumerateResponse {
                        items: blobs
                            .into_iter()
                            .map(|b| {
                                WrappedAddressInfo::from((container_address.get_blob_url(&b.name), b))
                                    .0
                                    .try_into()
                                    .map_err(Error::from)
                            })
                            .collect::<std::result::Result<_, _>>()?,
                    },
                    continue_token: next_marker.map(|m| m.as_str().to_string()),
                })
            },
        )
        .await
    }
    #[instrument(name = "azure::copy", skip_all)]
    async fn copy(&self, mut request: Request<CopyRequest>) -> Result<CopyResponse> {
        debug_limited!(?request);
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        let request = request.into_inner();
        let if_match_destination_etag =
            etag_condition("if_match_destination_etag", request.if_match_destination_etag())
                .map_err(Error::invalid_argument)?;
        let if_match_source_etag = etag_condition("if_match_source_etag", request.if_match_source_etag.as_deref())
            .map_err(Error::invalid_argument)?;
        let destination =
            Address::parse_blob(Url::parse(request.destination_resource_address.as_str()).map_err(Error::from)?)?;
        // A versioned destination is INVALID_ARGUMENT whatever the source: check it before the
        // source stat below can answer NOT_FOUND.
        if destination.is_versioned() {
            return Err(Error::invalid_argument(format!(
                "Versioned resource addresses are not supported for copy/move destination: {destination}"
            ))
            .into());
        }
        let (pinned_source_etag, pinned) =
            pinned_or_conditional_etag(&request.source_resource_address, if_match_source_etag)
                .map_err(Error::precondition_failed)?;
        let pinned_etag = pinned_source_etag.clone().filter(|_| pinned);
        let source_etag = match &pinned_etag {
            // An etag-versioned source that no longer has its etag, or is gone, names no instance:
            // NOT_FOUND rather than the FAILED_PRECONDITION of a caller-supplied etag.
            Some(etag) => {
                if !self
                    .has_pinned_etag(&request.source_resource_address, etag, additional_headers.clone())
                    .await?
                {
                    return Err(pinned_instance_gone());
                }
                etag.clone()
            },
            None => {
                self.source_etag(
                    &request.source_resource_address,
                    request.if_match_source_etag.as_deref(),
                    additional_headers.clone(),
                )
                .await?
            },
        };
        // The source may be versioned, to copy an exact instance. copy_internal sends the etag as
        // If-Source-Match, so a source that no longer matches fails with FAILED_PRECONDITION.
        let mut source_id = Identity::parse_at_address(request.source_resource_address.as_str())?;
        source_id.etag = Some(source_etag);
        let previous_version = if_match_destination_etag.map(|etag| Identity {
            resource_address: destination.clone(),
            etag: Some(etag.to_string()),
            version_id: None,
        });
        let copied = self
            .copy_internal(
                source_id,
                destination,
                previous_version,
                request.fail_if_exists(),
                additional_headers.clone(),
                false,
            )
            .await;
        let destination_info = match (copied, &pinned_etag) {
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
            resource_info: Some(destination_info.try_into().map_err(Error::from)?),
        })
    }

    #[instrument(name = "azure::move_object", skip_all)]
    async fn move_object(&self, mut request: Request<MoveRequest>) -> Result<MoveResponse> {
        debug_limited!(?request);
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();
        let request = request.into_inner();
        let if_match_destination_etag =
            etag_condition("if_match_destination_etag", request.if_match_destination_etag())
                .map_err(Error::invalid_argument)?;
        // A versioned address, version-id or etag-versioned (`?etag=`), names one instance and is
        // neither a move source nor a destination. Reject it before the source stat, so it is
        // INVALID_ARGUMENT whether or not that instance still exists, as on S3.
        for (role, address) in [
            ("source", &request.source_resource_address),
            ("destination", &request.destination_resource_address),
        ] {
            let address = Address::parse_blob(Url::parse(address).map_err(Error::from)?)?;
            if address.is_versioned() {
                return Err(Error::invalid_argument(format!(
                    "Versioned resource addresses are not supported for move {role}: {address}"
                ))
                .into());
            }
        }
        let source_etag = self
            .source_etag(
                &request.source_resource_address,
                request.if_match_source_etag.as_deref(),
                additional_headers.clone(),
            )
            .await?;
        let source_id = Identity::create_url(
            Url::parse(request.source_resource_address.as_str()).map_err(Error::from)?,
            Some(source_etag),
            None,
        );
        let destination_previous_version = if_match_destination_etag
            .map(|etag| {
                Url::parse(request.destination_resource_address.as_str())
                    .map(|url| Identity::create_url(url, Some(etag.to_string()), None))
                    .map_err(Error::from)
            })
            .transpose()?;
        let resource_info = self
            .move_object_internal(
                request.source_resource_address.as_str(),
                request.destination_resource_address.as_str(),
                Some(source_id.as_str()),
                destination_previous_version.as_deref(),
                request.fail_if_exists(),
                additional_headers,
            )
            .await?;
        Ok(MoveResponse {
            resource_info: Some(resource_info.try_into().map_err(Error::from)?),
        })
    }
}

impl Storage {
    /// Whether the blob at `address` still has the strong `etag` an etag-versioned address names;
    /// a missing blob does not.
    async fn has_pinned_etag(
        &self,
        address: &str,
        etag: &str,
        additional_headers: Option<AdditionalHeaders>,
    ) -> Result<bool> {
        match self.stat_internal(address, additional_headers).await {
            Ok(current) => Ok(strong_etag(&current.etag, address).ok().as_deref() == Some(etag)),
            Err(error) if error.tonic_status().code() == tonic::Code::NotFound => Ok(false),
            Err(error) => Err(error),
        }
    }

    /// Returns the etag a v1beta2 copy or move sends as If-Source-Match.
    ///
    /// Azure always issues the server-side copy with If-Source-Match, so when the caller does not
    /// pin the source, its current etag is looked up here. That is what "whatever is currently at
    /// the source" means; the caller opted out of pinning, so the stat-then-copy window is the
    /// behaviour they asked for.
    async fn source_etag(
        &self,
        source_resource_address: &str,
        if_match_source_etag: Option<&str>,
        additional_headers: Option<AdditionalHeaders>,
    ) -> Result<String> {
        match etag_condition("if_match_source_etag", if_match_source_etag).map_err(Error::invalid_argument)? {
            Some(etag) => Ok(etag.to_string()),
            None => Ok(self
                .stat_internal(source_resource_address, additional_headers)
                .await?
                .etag),
        }
    }
}

impl Storage {
    /// A v1beta2 read conditional on `if_match_etag`: the caller's, or the one an etag-versioned
    /// address names.
    async fn read_v1beta2(
        &self,
        mut request: Request<ReadRequest>,
        if_match_etag: Option<String>,
    ) -> Result<BoxStream<ReadResponse>> {
        debug_limited!(?request);
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();

        // Check if the resource info is cached
        let cached_resource_info = request
            .extensions_mut()
            .remove::<crate::traits::fileobject::v1beta2::ResourceInfo>();
        let request = request.into_inner();
        let if_match_etag = if_match_etag.as_deref();
        let resource_address = request.resource_address.clone();

        let conditional = if_match_etag.is_some();

        // If not, stat the resource. A conditional read always stats afresh, so the metadata it
        // returns describes the instance the conditional GET reads.
        let resource_info: ResourceInfo = match cached_resource_info.filter(|_| !conditional) {
            Some(resource_info) => {
                debug_limited!(?resource_info, "Using cached resource info");
                resource_info.try_into().map_err(Error::from)?
            },
            None => self
                .stat_internal(request.resource_address, additional_headers.clone())
                .await
                .map_err(|e| missing_fails_condition(conditional, e, condition_on_missing_object))?,
        };

        let mut read_identity = None;
        if let Some(etag) = if_match_etag {
            // A redirect only hands out a SAS URL, so compare here: otherwise a mismatch would
            // succeed with a redirect and surface only as the backend's 412 when the client follows it.
            if resource_info.etag != etag {
                return Err(Error::precondition_failed("if_match_etag does not match the resource").into());
            }
            // Read the address with the caller's etag, not the stat's version, so the GET (or the
            // redirect's If-Match header) guards an instance replaced after the stat. The reported
            // ResourceInfo keeps the stat's identity, version-id included.
            let mut identity = Identity::parse_at_address(&resource_address)?;
            identity.etag = Some(etag.to_string());
            read_identity = Some(identity);
        }

        debug_limited!(?resource_info, ?read_identity);

        let download_preference = Self::parse_download_preference(request.download_preference)?;

        let stream = self
            .read_internal(
                resource_info,
                read_identity,
                download_preference,
                additional_headers,
                move |p| -> Result<ReadResponse> {
                    Ok(ReadResponse {
                        reply_type: Some(match p {
                            ReadPart::Redirect(r) => read_response::ReplyType::Redirect(r.into()),
                            ReadPart::ResourceInfo(r) => {
                                read_response::ReplyType::ResourceInfo(r.try_into().map_err(Error::from)?)
                            },
                            ReadPart::Chunk(c) => read_response::ReplyType::Chunk(Chunk { chunk: c }),
                        }),
                    })
                },
            )
            .await
            // The blob can disappear between the stat and the GET.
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
    Error::precondition_failed("if_match_etag was set but no resource exists at the address").into()
}

/// Folds a v1beta2 `if_match_etag` into an identity on `address`, so the backend sends it as
/// If-Match. An explicitly empty etag is rejected.
fn if_match_identity(address: &str, if_match_etag: Option<&str>) -> std::result::Result<Option<String>, Error> {
    etag_condition("if_match_etag", if_match_etag)
        .map_err(Error::invalid_argument)?
        .map(|etag| {
            Ok(Identity::create_url(
                Url::parse(address).map_err(Error::from)?,
                Some(etag.to_string()),
                None,
            ))
        })
        .transpose()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::azure::service::Config;

    const PLAIN: &str = "https://account.blob.core.windows.net/container/source";
    const OTHER: &str = "https://account.blob.core.windows.net/container/destination";

    /// A versioned move source or destination is INVALID_ARGUMENT before any backend call: the
    /// storage has no credentials, so a stat would fail with another code.
    #[tokio::test]
    async fn move_rejects_versioned_sources_and_destinations_before_any_stat() {
        let storage = Storage::new(Config::default(), None).expect("storage construction should succeed");
        let pinned = format!("{PLAIN}?etag=%22e1%22");
        let versioned = format!("{PLAIN}?version-id=v1");
        let pinned_destination = format!("{OTHER}?etag=%22e1%22");
        for (source, destination, if_match_source_etag) in [
            (pinned.as_str(), OTHER, None),
            // A conflicting if_match_source_etag must not turn it into FAILED_PRECONDITION.
            (pinned.as_str(), OTHER, Some("\"e2\"".to_string())),
            (versioned.as_str(), OTHER, None),
            (PLAIN, pinned_destination.as_str(), None),
        ] {
            let error = storage
                .move_object(Request::new(MoveRequest {
                    source_resource_address: source.to_string(),
                    destination_resource_address: destination.to_string(),
                    if_match_source_etag,
                    ..Default::default()
                }))
                .await
                .expect_err("a versioned address is not a move end");
            assert_eq!(
                error.tonic_status().code(),
                tonic::Code::InvalidArgument,
                "{source} -> {destination}: {error}"
            );
        }
    }
}
