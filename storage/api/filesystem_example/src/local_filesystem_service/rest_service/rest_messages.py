# SPDX-FileCopyrightText: Copyright (c) 2024-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Model classes for REST."""

from enum import Enum
from typing import (
    Annotated,
    Any,
    Dict,
    List,
    Optional,
    Union,
)

from pydantic import (
    Field,
    RootModel,
    WithJsonSchema,
    model_validator,
)
from pydantic.main import BaseModel

RESOURCE_ADDRESS_TYPE = Annotated[str, WithJsonSchema({"type": "string", "maxLength": 4096, "format": "resource_address"})]
FOLDER_ADDRESS_TYPE = Annotated[str, WithJsonSchema({"type": "string", "maxLength": 4096, "format": "folder_address"})]
RESOURCE_IDENTITY_TYPE = Annotated[str, WithJsonSchema({"type": "string", "maxLength": 4096, "format": "resource_identity"})]
OPTIONAL_RESOURCE_IDENTITY_TYPE = Annotated[
    str | None, WithJsonSchema({"type": "string", "maxLength": 4096, "format": "resource_identity", "nullable": True})
]
OPTIONAL_RESOURCE_ADDRESS_TYPE = Annotated[
    str | None, WithJsonSchema({"type": "string", "maxLength": 4096, "format": "resource_address", "nullable": True})
]
PAGE_HANDLE_TYPE = Annotated[Optional[str], WithJsonSchema({"type": "string", "format": "page_handle", "maxLength": 512, "nullable": True})]
KEY_HANDLE_TYPE = Annotated[Optional[str], WithJsonSchema({"type": "string", "format": "key_handle", "maxLength": 512, "nullable": True})]
MAX_PAGE_SIZE_SCHEMA = {"type": "integer", "format": "int32", "minimum": 0, "maximum": 65536, "nullable": True}
DOWNLOAD_PREFERENCE_SCHEMA = {"type": "string", "nullable": True, "enum": ["body", "redirect"]}
UPLOAD_PREFERENCE_SCHEMA = {"type": "string", "nullable": True, "enum": ["body", "redirect", "multipart"]}
URL_PARAMETER_TYPE = Annotated[str, WithJsonSchema({"type": "string", "maxLength": 4096, "format": "uri"})]
HTTP_HEADER_PARAMETER_TYPE = Annotated[str, WithJsonSchema({"type": "string", "maxLength": 4096, "format": "http_header"})]
OPTIONAL_BOOL_TYPE = Annotated[Optional[bool], WithJsonSchema({"type": "boolean", "nullable": True})]
UPLOAD_ID_TYPE = Annotated[str, WithJsonSchema({"type": "string", "format": "upload_id", "maxLength": 128})]
SERVICE_NAME_TYPE = Annotated[str, WithJsonSchema({"type": "string", "maxLength": 4096})]
TOP_LEVEL_ADDRESS_TYPE = Annotated[str, WithJsonSchema({"type": "string", "maxLength": 4096})]
METADATA_URI_TYPE = Annotated[str, WithJsonSchema({"type": "string", "maxLength": 4096, "format": "uri"})]
METADATA_KEY_TYPE = Annotated[str, WithJsonSchema({"type": "string", "maxLength": 1024, "format": "key"})]
METADATA_ETAG_TYPE = Annotated[str, WithJsonSchema({"type": "string", "maxLength": 256, "format": "etag"})]
# A strong entity-tag (RFC 9110 section 8.8.3), quotes included: the same value as the ETag header.
FILEOBJECT_ETAG_TYPE = Annotated[
    str, WithJsonSchema({"type": "string", "minLength": 2, "maxLength": 4096, "pattern": '^"[\\x21\\x23-\\x7E\\x80-\\xFF]*"$'})
]
OPTIONAL_FILEOBJECT_ETAG_TYPE = Annotated[str | None, WithJsonSchema({"type": "string", "maxLength": 4096, "nullable": True})]


class ServiceEntry(BaseModel):
    service_name: SERVICE_NAME_TYPE
    service_versions: List[SERVICE_NAME_TYPE]


class ListServicesResponse(BaseModel):
    services: List[ServiceEntry]


class TopLevelAddress(BaseModel):
    top_level_address: TOP_LEVEL_ADDRESS_TYPE


class MoveRequest(BaseModel):
    source_previous_version: OPTIONAL_RESOURCE_IDENTITY_TYPE = Field(
        default=None,
        title="Expected source resource identity",
        description=(
            "The expected resource identity of the source file object. "
            "Move will fail if this is no longer the current version or the storage doesn't support conditional updates."
        ),
    )
    destination_resource_address: RESOURCE_ADDRESS_TYPE
    destination_previous_version: OPTIONAL_RESOURCE_IDENTITY_TYPE = Field(
        default=None,
        title="Expected previous version identity at destination",
        description=(
            "The resource identity of the previous version at the destination "
            "resource address. Move will fail if this is no longer the latest "
            "version or the storage doesn't support conditional updates."
        ),
    )
    fail_if_exists: OPTIONAL_BOOL_TYPE = Field(
        default=None,
        title="Fail if a resource already exists at the destination",
        description=(
            "If true, Move fails with 409 Conflict when a resource already exists "
            "at destination_resource_address. Mutually exclusive with "
            "destination_previous_version (HTTP 400 if both are set)."
        ),
    )


class MoveResponse(BaseModel):
    resource_identity: RESOURCE_IDENTITY_TYPE


class OptimisticLockingSupportResponse(BaseModel):
    """Response indicating which operations support optimistic locking."""

    supports_write: bool = Field(description="True if Write operations support conditional execution with previous_version.")
    supports_delete: bool = Field(description="True if Delete operations support conditional execution with previous_version.")
    supports_copy: bool = Field(description="True if Copy operations support conditional execution with previous_version.")
    supports_move: bool = Field(
        description="True if Move operations support conditional execution with source/destination_previous_version."
    )
    supports_write_fail_if_exists: bool = Field(
        default=False,
        description="True if Write operations support the fail_if_exists flag (create-only semantic).",
    )
    supports_copy_fail_if_exists: bool = Field(
        default=False,
        description="True if Copy operations support the fail_if_exists flag (create-only semantic on the destination).",
    )
    supports_move_fail_if_exists: bool = Field(
        default=False,
        description="True if Move operations support the fail_if_exists flag (create-only semantic on the destination).",
    )


class NativeMetadataSupportResponse(BaseModel):
    """Response indicating whether FileObject-native metadata is supported."""

    supports_native_metadata: bool = Field(
        description="True if valid non-empty FileObject-native metadata writes are stored and returned for this resource address."
    )


class IsReadOnlyResponse(BaseModel):
    """Response indicating whether a resource address is read-only."""

    is_read_only: bool = Field(description="True if the resource address is read-only.")


class IsVersionedResponse(BaseModel):
    """Response indicating whether a resource address supports versioning."""

    is_versioned: bool = Field(description="True if the resource address supports versioning.")


class ListTopLevelAddressesResponse(BaseModel):
    items: List[TopLevelAddress]


class Route(BaseModel):
    wildcard_pattern: Optional[str] = Field(
        None,
        description=(
            "Simple wildcard pattern that uses '*' for an identifier "
            "[a-zA-Z0-9_-]+ and '**' for any substring. Needs to end on '**' "
            "to match sub-URLs."
        ),
        # Future route types can be added here as Optional fields.
        # For example:
        # regex_pattern: Optional[str] = Field(
        #     None,
        #     description="Regular expression pattern for more complex route matching."
        # )
    )

    @model_validator(mode="before")
    def check_only_one_route_type(cls, values):
        route_fields = [
            "wildcard_pattern",
            # Add additional route type fields here, e.g.,
            # 'regex_pattern',
        ]
        set_fields = [field for field in route_fields if values.get(field) is not None]
        if len(set_fields) != 1:
            raise ValueError(f"Exactly one of {route_fields} must be set.")
        return values

    class Config:
        # Enables Pydantic to ignore any extra fields not defined in the model
        extra = "forbid"


class ListRoutesResponse(BaseModel):
    items: List[Route]


class MetadataV1Beta2(BaseModel):
    """The v1beta2 Metadata: the size and timestamp only. v1beta2 does not carry FileObject-native metadata yet."""

    data_object_size: int = Field(json_schema_extra={"format": "int64"})
    last_modified_timestamp: Optional[str] = Field(
        default=None,
        title="Last modification timestamp in ISO format",
        json_schema_extra={"type": "string", "format": "date-time", "maxLength": 32},
    )


class Metadata(MetadataV1Beta2):
    """Additional metadata common to all storages."""

    native_metadata: Dict[str, Any] = Field(
        default_factory=dict,
        title="Native storage metadata.",
        description="FileObject-native metadata attached to this data object version.",
    )


class ListEntry(BaseModel):
    """One entry."""

    url: str
    size: int
    last_modified: str  # ISO8601 timestamp
    version_id: Optional[str]


class AddressInfo(BaseModel):
    """Version info of a data object."""

    resource_address: RESOURCE_ADDRESS_TYPE
    metadata: Metadata = Field(title="The data object metadata.")


class EnumerateResponse(BaseModel):
    """A page of address infos."""

    items: list[AddressInfo] = Field(description="A page of matching address info entries.")
    next_continuation_handle: PAGE_HANDLE_TYPE = Field(
        default=None, description="A token by which enumeration can be continued.", max_length=512
    )


class StatRequest(BaseModel):
    """Given one or more URLs, return a list with details about those objects."""

    url: Union[str, List[str]]


class StatResponse(BaseModel):
    """Returns a list with the detail information."""

    results: List[ListEntry]


class ResourceInfo(BaseModel):
    """A ResourceIdentity with Metadata."""

    resource_identity: RESOURCE_IDENTITY_TYPE
    metadata: Metadata


class ResourceInfoV1Beta2(BaseModel):
    """The v1beta2 ResourceInfo: the addresses, strong ETag and metadata of one exact instance."""

    resource_address: RESOURCE_ADDRESS_TYPE = Field(
        description="The plain, unversioned address of the object. Pass this to a later write/delete/move."
    )
    metadata: MetadataV1Beta2
    etag: FILEOBJECT_ETAG_TYPE = Field(description="Strong ETag of the exact instance (RFC 9110), quotes included.")
    versioned_resource_address: OPTIONAL_RESOURCE_ADDRESS_TYPE = Field(
        default=None,
        description="The versioned address of this exact instance, where the backend has one. Read it back via ReadFromAddress.",
    )


class EnumerateResponseV1Beta2(EnumerateResponse):
    """A page of v1beta2 enumerate entries: the ResourceInfo of each data object found."""

    items: list[ResourceInfoV1Beta2] = Field(description="A page of matching resource info entries.")  # type: ignore[assignment]


class VersionInfo(BaseModel):
    """A ResourceInfo with Optional sorting_key"""

    resource_info: ResourceInfo
    sorting_key: KEY_HANDLE_TYPE = Field(
        default=None,
        description="The optional sorting_key",
        max_length=512,
    )
    resource_address: OPTIONAL_RESOURCE_ADDRESS_TYPE = Field(
        default=None,
        description="The resource address for each version that can be used with ReadFromAddress",
    )


class VersionInfoV1Beta2(BaseModel):
    """A v1beta2 ResourceInfo with Optional sorting_key. The versioned address is resource_info.versioned_resource_address."""

    resource_info: ResourceInfoV1Beta2
    sorting_key: KEY_HANDLE_TYPE = Field(
        default=None,
        description="The optional sorting_key",
        max_length=512,
    )


class ReadRequest(BaseModel):
    """Start a read request. The server can choose to reply with a redirect to a pre-signed URL or deliver the data directly."""

    url: str
    multipart: Optional[bool] = Field(None)
    force_redirect: Optional[bool] = Field(None)


class ReadResponse(BaseModel):
    """Redirect information."""

    redirect_target_url: str = Field(description="Redirect request url.", max_length=4096, json_schema_extra={"format": "uri"})
    additional_headers: dict[str, str] = Field(description="Additional headers for the redirect request.")


class WriteRequest(BaseModel):
    """Directly write data from memory into an object."""

    url: str
    content: bytes


class WriteResponse(BaseModel):
    """Return result of write operation."""

    resource_identity: str
    metadata: Metadata


class HTTPHeader(BaseModel):
    name: HTTP_HEADER_PARAMETER_TYPE
    value: HTTP_HEADER_PARAMETER_TYPE


class WriteRedirectProperties(BaseModel):
    redirect_target_url: URL_PARAMETER_TYPE
    method: str
    additional_headers: List[HTTPHeader]
    completion_header_names: List[Annotated[str, WithJsonSchema({"type": "string", "maxLength": 4096})]]


class WriteRedirectResponse(BaseModel):
    redirect: WriteRedirectProperties


class MultipartUploadProperties(BaseModel):
    upload_id: UPLOAD_ID_TYPE
    first_part_write_redirect: WriteRedirectProperties
    minimum_size_per_part: Optional[int] = None
    maximum_size_per_part: Optional[int] = None
    maximum_parts_number: Optional[int] = None


class MultipartUploadResponse(BaseModel):
    multipart: MultipartUploadProperties


class MultipartUploadRequest(BaseModel):
    upload_id: UPLOAD_ID_TYPE
    part_number: int
    part_count: Annotated[Optional[int], WithJsonSchema({"type": "integer", "format": "int32", "nullable": True})] = None


class UploadPartResponse(BaseModel):
    part_write_redirects: List[WriteRedirectProperties]


class CompletedUploadPart(BaseModel):
    part_number: int
    additional_headers: List[HTTPHeader]


class CompleteMultipartUploadRequest(BaseModel):
    upload_id: UPLOAD_ID_TYPE
    parts: List[CompletedUploadPart]


class CompleteUploadRequest(BaseModel):
    additional_headers: List[HTTPHeader]


class HTTPValidationError(BaseModel):
    """Error raised by REST endpoint for unprocessable content."""

    pass


class UploadPreference(Enum):
    body = "body"
    redirect = "redirect"
    multipart = "multipart"


class WriteTypeInterval(BaseModel):
    minimum_data_object_size: Annotated[int, WithJsonSchema({"type": "integer", "format": "int64"})]
    maximum_data_object_size: Annotated[int, WithJsonSchema({"type": "integer", "format": "int64"})]
    preferred_upload_method: UploadPreference


class UploadOptionsResponse(BaseModel):
    write_type_intervals: List[WriteTypeInterval]


class MultipartUploadAbortRequest(BaseModel):
    upload_id: UPLOAD_ID_TYPE


class CreateMultipartUploadResponse(BaseModel):
    upload_id: UPLOAD_ID_TYPE


class VersionsOrder(str, Enum):
    NEWEST_FIRST = "newest_first"
    OLDEST_FIRST = "oldest_first"
    BY_KEY = "by_key"


class EnumerateVersionsResponse(BaseModel):
    """A page of versions infos."""

    items: list[VersionInfo] = Field(description="A page of version info entries.")
    next_continuation_handle: PAGE_HANDLE_TYPE = Field(
        default=None, description="A token by which enumeration can be continued.", max_length=512
    )
    versions_order: VersionsOrder = Field(description="Returned versions order.")


class EnumerateVersionsResponseV1Beta2(EnumerateVersionsResponse):
    """A page of v1beta2 versions infos."""

    items: list[VersionInfoV1Beta2] = Field(description="A page of version info entries.")  # type: ignore[assignment]


class ListItem(BaseModel):
    """One entry with metadata and resource identity."""

    resource_address: RESOURCE_ADDRESS_TYPE
    resource_identity: RESOURCE_IDENTITY_TYPE
    metadata: Metadata


class ListStatResponse(BaseModel):
    """A page of address infos including metadata and identities."""

    subfolder_addresses: List[FOLDER_ADDRESS_TYPE] = Field(description="Batch of resource addresses that can be listed as folders.")
    entries: List[ListItem] = Field(description="List of items with resource address, identity, and metadata.")
    next_continuation_handle: PAGE_HANDLE_TYPE = Field(
        default=None, description="A token by which listing can be continued.", max_length=512
    )


class ListItemV1Beta2(BaseModel):
    """A v1beta2 ListStat entry: the same address, etag and versioned address a fileobject v1beta2 Stat reports."""

    resource_address: RESOURCE_ADDRESS_TYPE
    metadata: MetadataV1Beta2
    etag: FILEOBJECT_ETAG_TYPE = Field(description="Strong ETag of the listed instance (RFC 9110), quotes included.")
    versioned_resource_address: OPTIONAL_RESOURCE_ADDRESS_TYPE = Field(
        default=None,
        description="The versioned address of the listed instance, where the backend has one.",
    )


class ListStatResponseV1Beta2(ListStatResponse):
    """A page of v1beta2 ListStat entries."""

    entries: List[ListItemV1Beta2] = Field(description="List of items with resource address, etag, versioned address and metadata.")  # type: ignore[assignment]


class ListResponse(BaseModel):
    """A page of address infos."""

    subfolder_addresses: List[FOLDER_ADDRESS_TYPE] = Field(description="Batch of resource addresses that can be listed as folders.")
    sub_resource_addresses: List[RESOURCE_ADDRESS_TYPE] = Field(description="Batch of resource addresses for file objects.")
    next_continuation_handle: PAGE_HANDLE_TYPE = Field(
        default=None, description="A token by which listing can be continued.", max_length=512
    )


class CopyRequest(BaseModel):
    destination_resource_address: RESOURCE_ADDRESS_TYPE
    previous_version: OPTIONAL_RESOURCE_IDENTITY_TYPE = Field(
        default=None,
        title="The previous version expected to be latest",
        max_length=4096,
        json_schema_extra={"format": "resource_identity", "type": "string", "nullable": True},
    )
    fail_if_exists: OPTIONAL_BOOL_TYPE = Field(
        default=None,
        title="Fail if a resource already exists at the destination",
        description=(
            "If true, Copy fails with 409 Conflict when a resource already exists "
            "at destination_resource_address. Mutually exclusive with previous_version "
            "(HTTP 400 if both are set)."
        ),
    )


class CopyResponse(BaseModel):
    resource_identity: RESOURCE_IDENTITY_TYPE


class CopyRequestV1Beta2(BaseModel):
    """The JSON body of a v1beta2 copy. Its conditions (if_match_source_etag, if_match_destination_etag,
    fail_if_exists) are query parameters."""

    destination_resource_address: RESOURCE_ADDRESS_TYPE


class CopyResponseV1Beta2(BaseModel):
    resource_info: ResourceInfoV1Beta2 = Field(description="The newly created copy at the destination.")


class MoveRequestV1Beta2(BaseModel):
    """The JSON body of a v1beta2 move. Its conditions (if_match_source_etag, if_match_destination_etag,
    fail_if_exists) are query parameters."""

    destination_resource_address: RESOURCE_ADDRESS_TYPE


class MoveResponseV1Beta2(BaseModel):
    resource_info: ResourceInfoV1Beta2 = Field(description="The newly created data object at the destination.")


UserMetadataKeys = Annotated[
    List[Annotated[str, WithJsonSchema({"type": "string", "maxLength": 1024})]],
    WithJsonSchema(
        {
            "type": "array",
            "maxItems": 4096,
            "items": {"type": "string", "maxLength": 1024},
            "description": "A list of requested metadata keys.",
        }
    ),
]


class UserMetadataValue(BaseModel):
    """A combination of metadata value and etag."""

    value: Any = Field(description="The metadata value")
    etag: METADATA_ETAG_TYPE = Field(description="Metadata key ETag")


class UserMetadataResponse(RootModel[Dict[str, UserMetadataValue]]):
    """A map-type to store extended metadata."""

    root: Dict[str, UserMetadataValue] = Field(description="A map-type to store extended metadata")


class FolderMode(Enum):
    NATIVE = "native"
    NO_EMPTY = "no_empty"
    HYBRID = "hybrid"


class GetFolderModeResponse(BaseModel):
    folder_mode: FolderMode


class ResourceAddressResourceLocation(BaseModel):
    resource_address: str


class ResourceIdentityResourceLocation(BaseModel):
    resource_identity: str


class FolderAddressResourceLocation(BaseModel):
    folder_address: str


ResourceLocation = ResourceAddressResourceLocation | ResourceIdentityResourceLocation | FolderAddressResourceLocation


class BatchErrorEntryCode(Enum):
    INVALID_ARGUMENT = "invalid_argument"
    NOT_FOUND = "not_found"
    PERMISSION_DENIED = "permission_denied"
    FAILED_PRECONDITION = "failed_precondition"
    INTERNAL = "internal"
    RESOURCE_EXHAUSTED = "resource_exhausted"
    UNAVAILABLE = "unavailable"


class BatchErrorEntry(BaseModel):
    code: BatchErrorEntryCode
    message: str


class BatchResponseOutcomeError(BaseModel):
    error: BatchErrorEntry


class GetMetadataBatchRequestEntry(BaseModel):
    resource_location: ResourceLocation
    user_metadata_key: str
    namespace: str | None = None


class GetMetadataBatchRequest(BaseModel):
    requests: list[GetMetadataBatchRequestEntry]


class GetMetadataBatchResponseEntryOutcomeSuccess(BaseModel):
    success: UserMetadataValue


class GetMetadataBatchResponseEntry(BaseModel):
    outcome: GetMetadataBatchResponseEntryOutcomeSuccess | BatchResponseOutcomeError
    request_index: int


class GetMetadataBatchResponse(BaseModel):
    results: list[GetMetadataBatchResponseEntry]


class QueryMetadataRequest(BaseModel):
    resource_location: ResourceLocation
    namespace: str | None = None
    continuation_handle: str | None = None
    max_page_size: int | None = None


class QueryMetadataResponseEntry(BaseModel):
    user_metadata_key: str
    user_metadata: UserMetadataValue


class QueryMetadataResponse(BaseModel):
    results: list[QueryMetadataResponseEntry]
    next_continuation_handle: str | None = None


class UpdateMetadataBatchRequestEntry(BaseModel):
    resource_location: ResourceLocation
    user_metadata_key: str
    user_metadata: Any
    expected_etag: str | None = None
    namespace: str | None = None


class UpdateMetadataBatchRequest(BaseModel):
    requests: list[UpdateMetadataBatchRequestEntry]


class UpdateMetadataBatchResponseEntrySuccess(BaseModel):
    etag: str


class UpdateMetadataBatchResponseEntryOutcomeSuccess(BaseModel):
    success: UpdateMetadataBatchResponseEntrySuccess


class UpdateMetadataBatchResponseEntry(BaseModel):
    outcome: UpdateMetadataBatchResponseEntryOutcomeSuccess | BatchResponseOutcomeError
    request_index: int


class UpdateMetadataBatchResponse(BaseModel):
    results: list[UpdateMetadataBatchResponseEntry]


class DeleteMetadataBatchRequestEntry(BaseModel):
    resource_location: ResourceLocation
    user_metadata_key: str
    expected_etag: str | None = None
    namespace: str | None = None


class DeleteMetadataBatchRequest(BaseModel):
    requests: list[DeleteMetadataBatchRequestEntry]


class DeleteMetadataBatchResponseEntrySuccess(BaseModel):
    pass


class DeleteMetadataBatchResponseEntryOutcomeSuccess(BaseModel):
    success: DeleteMetadataBatchResponseEntrySuccess


class DeleteMetadataBatchResponseEntry(BaseModel):
    outcome: DeleteMetadataBatchResponseEntryOutcomeSuccess | BatchResponseOutcomeError
    request_index: int


class DeleteMetadataBatchResponse(BaseModel):
    results: list[DeleteMetadataBatchResponseEntry]
