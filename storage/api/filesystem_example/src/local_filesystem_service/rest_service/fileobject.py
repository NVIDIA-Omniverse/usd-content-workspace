# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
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

"""FileObjectService implementation for REST.

This module implements the FileObjectService from the Storage API, which
provides core file operations:
- Read: Download file content by resource identity (deprecated; v1alpha and v1beta)
- ReadFromAddress: Download file content by resource address (v1alpha, v1beta; read in v1beta2), where a
  versioned address reads that exact version
- Write: Upload file content (body, redirect, or multipart)
- Delete: Remove a file
- Stat: Get file metadata
- Enumerate: Recursively list files in a directory tree
- Copy: Copy a file (v1alpha by resource identity, deprecated; v1beta2 by resource address)
- Move: Move/rename a file (v1alpha with previous_version, deprecated; v1beta2 with etag preconditions)

The service supports multiple upload methods:
- Body: Small files uploaded directly in the HTTP request body
- Redirect: Medium files uploaded via HTTP redirect
- Multipart: Large files uploaded in multiple parts

On versioned storage each write creates a new immutable version; on unversioned storage a write replaces the
object and the previous instance is gone.
"""

import asyncio
import copy
import inspect
import json
import logging
import re
import urllib.parse
import uuid
from typing import (
    Annotated,
    Any,
    Dict,
    List,
    NoReturn,
    Optional,
    Union,
    cast,
)

from fastapi import (
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from local_filesystem_service.backends.storage_backend_interface import (
    REDIRECT_NATIVE_METADATA_HEADER,
    EtagMismatchError,
    FolderMode,
    folder_destination_error,
)
from local_filesystem_service.error_status import (
    FOLDER_DESTINATION_ERRORS,
    error_status,
)
from local_filesystem_service.etag import etag_for_identity as _etag_for_identity
from local_filesystem_service.filesystem import (
    REDIRECT_HOST,
    REDIRECT_PORT,
    NativeMetadataSupportAddressStatus,
    classify_native_metadata_support_address,
    effective_native_metadata_support,
    get_backend,
)
from local_filesystem_service.filesystem import is_read_only as backend_is_read_only
from local_filesystem_service.filesystem import (
    is_versioning_enabled,
    versioned_resource_address,
)
from local_filesystem_service.filesystem.file_system_provider import (
    NoVersionFoundException,
)
from local_filesystem_service.native_metadata import (
    NativeMetadataUnsupportedError,
    native_metadata_for_response,
    parse_rest_native_metadata_header,
    response_support_scope_for_identity,
    validate_and_gate_native_metadata_for_write,
)
from pydantic import WithJsonSchema
from starlette import status
from starlette.responses import (
    JSONResponse,
    StreamingResponse,
)

from .rest_messages import (
    DOWNLOAD_PREFERENCE_SCHEMA,
    MAX_PAGE_SIZE_SCHEMA,
    OPTIONAL_BOOL_TYPE,
    PAGE_HANDLE_TYPE,
    RESOURCE_ADDRESS_TYPE,
    RESOURCE_IDENTITY_TYPE,
    UPLOAD_PREFERENCE_SCHEMA,
    AddressInfo,
    CompleteMultipartUploadRequest,
    CompleteUploadRequest,
    CopyRequest,
    CopyRequestV1Beta2,
    CopyResponse,
    CopyResponseV1Beta2,
    EnumerateResponse,
    EnumerateResponseV1Beta2,
    HTTPHeader,
    HTTPValidationError,
    IsReadOnlyResponse,
    Metadata,
    MetadataV1Beta2,
    MoveRequest,
    MoveRequestV1Beta2,
    MoveResponse,
    MoveResponseV1Beta2,
    MultipartUploadAbortRequest,
    MultipartUploadProperties,
    MultipartUploadRequest,
    MultipartUploadResponse,
    NativeMetadataSupportResponse,
    OptimisticLockingSupportResponse,
    ReadResponse,
    ResourceInfo,
    ResourceInfoV1Beta2,
    UploadOptionsResponse,
    UploadPartResponse,
    UploadPreference,
    WriteRedirectProperties,
    WriteRedirectResponse,
    WriteTypeInterval,
)
from .routes import (
    ENCODED_SEGMENT,
    fileobject_service_alpha,
    fileobject_service_beta,
    fileobject_service_beta2,
)
from .utils import is_served_resource_address as _is_served_resource_address

# =============================================================================
# Constants
# =============================================================================

logger = logging.getLogger(__name__)

# HTTP Content-Type constants
CONTENT_TYPE_APPLICATION_JSON = "application/json"
CONTENT_TYPE_APPLICATION_OCTET_STREAM = "application/octet-stream"

# Custom HTTP headers used by the Storage API
# These headers carry metadata about file objects in responses
OV_STORAGE_METADATA_HEADER = "x-nvidia-omniverse-storage-metadata"
OV_STORAGE_RESOURCE_IDENTITY_HEADER = "x-nvidia-omniverse-storage-resource-identity"
# v1beta2 reports the resource validator in its own header rather than the standard ETag: a strong HTTP ETag would
# have to differ between a body and a redirect answer for the same instance, and weak ETags never match under the
# strong comparison a conditional operation needs.
ETAG_HEADER = "x-nvidia-omniverse-storage-etag"
# The conditional parameters (if_match_etag, if_match_source_etag, if_match_destination_etag) are query parameters,
# like fail_if_exists: one etag exactly as reported, quotes included, percent-encoded as a query value.
IF_MATCH_ETAG_QUERY = Annotated[Optional[str], Query(), WithJsonSchema({"type": "string", "maxLength": 4096})]
RESOURCE_ADDRESS_HEADER = "x-nvidia-omniverse-storage-resource-address"
VERSIONED_RESOURCE_ADDRESS_HEADER = "x-nvidia-omniverse-storage-versioned-resource-address"
OV_STORAGE_NATIVE_METADATA_HEADER = "x-nvidia-omniverse-storage-native-metadata"

_METADATA_HEADERS_SPEC = {
    OV_STORAGE_RESOURCE_IDENTITY_HEADER: {
        "required": True,
        "description": "The identity of the data object.",
        "schema": {
            "type": "string",
        },
    },
    OV_STORAGE_METADATA_HEADER: {
        "required": True,
        "description": "Metadata for the data object.",
        "content": {
            CONTENT_TYPE_APPLICATION_JSON: {
                "schema": Metadata.model_json_schema(),
            },
        },
    },
    # The handlers emit this, and the hand-written spec declares it; without it here the served schema and the
    # spec disagree, which is exactly the drift oasdiff is meant to catch.
    ETAG_HEADER: {
        "required": True,
        "description": (
            'The etag of the data object, a strong entity-tag (RFC 9110 syntax), quotes included, e.g. "3f2a...". '
            "Send it unchanged in the if_match_etag, if_match_source_etag or if_match_destination_etag query "
            "parameter; the JSON body etag fields (ResourceInfo.etag) carry exactly the same quoted value. This is "
            "not the standard HTTP ETag header, which v1beta2 does not use."
        ),
        "schema": {
            "type": "string",
        },
    },
    RESOURCE_ADDRESS_HEADER: {
        "required": True,
        "description": (
            "The plain, unversioned address -- the form a later write, delete or move must be given. "
            "Percent-encoded: HTTP header values are not allowed to carry non-ASCII bytes, so the path is "
            "RFC 3986 percent-encoded (UTF-8). Clients must percent-decode before use."
        ),
        "schema": {
            "type": "string",
        },
    },
    VERSIONED_RESOURCE_ADDRESS_HEADER: {
        "required": False,
        "description": (
            "The versioned address of the exact instance, where the backend has one. Percent-encoded exactly "
            "as the plain resource-address header is."
        ),
        "schema": {
            "type": "string",
        },
    },
}


# The etag and the first-class address headers are a v1beta2 addition: the v1alpha and v1beta ResourceInfo have
# neither, so their published contracts must not advertise any of them.
_V1BETA2_ONLY_HEADERS = frozenset({ETAG_HEADER, RESOURCE_ADDRESS_HEADER, VERSIONED_RESOURCE_ADDRESS_HEADER})


def _pre_v1beta2_route_params(route_params: Dict[str, Any]) -> Dict[str, Any]:
    """Same route, with the v1beta2-only headers dropped from every declared response (v1alpha and v1beta)."""
    pre_v1beta2 = copy.deepcopy(route_params)
    for response in pre_v1beta2.get("responses", {}).values():
        if "headers" in response:
            response["headers"] = {k: v for k, v in response["headers"].items() if k not in _V1BETA2_ONLY_HEADERS}
    return pre_v1beta2


# v1alpha/v1beta path prefix -> the v1beta2 sub-operation suffix that replaces it.
_V1BETA2_SUB_OPERATIONS = {"by-address": "", "upload-options/by-address": "/upload-options", "data-objects": "/enumerate"}


def _v1beta2_path(path: str) -> str:
    """The v1beta2 form of a v1alpha/v1beta path: /<api>/{resource_address}/<sub-operation>.

    /by-address/{a}/copy becomes /{a}/copy, /upload-options/by-address/{a} /{a}/upload-options and /data-objects/{a}
    /{a}/enumerate. The address is a single percent-encoded path segment (see routes.py), so a sub-operation suffix
    can never be mistaken for the end of an address.
    """
    match = re.fullmatch(r"/(by-address|upload-options/by-address|data-objects)/\{(\w+):path\}(.*)", path)
    if match is None:
        raise ValueError(f"no v1beta2 form for {path}")
    prefix, name, rest = match.groups()
    return f"/{{{name}:{ENCODED_SEGMENT}}}{rest}{_V1BETA2_SUB_OPERATIONS[prefix]}"


def _v1beta2_route_params(route_params: Dict[str, Any], **overrides: Any) -> Dict[str, Any]:
    """Same route for the v1beta2 router, with the given route parameters replaced (e.g. response_model).

    The metadata header is declared with the v1beta2 Metadata, which has no native_metadata, and the resource
    identity header, which v1beta2 does not have, is left out. The path takes the v1beta2 form (see _v1beta2_path()).
    """
    v1beta2 = copy.deepcopy(route_params)
    v1beta2["path"] = _v1beta2_path(v1beta2["path"])
    for response in v1beta2.get("responses", {}).values():
        if "headers" in response:
            response["headers"] = {k: v for k, v in response["headers"].items() if k != OV_STORAGE_RESOURCE_IDENTITY_HEADER}
        metadata_header = response.get("headers", {}).get(OV_STORAGE_METADATA_HEADER)
        if metadata_header is not None:
            metadata_header["content"][CONTENT_TYPE_APPLICATION_JSON]["schema"] = MetadataV1Beta2.model_json_schema()
    v1beta2.update(overrides)
    return v1beta2


def _without_v1beta2_headers(response):
    """Drop the v1beta2-only headers from a response served on the v1alpha or v1beta router.

    Starlette's MutableHeaders supports __delitem__ but not pop().
    """
    for header in _V1BETA2_ONLY_HEADERS:
        if header in response.headers:
            del response.headers[header]
    return response


def _without_identity_header(response):
    """Drop the resource identity header, which v1beta2 does not have, from a response served on the v1beta2 router."""
    if OV_STORAGE_RESOURCE_IDENTITY_HEADER in response.headers:
        del response.headers[OV_STORAGE_RESOURCE_IDENTITY_HEADER]
    return response


def _metadata_model(metadata, native_metadata_support_scope: Optional[str] = None, backend=None) -> Metadata:
    """Convert backend metadata into the REST Metadata model."""
    support_scope = native_metadata_support_scope
    if support_scope is None:
        support_scope = getattr(metadata, "native_metadata_support_scope", None)
    return Metadata(
        data_object_size=metadata.data_object_size,
        last_modified_timestamp=metadata.last_modified_timestamp.isoformat(),
        native_metadata=native_metadata_for_response(metadata.native_metadata, support_scope, backend=backend),
    )


def _metadata_model_v1beta2(metadata) -> MetadataV1Beta2:
    """Convert backend metadata into the v1beta2 Metadata model, which has no native_metadata yet."""
    return MetadataV1Beta2(
        data_object_size=metadata.data_object_size,
        last_modified_timestamp=metadata.last_modified_timestamp.isoformat(),
    )


def _response_metadata(metadata, native_metadata_support_scope: Optional[str], backend, first_class: bool) -> MetadataV1Beta2:
    """The Metadata a response reports: the v1beta2 model for v1beta2 (first_class), else the full model."""
    if first_class:
        return _metadata_model_v1beta2(metadata)
    return _metadata_model(metadata, native_metadata_support_scope=native_metadata_support_scope, backend=backend)


def _metadata_header_value(metadata: MetadataV1Beta2) -> str:
    """Serialize Metadata as an ASCII-safe JSON header value."""
    return json.dumps(metadata.model_dump(mode="json"), separators=(",", ":"), ensure_ascii=True)


def _encode_address_for_header(address: str) -> str:
    """Percent-encode a resource address so it survives being put in an HTTP header.

    Starlette encodes header values as Latin-1, so a raw address containing any non-Latin-1 character -- an
    object named "\u6587\u4ef6.usd", say -- raises UnicodeEncodeError and turns a Stat or a body
    ReadFromAddress into a 500. The metadata header dodges this with ensure_ascii=True on its JSON; an address
    is a URL, so it dodges it the way a URL does, the same quoting the redirect-URL code already applies.

    The reserved delimiters that make the address parseable are left alone -- the scheme separator, the path
    separators and the ";" that introduces the version suffix -- so an ASCII address is returned byte for
    byte and only the characters that cannot travel in a header are escaped.
    """
    return urllib.parse.quote(address, safe="/:;@$&+,=~*'()!-._")


def if_match_satisfied(current_etag: str, if_match: str) -> bool:
    """Whether an if_match_* query value matches the current etag.

    The parameter carries exactly one etag, quotes included, as the service reported it, and matches only when it
    is byte-for-byte the current one: it has none of the list, "*" or weak-tag forms of the standard If-Match.
    """
    return if_match == current_etag


def _address_headers(backend, encoded_identity: str, headers: Dict[str, Any]) -> Dict[str, Any]:
    """Add the plain and versioned address headers to a header dict.

    The plain address is what a later write/delete/move must be given; the versioned one names the exact
    instance and is only emitted where the backend actually has a version for it. Both are percent-encoded;
    see _encode_address_for_header().
    """
    plain, versioned, _ = addresses_and_etag(backend, encoded_identity)
    headers[RESOURCE_ADDRESS_HEADER] = _encode_address_for_header(plain)
    if versioned:
        headers[VERSIONED_RESOURCE_ADDRESS_HEADER] = _encode_address_for_header(versioned)
    return headers


def _read_by_identity_headers(resource_identity: str, metadata: Metadata) -> Dict[str, Any]:
    """Response headers for the by-identity read, which only v1alpha and v1beta serve."""
    return {
        "x-nvidia-omniverse-storage-metadata": _metadata_header_value(metadata),
        "x-nvidia-omniverse-storage-resource-identity": resource_identity,
    }


def addresses_and_etag(backend, encoded_identity: str) -> tuple[str, Optional[str], str]:
    """Return (plain address, versioned address or None, etag) for an opaque resource identity.

    The plain address is what a later write/delete/move must be given; the versioned one names the exact
    instance and is what makes address+etag a replacement for the identity. address_from_identity() strips the
    version suffix; the versioned one is None on storage without versions (see versioned_resource_address()).
    """
    # A content-path identity (FileFolder.List, the Stat fallback) means "whatever the address holds now": derive
    # the pair from the version it currently denotes, or the etag would match no conditional operation.
    resolve = getattr(backend, "current_version_identity", None)
    version_identity = resolve(encoded_identity) if resolve is not None else encoded_identity
    plain = backend.address_from_identity(version_identity)
    return plain, versioned_resource_address(backend, version_identity), _etag_for_identity(version_identity)


def _resource_info(
    backend, encoded_identity: str, metadata, native_metadata_support_scope: str, first_class: bool
) -> Union[ResourceInfo, ResourceInfoV1Beta2]:
    """The ResourceInfo of one exact version, given its identity and backend metadata.

    v1beta2 (first_class) answers with the address+etag ResourceInfo and the v1beta2 Metadata, which has no
    native_metadata; v1alpha and v1beta answer with the identity and the full Metadata.
    """
    if not first_class:
        return ResourceInfo(
            resource_identity=encoded_identity,
            metadata=_metadata_model(metadata, native_metadata_support_scope=native_metadata_support_scope, backend=backend),
        )
    address, versioned, etag = addresses_and_etag(backend, encoded_identity)
    return ResourceInfoV1Beta2(
        metadata=_metadata_model_v1beta2(metadata),
        resource_address=address,
        versioned_resource_address=versioned,
        etag=etag,
    )


async def _resource_info_for_identity(
    backend, encoded_identity: str, native_metadata_support_scope: str, first_class: bool = True
) -> Union[ResourceInfo, ResourceInfoV1Beta2]:
    """Build a ResourceInfo bound to one exact version, given its identity (see _resource_info()).

    Callers that have just created a version use this rather than re-statting the address: a re-stat resolves head,
    which under a concurrent writer describes the other writer's version and hands the client an etag that guards
    content it never wrote.
    """
    stat = await asyncio.to_thread(backend.stat_identity, encoded_identity)
    return _resource_info(backend, encoded_identity, stat.metadata, native_metadata_support_scope, first_class)


def _parse_native_metadata_header(header_value: Optional[str]) -> Dict[str, Any]:
    try:
        return parse_rest_native_metadata_header(header_value)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


def _validate_and_gate_native_metadata_for_write(
    resource_address: str,
    native_metadata: Dict[str, Any],
    backend,
) -> Dict[str, Any]:
    try:
        return validate_and_gate_native_metadata_for_write(resource_address, native_metadata, backend=backend)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except NativeMetadataUnsupportedError as e:
        raise HTTPException(status_code=501, detail=str(e)) from e


def _raise_on_native_metadata_support_query_not_authorized(resource_address: str, backend) -> None:
    status_ = classify_native_metadata_support_address(resource_address, backend=backend)
    if status_ == NativeMetadataSupportAddressStatus.OK:
        return
    if status_ in (
        NativeMetadataSupportAddressStatus.INVALID_ADDRESS,
        NativeMetadataSupportAddressStatus.VERSION_ADDRESS,
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid native metadata support query address: {resource_address}",
        )
    if status_ == NativeMetadataSupportAddressStatus.PERMISSION_DENIED:
        raise HTTPException(
            status_code=403,
            detail=f"Permission denied for native metadata support query address: {resource_address}",
        )


enumerate_root_route_params: Dict[str, Any] = {
    "path": "/data-objects",
    "responses": {
        status.HTTP_200_OK: {
            "description": "Success response.",
        },
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}},
    },
    "include_in_schema": False,
    "methods": ["GET"],
}


async def enumerate_root() -> EnumerateResponse:
    """Enumerate all data objects starting from the root.

    Special case of enumerate_() for the root directory, required because
    path parameters don't match empty strings in FastAPI routing.

    Returns:
        EnumerateResponse with recursive listing of all files

    See Also:
        enumerate_() for the main implementation
    """
    return await enumerate_("")


enumerate_route_params: Dict[str, Any] = {
    "path": "/data-objects/{resource_address:path}",
    "responses": {
        status.HTTP_200_OK: {
            "description": "Success response.",
        },
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}},
    },
    "methods": ["GET"],
}


async def enumerate_(
    resource_address: RESOURCE_ADDRESS_TYPE,
    max_page_size: Annotated[Optional[int], WithJsonSchema(MAX_PAGE_SIZE_SCHEMA)] = 1000,
    continuation_handle: PAGE_HANDLE_TYPE = None,
) -> EnumerateResponse:
    """_enumerate() for v1alpha and v1beta: AddressInfo entries, without the v1beta2-only etag and versioned address."""
    return await _enumerate(resource_address, max_page_size, continuation_handle, first_class=False)


async def enumerate_beta2(
    resource_address: RESOURCE_ADDRESS_TYPE,
    # No declared default, as the specification declares none: an unset page size means the service's choice.
    max_page_size: Annotated[Optional[int], WithJsonSchema(MAX_PAGE_SIZE_SCHEMA)] = None,
    continuation_handle: PAGE_HANDLE_TYPE = None,
) -> EnumerateResponseV1Beta2:
    """_enumerate() for v1beta2: ResourceInfo entries, with the etag, versioned address and v1beta2 Metadata."""
    return cast(EnumerateResponseV1Beta2, await _enumerate(resource_address, max_page_size, continuation_handle, first_class=True))


async def _enumerate(
    resource_address: str,
    max_page_size: Optional[int],
    continuation_handle: Optional[str],
    # v1beta2 only: report each entry as a ResourceInfo, with the etag, versioned address and v1beta2 Metadata.
    first_class: bool,
) -> EnumerateResponse:
    """Recursively enumerate all data objects under a resource address.

    Unlike list() which returns immediate children, enumerate() recursively
    traverses the entire directory tree and returns all data objects (files)
    found under the specified address. Folders are not included in results.

    Args:
        resource_address: Root address to enumerate from
        max_page_size: Maximum items per page (default 1000)
        continuation_handle: Token from previous page

    Returns:
        EnumerateResponse containing:
        - items: List of AddressInfo objects with address and metadata
        - next_continuation_handle: Token for next page, or None if complete

    Raises:
        HTTPException(400): If enumerating a versioned address
        HTTPException(404): If address doesn't exist or points to a file
        HTTPException(500): On internal errors

    Note:
        This is a recursive operation that can be expensive for large directory
        trees. Consider using list() or liststat() if you only need immediate
        children. Directories are silently skipped during enumeration.

    Example:
        Enumerating 'folder1' with subfolders returns all files:
        - folder1/file1.txt
        - folder1/subfolder1/file2.txt
        - folder1/subfolder1/subfolder2/file3.txt
    """
    # Run blocking backend calls in thread pool to avoid blocking event loop
    backend = get_backend()
    if await asyncio.to_thread(backend.is_version_address, resource_address):
        raise HTTPException(status_code=400, detail="Cannot enumerate versioned addresses")
    if not await asyncio.to_thread(backend.exists, resource_address):
        raise HTTPException(status_code=404, detail="Resource address not found")
    if await asyncio.to_thread(backend.is_file, resource_address):
        raise HTTPException(status_code=404, detail="Cannot enumerate file addresses")

    start_index = int(continuation_handle) if continuation_handle else 0
    page_size = max_page_size if max_page_size is not None else 1000

    # Request one extra item to accurately detect if more pages exist
    # Run enumerate in thread pool since it's a generator of blocking operations
    def _enumerate_page() -> tuple[List[Union[AddressInfo, ResourceInfoV1Beta2]], bool]:
        # Paginate on the raw backend items, not on the converted entries: an item left out below still occupies
        # a backend index, so counting only kept entries would end the enumeration early or skip items.
        entries: List[Union[AddressInfo, ResourceInfoV1Beta2]] = []
        raw_count = 0
        for entry_batch in backend.enumerate(resource_address, start_index=start_index, limit=page_size + 1):
            for item in entry_batch:
                raw_count += 1
                if raw_count > page_size:
                    # The lookahead item only tells whether another page exists; it belongs to the next page.
                    continue
                if item.metadata is None:
                    continue
                if not first_class:
                    metadata = _metadata_model(item.metadata, native_metadata_support_scope=item.resource_address, backend=backend)
                    entries.append(AddressInfo(resource_address=item.resource_address, metadata=metadata))
                    continue
                try:
                    identity = item.resource_identity or backend.create_identity_from_resource_address(item.resource_address)
                    _, versioned, etag = addresses_and_etag(backend, identity)
                except (FileNotFoundError, NoVersionFoundException):
                    # Removed, or still being written, between listing and describing it: a v1beta2 entry needs
                    # an etag, so the object is left out rather than failing the whole page.
                    continue
                entries.append(
                    ResourceInfoV1Beta2(
                        resource_address=item.resource_address,
                        metadata=_metadata_model_v1beta2(item.metadata),
                        etag=etag,
                        versioned_resource_address=versioned,
                    )
                )
        return entries, raw_count > page_size

    entries, has_more = await asyncio.to_thread(_enumerate_page)

    next_handle = str(start_index + page_size) if has_more else None
    if first_class:
        return EnumerateResponseV1Beta2(items=cast(List[ResourceInfoV1Beta2], entries), next_continuation_handle=next_handle)
    return EnumerateResponse(items=cast(List[AddressInfo], entries), next_continuation_handle=next_handle)


stat_route_params: Dict[str, Any] = {
    "path": "/by-address/{resource_address:path}",
    "status_code": status.HTTP_204_NO_CONTENT,
    "responses": {
        status.HTTP_204_NO_CONTENT: {
            "description": "Success response.",
            "headers": _METADATA_HEADERS_SPEC,
        },
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}},
    },
    "methods": ["HEAD"],
}


async def stat_(resource_address: RESOURCE_ADDRESS_TYPE) -> Response:
    """_stat() for v1alpha and v1beta, without the v1beta2-only headers."""
    return _without_v1beta2_headers(await _stat(resource_address, first_class=False))


async def stat_beta2(resource_address: RESOURCE_ADDRESS_TYPE) -> Response:
    """_stat() for v1beta2: the metadata header carries the v1beta2 Metadata, and there is no identity header."""
    return _without_identity_header(await _stat(resource_address, first_class=True))


async def _stat(
    resource_address: str,
    # v1beta2 only: report the v1beta2 Metadata, without native_metadata, in the metadata header.
    first_class: bool,
) -> Response:
    """Get metadata for a data object without downloading it.

    Returns metadata (size, modification time, resource identity) for a file
    in response headers without transferring the file content. Similar to
    HTTP HEAD request.

    Args:
        resource_address: Address of the file to stat

    Returns:
        Response with status 204 (No Content) and headers:
        - x-nvidia-omniverse-storage-metadata: JSON-encoded Metadata object
        - x-nvidia-omniverse-storage-resource-identity: Unique version identifier

    Raises:
        HTTPException(400): If resource address is invalid
        HTTPException(404): If file not found or is a directory
        HTTPException(403): If permission denied

    Note:
        This is more efficient than GET when you only need metadata.
        Use this to check if a file exists and get its current version.
    """
    backend = get_backend()
    if not await asyncio.to_thread(backend.is_address_valid, resource_address):
        raise HTTPException(status_code=400, detail="Invalid resource address")
    try:
        if not await asyncio.to_thread(backend.exists, resource_address):
            raise HTTPException(status_code=404, detail="Resource address not found")
        info = await asyncio.to_thread(backend.stat, resource_address)
        metadata = _response_metadata(info.metadata, resource_address, backend, first_class)
        identity = await asyncio.to_thread(backend.create_identity_from_resource_address, resource_address)
        return JSONResponse(
            status_code=204,
            content=None,
            headers=_address_headers(
                backend,
                identity,
                {
                    "x-nvidia-omniverse-storage-metadata": _metadata_header_value(metadata),
                    "x-nvidia-omniverse-storage-resource-identity": identity,
                    ETAG_HEADER: (_etag_for_identity(identity)),
                },
            ),
        )
    except (FileNotFoundError, IsADirectoryError) as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


read_from_address_route_params: Dict[str, Any] = {
    "path": "/by-address/{resource_address:path}",
    "responses": {
        status.HTTP_200_OK: {
            "description": "Successful response containing data object content.",
            "headers": _METADATA_HEADERS_SPEC,
            "content": {
                CONTENT_TYPE_APPLICATION_OCTET_STREAM: {},
            },
        },
        status.HTTP_300_MULTIPLE_CHOICES: {
            "description": "Redirect to a HTTP download location.",
            "content": {
                CONTENT_TYPE_APPLICATION_JSON: {
                    "schema": ReadResponse.model_json_schema(),
                },
            },
        },
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}},
    },
    "response_class": StreamingResponse,  # The default response (200) is an application/octet-stream, not json.
    "methods": ["GET"],
}


async def read_from_address(
    resource_address: RESOURCE_ADDRESS_TYPE,
    download_preference: Annotated[Optional[str], WithJsonSchema(DOWNLOAD_PREFERENCE_SCHEMA)] = None,
):
    """_read_from_address() for v1alpha and v1beta: no if-match header, and without the v1beta2-only headers."""
    return _without_v1beta2_headers(
        await _read_from_address(resource_address, download_preference=download_preference, if_match_etag=None, first_class=False)
    )


async def read_beta2(
    resource_address: RESOURCE_ADDRESS_TYPE,
    download_preference: Annotated[Optional[str], WithJsonSchema(DOWNLOAD_PREFERENCE_SCHEMA)] = None,
    if_match_etag: IF_MATCH_ETAG_QUERY = None,
):
    """_read_from_address() for v1beta2: the if-match header, the v1beta2 Metadata in the metadata header, no identity header."""
    return _without_identity_header(
        await _read_from_address(resource_address, download_preference=download_preference, if_match_etag=if_match_etag, first_class=True)
    )


async def _read_from_address(
    resource_address: str,
    download_preference: Optional[str],
    if_match_etag: Optional[str],
    # v1beta2 only: report the v1beta2 Metadata, without native_metadata, in the metadata header.
    first_class: bool,
):
    """Download a data object by its resource address.

    Downloads the current (latest) version of a file at the given address.
    Supports two download methods:
    - body: File content in response body (HTTP 200)
    - redirect: HTTP 300 redirect to a different download URL

    Args:
        resource_address: Address of the file to download
        download_preference: Preferred download method (\"body\" or \"redirect\")
                           If None, defaults to \"body\"

    Returns:
        - If preference is \"body\": StreamingResponse with file content
        - If preference is \"redirect\": JSONResponse (300) with ReadResponse

    Response Headers (for body mode):
        - x-nvidia-omniverse-storage-metadata: File metadata (size, mtime)
        - x-nvidia-omniverse-storage-resource-identity: Version identifier

    Raises:
        HTTPException(400): If address invalid, preference invalid, or is a directory
        HTTPException(403): If permission denied
        HTTPException(404): If file not found

    Note:
        To download a specific version, use read() with resource_identity instead.
        This always returns the current/latest version at the address.
    """
    backend = get_backend()
    if not await asyncio.to_thread(backend.is_address_valid, resource_address):
        raise HTTPException(status_code=400, detail="Invalid resource address")

    try:
        if await asyncio.to_thread(backend.is_dir, resource_address):
            error_code_to_use = 404 if backend.folder_mode() == FolderMode.HYBRID else 400
            raise HTTPException(
                status_code=error_code_to_use, detail="Resource address is folder, can't be read. No object found at that address"
            )
        # v1: optionally pin the read to an exact instance via if_match_etag. Evaluated before the stat, so a
        # missing object answers the precondition (412) instead of falling through to the unconditional-read
        # 404: the caller asked whether this address still holds exactly version E, and it does not. Delete
        # answers the same question the same way, and the published 412 contract says so explicitly.
        if_match_etag = reject_empty_if_match(if_match_etag)
        pinned_identity = await raise_on_if_match_mismatch(resource_address, if_match_etag) if if_match_etag else None
        if pinned_identity is not None:
            # A conditional read is pinned to the checked instance, so its metadata must come from that
            # instance too. Re-statting the address resolves head, and a concurrent overwrite would pair the
            # pinned bytes and etag with the other version's size and native metadata. gRPC already does this.
            identity = pinned_identity
            info = await asyncio.to_thread(backend.stat_identity, identity)
        else:
            info = await asyncio.to_thread(backend.stat, resource_address)
            identity = await asyncio.to_thread(backend.create_identity_from_resource_address, resource_address)
        metadata = _response_metadata(info.metadata, resource_address, backend, first_class)
        await asyncio.to_thread(backend.check_read_permission_on_address, resource_address)
        current_etag = _etag_for_identity(identity)
        headers = _address_headers(
            backend,
            identity,
            {
                "x-nvidia-omniverse-storage-metadata": _metadata_header_value(metadata),
                "x-nvidia-omniverse-storage-resource-identity": identity,
                ETAG_HEADER: (current_etag),
            },
        )
        # v1: when if_match_etag is set, serve the exact checked version by identity so a concurrent write after
        # the check cannot change the bytes the client receives (the headers already describe that version).
        pin_to_identity = pinned_identity is not None

        def body_source():
            stream = backend.read_from_identity(identity) if pin_to_identity else backend.read_from_address(resource_address)
            # Open the file and read the first chunk now, while a FileNotFoundError (the object went away after it
            # was checked and described) can still become a 404; once the response has started it cannot.
            first_chunk = next(stream, None)

            def replay():
                if first_chunk is not None:
                    yield first_chunk
                yield from stream

            return replay()

        if download_preference == "body" or download_preference is None:
            return StreamingResponse(
                await asyncio.to_thread(body_source),
                media_type="application/octet-stream",
                headers=headers,
            )
        elif download_preference == "redirect":
            # Try to use redirect if backend supports it
            try:
                if pin_to_identity:
                    url = await asyncio.to_thread(backend.construct_redirect_url_for_identity, identity, REDIRECT_HOST, REDIRECT_PORT)
                else:
                    url = await asyncio.to_thread(backend.construct_redirect_url, resource_address, REDIRECT_HOST, REDIRECT_PORT)
                redirect_data = ReadResponse(redirect_target_url=url, additional_headers={})
                return JSONResponse(content=redirect_data.model_dump(), status_code=300)
            except (NotImplementedError, AttributeError):
                # Backend doesn't support redirects (e.g., Nucleus), fall back to body download
                return StreamingResponse(
                    await asyncio.to_thread(body_source),
                    media_type="application/octet-stream",
                    headers=headers,
                )
        else:
            raise HTTPException(
                status_code=400,
                detail=f"Download preference invalid: {download_preference}",
            )
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (PermissionError, IsADirectoryError) as e:
        raise HTTPException(status_code=403, detail=str(e))


read_route_params: Dict[str, Any] = {
    "path": "/by-identity/{resource_identity:path}",
    "responses": {
        status.HTTP_200_OK: {
            "description": "Successful response containing data object content.",
            "headers": _METADATA_HEADERS_SPEC,
            "content": {
                CONTENT_TYPE_APPLICATION_OCTET_STREAM: {},
            },
        },
        status.HTTP_300_MULTIPLE_CHOICES: {
            "description": "Redirect to a HTTP download location.",
            "content": {
                CONTENT_TYPE_APPLICATION_JSON: {
                    "schema": ReadResponse.model_json_schema(),
                },
            },
        },
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}},
    },
    "response_class": StreamingResponse,  # The default response (200) is an application/octet-stream, not json.
    "methods": ["GET"],
}


async def read(
    resource_identity: RESOURCE_IDENTITY_TYPE,
    download_preference: Annotated[Optional[str], WithJsonSchema(DOWNLOAD_PREFERENCE_SCHEMA)] = None,
):
    """_read() for v1alpha and v1beta. v1beta2 has no read by identity."""
    return await _read(resource_identity, download_preference)


async def _read(
    resource_identity: str,
    download_preference: Optional[str],
):
    """Download a specific version of a data object by its resource identity.

    Downloads a specific, immutable version of a file using its resource identity
    (version identifier). Unlike read_from_address() which gets the latest version,
    this always returns the exact version specified.

    Args:
        resource_identity: Unique identifier for a specific file version
        download_preference: Download method (\"body\" or \"redirect\", default \"body\")

    Returns:
        - If \"body\": StreamingResponse with file content (HTTP 200)
        - If \"redirect\": JSONResponse with redirect URL (HTTP 300)

    Response Headers (for body mode):
        - x-nvidia-omniverse-storage-metadata: File metadata
        - x-nvidia-omniverse-storage-resource-identity: Same as input identity

    Raises:
        HTTPException(400): If identity is invalid or malformed
        HTTPException(403): If permission denied or is a directory
        HTTPException(404): If version not found

    Note:
        Resource identities are immutable - they always point to the same content.
        This makes them suitable for caching and content-addressed storage.
    """
    backend = get_backend()
    decoded_identity = urllib.parse.unquote_plus(resource_identity)

    # Use the backend's stat_identity to validate and get metadata
    try:
        info = await asyncio.to_thread(backend.stat_identity, decoded_identity)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (PermissionError, IsADirectoryError) as e:
        raise HTTPException(status_code=403, detail=str(e))

    support_scope = response_support_scope_for_identity(decoded_identity, info.metadata, backend=backend)
    metadata = _metadata_model(info.metadata, native_metadata_support_scope=support_scope, backend=backend)

    if download_preference == "body" or download_preference is None:
        # Use backend's read_from_identity method
        try:
            content_generator = await asyncio.to_thread(lambda: list(backend.read_from_identity(decoded_identity)))
        except (ValueError, FileNotFoundError) as e:
            raise HTTPException(status_code=404, detail=str(e))
        except (PermissionError, IsADirectoryError) as e:
            raise HTTPException(status_code=403, detail=str(e))

        headers = _read_by_identity_headers(resource_identity, metadata)

        async def generate():
            for chunk in content_generator:
                yield chunk

        return StreamingResponse(
            generate(),
            media_type="application/octet-stream",
            headers=headers,
        )
    elif download_preference == "redirect":
        # Check if backend supports redirect downloads
        if backend.supports_redirect_download():
            try:
                url = backend.construct_redirect_url_for_identity(decoded_identity, REDIRECT_HOST, REDIRECT_PORT)
                redirect_data = ReadResponse(redirect_target_url=url, additional_headers={})
                return JSONResponse(content=redirect_data.model_dump(), status_code=300)
            except (ValueError, OSError, NotImplementedError) as e:
                raise HTTPException(status_code=500, detail=f"Failed to construct redirect URL: {e}")
        else:
            # Backend doesn't support redirects, fall back to body download
            try:
                content_generator = await asyncio.to_thread(lambda: list(backend.read_from_identity(decoded_identity)))
            except (ValueError, FileNotFoundError) as e:
                raise HTTPException(status_code=404, detail=str(e))
            except (PermissionError, IsADirectoryError) as e:
                raise HTTPException(status_code=403, detail=str(e))

            headers = _read_by_identity_headers(resource_identity, metadata)

            async def generate():
                for chunk in content_generator:
                    yield chunk

            return StreamingResponse(
                generate(),
                media_type="application/octet-stream",
                headers=headers,
            )
    else:
        raise HTTPException(
            status_code=400,
            detail=f"Download preference invalid: {str(download_preference)}",
        )


get_upload_options_route_params: Dict[str, Any] = {
    "path": "/upload-options/by-address/{resource_address:path}",
    "responses": {status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}}},
    "methods": ["GET"],
}


native_metadata_support_route_params: Dict[str, Any] = {
    "path": "/native-metadata-support/{resource_address:path}",
    "response_model": NativeMetadataSupportResponse,
    "responses": {
        status.HTTP_400_BAD_REQUEST: {"description": "Malformed or unsupported resource address for a write target."},
        status.HTTP_403_FORBIDDEN: {"description": "Permission denied for a write-equivalent capability check."},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}},
    },
    "methods": ["GET"],
}


read_only_route_params: Dict[str, Any] = {
    "path": "/is-read-only/{resource_address:path}",
    "response_model": IsReadOnlyResponse,
    "responses": {
        status.HTTP_400_BAD_REQUEST: {"description": "Resource address is not served by this service."},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}},
    },
    "methods": ["GET"],
}


def _abort_if_read_only(operation_name: str = "This operation") -> None:
    """Reject a mutating REST operation when the backend is served read-only.

    Read-only reflects storage state rather than a per-principal permission, so it maps
    to HTTP 412 Precondition Failed (the REST counterpart of gRPC FAILED_PRECONDITION),
    consistently with the central backend enforcement.
    """
    if backend_is_read_only():
        raise HTTPException(status_code=412, detail=f"{operation_name} is not allowed: the storage is read-only.")


async def is_read_only(resource_address: RESOURCE_ADDRESS_TYPE) -> IsReadOnlyResponse:
    """Query whether the given resource address is read-only."""
    if not _is_served_resource_address(resource_address):
        raise HTTPException(status_code=400, detail=f"Resource address is not served by this service: {resource_address}")
    return IsReadOnlyResponse(is_read_only=backend_is_read_only())


async def get_native_metadata_support(resource_address: RESOURCE_ADDRESS_TYPE) -> NativeMetadataSupportResponse:
    """Query native metadata support for a resource address."""
    backend = get_backend()
    _raise_on_native_metadata_support_query_not_authorized(resource_address, backend)
    return NativeMetadataSupportResponse(
        supports_native_metadata=await asyncio.to_thread(
            effective_native_metadata_support,
            resource_address,
            backend,
        )
    )


async def get_upload_options(
    resource_address: RESOURCE_ADDRESS_TYPE,
) -> UploadOptionsResponse:
    """Get recommended upload methods based on file size.

    Returns recommended upload strategies for different file size ranges.
    Clients can use this to determine the most efficient upload method.

    For Nucleus backend: Only body upload is supported.
    For Filesystem backend: body, redirect, and multipart are supported.

    Args:
        resource_address: Destination address for the upload

    Returns:
        UploadOptionsResponse with write_type_intervals based on backend:

        Filesystem backend:
        - 0-1KB: Use \"body\" (direct upload in request body)
        - 1KB-1MB: Use \"redirect\" (upload to separate endpoint)
        - 1MB+: Use \"multipart\" (split into multiple parts)

        Nucleus backend:
        - All sizes: Use \"body\"

    Raises:
        HTTPException(400): If address is a versioned address

    Note:
        These are recommendations, not requirements. Clients can choose
        a different method if needed. The thresholds are tuned for this
        implementation and may differ in other storage services.
    """
    backend = get_backend()
    if await asyncio.to_thread(backend.is_version_address, resource_address):
        raise HTTPException(400, "Versioned resource addresses cannot be written to")

    # Check if backend supports redirects and multipart uploads
    supports_redirects = False
    try:
        # Try to check if construct_redirect_url is implemented
        await asyncio.to_thread(backend.construct_redirect_url, "test://test", "http://localhost", 8011)
        supports_redirects = True
    except (NotImplementedError, AttributeError, ValueError):
        # ValueError is raised if the test URL scheme doesn't match the backend's scheme
        supports_redirects = False

    if supports_redirects:
        # Filesystem backend - supports body, redirect, and multipart
        return UploadOptionsResponse(
            write_type_intervals=[
                WriteTypeInterval(
                    minimum_data_object_size=0,
                    maximum_data_object_size=1024,
                    preferred_upload_method=UploadPreference.body,
                ),
                WriteTypeInterval(
                    minimum_data_object_size=1024,
                    maximum_data_object_size=1024 * 1024,
                    preferred_upload_method=UploadPreference.redirect,
                ),
                WriteTypeInterval(
                    minimum_data_object_size=1024 * 1024,
                    maximum_data_object_size=pow(2, 53),
                    preferred_upload_method=UploadPreference.multipart,
                ),
            ]
        )
    else:
        # Nucleus or other backends - only support body upload
        return UploadOptionsResponse(
            write_type_intervals=[
                WriteTypeInterval(
                    minimum_data_object_size=0,
                    maximum_data_object_size=pow(2, 53),
                    preferred_upload_method=UploadPreference.body,
                ),
            ]
        )


def raise_with_status(error: BaseException, table) -> NoReturn:
    """Raise the HTTPException the shared table gives the error; re-raise an error the table does not cover."""
    status = error_status(error, table)
    if status is None:
        raise error
    raise HTTPException(status_code=status.http_status, detail=str(error)) from error


async def raise_if_destination_is_folder(destination_resource_address: str, fail_if_exists: bool) -> None:
    """The early answer for a v1beta2 copy or move onto a folder, before the etag pre-checks: folder_destination_error()
    decides, FOLDER_DESTINATION_ERRORS gives the status. The backend applies the same rule under its write lock."""
    error = await asyncio.to_thread(folder_destination_error, get_backend(), destination_resource_address, fail_if_exists)
    if error is not None:
        raise_with_status(error, FOLDER_DESTINATION_ERRORS)


async def raise_if_legacy_destination_is_folder(destination_resource_address: str) -> None:
    """The deprecated v1alpha copy and move keep answering a folder destination with 400, as copy did before the
    backend refused it with IsADirectoryError / FileExistsError. Same rule, folder_destination_error()."""
    if await asyncio.to_thread(folder_destination_error, get_backend(), destination_resource_address, False) is not None:
        raise HTTPException(400, detail=f"Cannot write to folder addresses: {destination_resource_address}")


def raise_on_previous_version_not_latest(resource_address: str, previous_version: str):
    """Validate that a specified version is still the latest version.

    This implements optimistic concurrency control for write operations. When
    a client specifies a previous_version (expected current state), this
    function verifies that version is still the latest. If not, it raises
    HTTPException with PRECONDITION_FAILED, preventing lost updates.

    Args:
        resource_address: Storage API resource address to check.
        previous_version: Encoded identity string of the expected latest version.

    Raises:
        HTTPException(412): If:
            - The specified version is not the latest version
            - No version exists at the resource address

    Note:
        This is used in Write, Delete, Copy, and Move operations to ensure
        the client's view of the resource state is current.
    """
    try:
        if not get_backend().is_version_latest(resource_address, previous_version):
            raise HTTPException(412, detail="specified previous version is not latest version")
    except FileNotFoundError:
        raise HTTPException(412, detail="specified previous version, but no version found")


def reject_empty_if_match(if_match_etag: Optional[str], field_name: str = "if_match_etag") -> Optional[str]:
    """Return the supplied if-match etag, rejecting an explicitly empty one with 400.

    Presence, not truthiness. A caller that sends the header with an empty value meant the operation to be
    conditional and supplied nothing to condition on; treating that as "absent" would silently turn a
    conditional write or delete into an unconditional one. if_match_source_etag already rejects the empty
    string this way; this keeps the rest of the surface consistent with it, and with gRPC.
    """
    if if_match_etag is None:
        return None
    if not if_match_etag:
        raise HTTPException(400, detail=f"{field_name} must not be empty; omit it to perform the operation unconditionally")
    return if_match_etag


async def raise_on_if_match_mismatch(resource_address: str, if_match_etag: str) -> str:
    """Address+etag optimistic-locking check: raise 412 unless the ETag currently at resource_address matches
    if_match_etag. REST counterpart of the gRPC abort_on_if_match_mismatch. The blocking stat runs off the event
    loop. Returns the current identity so callers can pin subsequent operations to the checked version."""
    backend = get_backend()
    try:
        current_identity = (await asyncio.to_thread(backend.stat, resource_address)).resource_identity
    except FileNotFoundError:
        raise HTTPException(412, detail="if_match_etag was specified, but no object was found at the address")
    except PermissionError as e:
        # stat() raises more than FileNotFoundError; without these the caller sees 500 for a read-denied source
        # or a foreign-scheme address, where the same request without a precondition returns 403 / 400.
        # The OS message is "[Errno 13] Permission denied: <server path>", so report the address the caller
        # already knows and keep the server's filesystem layout in the log.
        logger.info("if_match precondition denied on %s: %s", resource_address, e)
        raise HTTPException(403, detail=f"permission denied on {resource_address}") from e
    except IsADirectoryError as e:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND if backend.folder_mode() == FolderMode.HYBRID else status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except ValueError as e:
        raise HTTPException(400, detail=str(e)) from e
    if not if_match_satisfied(_etag_for_identity(current_identity), if_match_etag):
        raise HTTPException(412, detail="if_match_etag does not match the current etag at the resource address")
    return current_identity


async def matched_if_match_etag(resource_address: str, if_match: str) -> str:
    """Pre-check an if-match etag and return the current etag it matched, for the backend to re-check at commit."""
    return _etag_for_identity(await raise_on_if_match_mismatch(resource_address, if_match))


def generate_upload_part_properties(upload_id: str, part_number: str, resource_address: str) -> WriteRedirectProperties:
    """Generate redirect properties for uploading a multipart part.

    Creates a WriteRedirectProperties object with the URL and headers needed
    for a client to upload one part of a multipart upload.

    Args:
        upload_id: Unique identifier for this multipart upload session.
        part_number: Sequential number of this part (zero-based).
        resource_address: Destination resource address.

    Returns:
        WriteRedirectProperties containing:
        - redirect_target_url: URL where client should POST the part data
        - method: \"post\"
        - additional_headers: Headers client must include
        - completion_header_names: Headers to collect from response

    Note:
        The completion_header_names (\"x-nvidia-storage-part-receipt\") carry an
        opaque receipt per part. Completion checks it against the part the service
        stored for the session; the client never names a file to assemble.
    """
    backend = get_backend()
    redirect_props = backend.construct_upload_part_redirect(upload_id, int(part_number), resource_address, REDIRECT_HOST, REDIRECT_PORT)
    headers: List[HTTPHeader] = [HTTPHeader(name=h[0], value=h[1]) for h in redirect_props["additional_headers"]]
    return WriteRedirectProperties(
        method="post",
        redirect_target_url=redirect_props["redirect_target_url"],
        completion_header_names=redirect_props["completion_header_names"],
        additional_headers=headers,
    )


write_route_params: Dict[str, Any] = {
    "path": "/by-address/{resource_address:path}",
    "status_code": 201,
    "response_model": ResourceInfo,
    "responses": {
        status.HTTP_201_CREATED: {
            "description": "Successful response containing data object content.",
        },
        status.HTTP_300_MULTIPLE_CHOICES: {
            "description": "Service wants client to redirect HTTP write operation somewhere else.",
            "content": {
                CONTENT_TYPE_APPLICATION_JSON: {},
            },
        },
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}},
    },
    "methods": ["PUT"],
}


async def write(
    resource_address: RESOURCE_ADDRESS_TYPE,
    request: Request,
    data_object_size: Annotated[int, WithJsonSchema({"type": "integer", "format": "int64"})],
    previous_version: Optional[Annotated[str, WithJsonSchema({"maxLength": 4096})]] = None,
    upload_preference: Annotated[Optional[str], WithJsonSchema(UPLOAD_PREFERENCE_SCHEMA)] = None,
    fail_if_exists: OPTIONAL_BOOL_TYPE = None,
    native_metadata_header: Annotated[
        Optional[str],
        Header(alias=OV_STORAGE_NATIVE_METADATA_HEADER),
    ] = None,
) -> JSONResponse:
    """Upload a new version of a data object using the v1alpha surface (native metadata, no if-match header)."""
    return await _write(
        resource_address,
        request,
        data_object_size=data_object_size,
        previous_version=previous_version,
        upload_preference=upload_preference,
        fail_if_exists=fail_if_exists,
        native_metadata_header=native_metadata_header,
    )


async def write_beta2(
    resource_address: RESOURCE_ADDRESS_TYPE,
    request: Request,
    data_object_size: Annotated[int, WithJsonSchema({"type": "integer", "format": "int64"})],
    if_match_etag: IF_MATCH_ETAG_QUERY = None,
    upload_preference: Annotated[Optional[str], WithJsonSchema(UPLOAD_PREFERENCE_SCHEMA)] = None,
    fail_if_exists: OPTIONAL_BOOL_TYPE = None,
) -> JSONResponse:
    """Upload a new version of a data object using the v1beta2 surface (the if-match header, ResourceInfo without identity)."""
    return await _write(
        resource_address,
        request,
        data_object_size=data_object_size,
        if_match_etag=if_match_etag,
        upload_preference=upload_preference,
        fail_if_exists=fail_if_exists,
        native_metadata_header=None,
        first_class=True,
    )


async def _write(
    resource_address: str,
    request: Request,
    data_object_size: int,
    previous_version: Optional[str] = None,
    if_match_etag: Optional[str] = None,
    upload_preference: Optional[str] = None,
    fail_if_exists: Optional[bool] = None,
    native_metadata_header: Optional[str] = None,
    # v1beta2 only: the if-match header precondition, and whether to answer with the v1beta2 ResourceInfo.
    first_class: bool = False,
) -> JSONResponse:
    """Upload a new version of a data object.

    Creates a new version at the specified resource address. Supports three
    upload methods with different performance characteristics:

    Upload Methods:
        - \"body\": Upload content directly in request body (HTTP 201)
          Best for: Small files < 1KB

        - \"redirect\": Server returns redirect URL for upload (HTTP 300)
          Best for: Medium files 1KB-1MB
          Client uploads to redirect URL, then calls complete_redirect_upload()

        - \"multipart\": Server initiates multipart upload (HTTP 300)
          Best for: Large files > 1MB
          Client uploads in parts, then calls complete_multipart_upload()

    Args:
        resource_address: Destination address for the new version
        request: FastAPI request (body contains file data for \"body\" mode)
        data_object_size: Size of the data in bytes (required for all modes)
        previous_version: Expected current version for conditional write (optional)
                         If specified, write fails if this isn't the latest version
        upload_preference: Preferred method (\"body\", \"redirect\", \"multipart\")
                          If None, automatically chosen based on data_object_size

    Returns:
        - If \"body\": ResourceInfo with identity and metadata (HTTP 201)
        - If \"redirect\": WriteRedirectResponse with redirect URL (HTTP 300)
        - If \"multipart\": MultipartUploadResponse with upload_id (HTTP 300)

    Raises:
        HTTPException(400): If address invalid or versioned
        HTTPException(403): If permission denied
        HTTPException(412): If previous_version doesn't match current version

    Example (body mode):
        PUT /v1alpha/fileobject/by-address/myfile.txt?data_object_size=123
        Body: <file content>
        Response (201): {\"resource_identity\": \"...\", \"metadata\": {...}}

    Example (multipart mode):
        PUT /v1alpha/fileobject/by-address/largefile.bin?data_object_size=10485760&upload_preference=multipart
        Response (300): {\"multipart\": {\"upload_id\": \"...\", \"first_part_write_redirect\": {...}}}

    Note:
        Versioning is automatic - each write creates a new immutable version.
        Previous versions remain accessible via their resource_identity.
    """
    _abort_if_read_only("Write")
    try:
        # Check if backend supports redirect/multipart uploads
        backend = get_backend()
        supports_redirects = backend.supports_redirect_upload()
        supports_multipart = backend.supports_multipart_upload()

        write_fail_if_exists = bool(fail_if_exists)

        if previous_version is not None and write_fail_if_exists:
            raise HTTPException(
                status_code=400,
                detail="fail_if_exists and previous_version are mutually exclusive",
            )

        # v1beta2: the address+etag optimistic-locking precondition (v1alpha and v1beta pass previous_version
        # instead). Mutually exclusive with fail_if_exists, and applied up-front so it covers body, redirect, and
        # multipart write modes.
        if_match_etag = reject_empty_if_match(if_match_etag)
        if if_match_etag:
            if write_fail_if_exists:
                raise HTTPException(
                    status_code=400,
                    detail="if_match_etag is mutually exclusive with fail_if_exists",
                )
            if not backend.get_optimistic_locking_support().write:
                raise HTTPException(
                    status_code=501,
                    detail=f"Write with if_match_etag is not supported by {type(backend).__name__} backend.",
                )
            # Pre-check, then carry the matched ETag itself to the commit (body, redirect, and multipart), where the
            # backend re-checks it, so the write commits conditionally rather than only pre-checking.
            if_match_etag = await matched_if_match_etag(resource_address, if_match_etag)

        if upload_preference is None:
            if 0 <= data_object_size < 1024:
                # Small file, use chunk method
                upload_preference = "body"
            elif 1024 <= data_object_size < 1024 * 1024:
                # Medium file, use redirect method
                upload_preference = "redirect" if supports_redirects else "body"
            elif data_object_size >= 1024 * 1024:
                # Large file, upload this in parts
                upload_preference = "multipart" if supports_multipart else "body"
            else:
                raise HTTPException(status_code=400, detail="Invalid data size")

        # If client requested redirect/multipart but backend doesn't support it, use body instead
        if not supports_redirects and upload_preference == "redirect":
            upload_preference = "body"
        if not supports_multipart and upload_preference == "multipart":
            upload_preference = "body"

        if previous_version is not None:
            # Check if backend supports optimistic locking for write
            if not backend.get_optimistic_locking_support().write:
                raise HTTPException(
                    status_code=501,
                    detail=f"Write operation with previous_version parameter is not supported by {type(backend).__name__} backend.",
                )
            raise_on_previous_version_not_latest(resource_address, previous_version)

        if write_fail_if_exists and not backend.get_optimistic_locking_support().write_fail_if_exists:
            raise HTTPException(
                status_code=501,
                detail=f"Write operation with fail_if_exists is not supported by {type(backend).__name__} backend.",
            )

        if not await asyncio.to_thread(backend.is_address_valid, resource_address):
            raise HTTPException(status_code=400, detail=f"Invalid resource address: {resource_address}")

        if await asyncio.to_thread(backend.is_version_address, resource_address):
            raise HTTPException(
                status_code=400,
                detail=f"Cannot write to individual version address: {resource_address}",
            )

        try:
            await asyncio.to_thread(backend.check_write_permission_on_address, resource_address)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        native_metadata = _parse_native_metadata_header(native_metadata_header)
        _validate_and_gate_native_metadata_for_write(resource_address, native_metadata, backend)

        if write_fail_if_exists and upload_preference in ("redirect", "multipart"):
            # The redirect path materializes the data via a separate /upload
            # endpoint that does not see the original WriteRequest; pre-check
            # destination existence here so the client gets ALREADY_EXISTS at
            # the Write call itself rather than after a wasted upload round
            # trip. Multipart's CompleteMultipartUpload re-checks via
            # decode_upload_id and provides defense in depth against races
            # between this check and finalization.
            if await asyncio.to_thread(backend.exists, resource_address):
                raise HTTPException(
                    status_code=409,
                    detail=f"Resource already exists at {resource_address}",
                )

        if upload_preference is None or upload_preference == "body":
            body_data = await request.body()
            try:
                written_identity = await asyncio.to_thread(
                    backend.write_version,
                    resource_address,
                    body_data,
                    previous_version,
                    write_fail_if_exists,
                    native_metadata,
                    if_match_etag=if_match_etag,
                )
            except FileExistsError as e:
                raise HTTPException(status_code=409, detail=str(e)) from e
            except EtagMismatchError as e:
                raise HTTPException(status_code=412, detail=str(e)) from e
            # Describe the version this request just created, not whatever is at head now. Re-statting the
            # address loses the race against a concurrent writer: the 201 would carry B's etag and versioned
            # address, and A's next conditional write would silently overwrite B.
            resource_info = await _resource_info_for_identity(backend, written_identity, resource_address, first_class)
            return JSONResponse(content=resource_info.model_dump(), status_code=201)
        elif upload_preference == "redirect":
            additional_headers = []
            redirect_upload_token = await asyncio.to_thread(
                backend.create_redirect_upload,
                native_metadata,
                resource_address=resource_address,
                previous_version=previous_version,
                fail_if_exists=write_fail_if_exists,
                if_match_etag=if_match_etag,
            )
            upload_route = f"/upload-token/{redirect_upload_token}/" if redirect_upload_token is not None else "/upload/"
            url = f"{REDIRECT_HOST}:{REDIRECT_PORT}{upload_route}" + urllib.parse.quote_plus(resource_address.replace("\\", "/"))
            if redirect_upload_token is not None:
                additional_headers.append(HTTPHeader(name=REDIRECT_NATIVE_METADATA_HEADER, value=redirect_upload_token))
            redirect_response = WriteRedirectResponse(
                redirect=WriteRedirectProperties(
                    redirect_target_url=url,
                    method="POST",
                    additional_headers=additional_headers,
                    completion_header_names=["x-nvidia-storage-upload-location"],
                )
            )
            return JSONResponse(content=redirect_response.model_dump(), status_code=300)
        elif upload_preference == "multipart":
            upload_id = str(uuid.uuid4())
            backend.create_upload_session(upload_id, native_metadata=native_metadata)
            multipart_response = MultipartUploadResponse(
                multipart=MultipartUploadProperties(
                    upload_id=backend.encode_upload_id(upload_id, previous_version, write_fail_if_exists, if_match_etag=if_match_etag),
                    first_part_write_redirect=generate_upload_part_properties(upload_id, "0", resource_address),
                )
            )
            return JSONResponse(content=multipart_response.model_dump(), status_code=300)
    except (PermissionError, IsADirectoryError, OSError) as e:
        raise HTTPException(status_code=403, detail=f"Can't write to that resource address: {e}")
    # Mypy
    raise HTTPException(status_code=500, detail="reached unreachable code")


async def write_beta(
    resource_address: RESOURCE_ADDRESS_TYPE,
    request: Request,
    data_object_size: Annotated[int, WithJsonSchema({"type": "integer", "format": "int64"})],
    previous_version: Optional[Annotated[str, WithJsonSchema({"maxLength": 4096})]] = None,
    upload_preference: Annotated[Optional[str], WithJsonSchema(UPLOAD_PREFERENCE_SCHEMA)] = None,
    fail_if_exists: OPTIONAL_BOOL_TYPE = None,
) -> JSONResponse:
    """Upload a new version of a data object using the stable v1beta surface."""
    return await _write(
        resource_address,
        request,
        data_object_size=data_object_size,
        previous_version=previous_version,
        upload_preference=upload_preference,
        fail_if_exists=fail_if_exists,
        native_metadata_header=None,
    )


complete_redirect_route_params: Dict[str, Any] = {
    "path": "/by-address/{destination_resource_address:path}/redirect/complete",
    "responses": {status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}}},
    "methods": ["POST"],
}


async def complete_redirect_upload(
    destination_resource_address: RESOURCE_ADDRESS_TYPE,
    completion: CompleteUploadRequest,
) -> ResourceInfo:
    """_complete_redirect_upload() for v1alpha and v1beta, answering with their ResourceInfo."""
    return cast(ResourceInfo, await _complete_redirect_upload(destination_resource_address, completion, first_class=False))


async def complete_redirect_upload_beta2(
    destination_resource_address: RESOURCE_ADDRESS_TYPE,
    completion: CompleteUploadRequest,
) -> ResourceInfoV1Beta2:
    """_complete_redirect_upload() for v1beta2, answering with the v1beta2 ResourceInfo."""
    return cast(ResourceInfoV1Beta2, await _complete_redirect_upload(destination_resource_address, completion, first_class=True))


async def _complete_redirect_upload(
    destination_resource_address: str,
    completion: CompleteUploadRequest,
    # v1beta2 only: answer with the v1beta2 ResourceInfo and Metadata.
    first_class: bool,
) -> Union[ResourceInfo, ResourceInfoV1Beta2]:
    """Complete a redirect-based upload and finalize the new version.

    After a client uploads via HTTP redirect, this method verifies the
    upload completion headers and returns the resource info for the new version.

    Args:
        destination_resource_address: Target address for the upload
        completion: CompleteUploadRequest containing:
                   - additional_headers: Completion headers from HTTP upload
                                       (must include 'x-nvidia-storage-upload-location')

    Returns:
        ResourceInfo containing:
        - resource_identity: Identity and metadata for the new version
        - metadata: File size and modification timestamp

    Raises:
        HTTPException(400): If address invalid or required headers missing/invalid
        HTTPException(404): If upload location header value is invalid
        HTTPException(501): If backend doesn't support redirect uploads

    Note:
        The 'x-nvidia-storage-upload-location' header contains the
        version path created by the HTTP upload endpoint.
    """
    # Check if backend supports redirect uploads
    backend = get_backend()
    if not backend.supports_redirect_upload():
        raise HTTPException(
            status_code=501,
            detail=f"Redirect uploads not supported by {type(backend).__name__} backend",
        )

    if not await asyncio.to_thread(backend.is_address_valid, destination_resource_address):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid resource address: {destination_resource_address}",
        )
    if not await asyncio.to_thread(backend.exists, destination_resource_address):
        # Do not expose the existence of a file, react with a generic error message
        raise HTTPException(
            status_code=400,
            detail=f"Invalid resource address: {destination_resource_address}",
        )

    # Check that the client provides the correct upload headers for this redirect to be valid
    if len(completion.additional_headers) == 0:
        raise HTTPException(status_code=400, detail="No additional headers received")

    # Convert headers to dict
    headers_dict = {h.name: h.value for h in completion.additional_headers}

    try:
        result = await asyncio.to_thread(backend.complete_redirect_upload, destination_resource_address, headers_dict)
        return _resource_info(backend, result.resource_identity, result.metadata, destination_resource_address, first_class)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))


prepare_multipart_upload_route_params: Dict[str, Any] = {
    "path": "/by-address/{resource_address:path}/multipart/prepare",
    "responses": {status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}}},
    "methods": ["POST"],
}


async def prepare_multipart_upload_part_request(
    resource_address: RESOURCE_ADDRESS_TYPE, upload: MultipartUploadRequest
) -> UploadPartResponse:
    """Get redirect URLs for uploading one or more multipart parts.

    Returns HTTP redirect URLs for uploading the specified part(s) of
    a multipart upload.

    Args:
        resource_address: Target address for the complete file
        upload: MultipartUploadRequest containing:
               - upload_id: Upload session identifier
               - part_number: Starting part number
               - part_count: Optional number of consecutive parts (default 1)

    Returns:
        UploadPartResponse containing:
        - part_write_redirects: List of WriteRedirectProperties,
                                 one for each part

    Raises:
        HTTPException(501): If backend doesn't support multipart uploads

    Note:
        part_count allows batch-requesting redirect URLs for efficiency.
    """
    # Check if backend supports multipart uploads
    backend = get_backend()
    if not backend.supports_multipart_upload():
        raise HTTPException(
            status_code=501,
            detail=f"Multipart uploads not supported by {type(backend).__name__} backend",
        )

    redirects = []
    upload_id, _, _ = backend.decode_upload_id(upload.upload_id)
    for i in range(upload.part_count if upload.part_count else 1):
        redirects.append(generate_upload_part_properties(upload_id, str(upload.part_number + i), resource_address))
    return UploadPartResponse(
        part_write_redirects=redirects,
    )


complete_multipart_upload_route_params: Dict[str, Any] = {
    "path": "/by-address/{resource_address:path}/multipart/complete",
    "responses": {status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}}},
    "methods": ["POST"],
}


async def complete_multipart_upload(resource_address: RESOURCE_ADDRESS_TYPE, completion: CompleteMultipartUploadRequest) -> ResourceInfo:
    """_complete_multipart_upload() for v1alpha and v1beta, answering with their ResourceInfo."""
    return cast(ResourceInfo, await _complete_multipart_upload(resource_address, completion, first_class=False))


async def complete_multipart_upload_beta2(
    resource_address: RESOURCE_ADDRESS_TYPE, completion: CompleteMultipartUploadRequest
) -> ResourceInfoV1Beta2:
    """_complete_multipart_upload() for v1beta2, answering with the v1beta2 ResourceInfo."""
    return cast(ResourceInfoV1Beta2, await _complete_multipart_upload(resource_address, completion, first_class=True))


async def _complete_multipart_upload(
    resource_address: str,
    completion: CompleteMultipartUploadRequest,
    # v1beta2 only: answer with the v1beta2 ResourceInfo and Metadata.
    first_class: bool,
) -> Union[ResourceInfo, ResourceInfoV1Beta2]:
    """Finalize a multipart upload by assembling all parts.

    Assembles the uploaded parts into the final file, creates a new version,
    and cleans up the upload session.

    Args:
        resource_address: Target address for the complete file
        completion: CompleteMultipartUploadRequest containing:
                   - upload_id: Upload session identifier
                   - parts: Ordered list of CompletedUploadPart with headers from uploads

    Returns:
        ResourceInfo containing:
        - resource_identity: Identity and metadata for the new version
        - metadata: File size and modification timestamp

    Raises:
        HTTPException(400): If address invalid, upload_id doesn't exist,
                          parts out of order, or headers missing
        HTTPException(412): If previous_version doesn't match current version
        HTTPException(501): If backend doesn't support multipart uploads

    Note:
        Parts must be provided in order (part_number 0, 1, 2, ...).
        The upload session directory is cleaned up after completion.
    """
    # Check if backend supports multipart uploads
    backend = get_backend()
    if not backend.supports_multipart_upload():
        raise HTTPException(
            status_code=501,
            detail=f"Multipart uploads not supported by {type(backend).__name__} backend",
        )

    if not await asyncio.to_thread(backend.is_address_valid, resource_address):
        raise HTTPException(status_code=400, detail=f"Invalid resource address: {resource_address}")
    if await asyncio.to_thread(backend.is_version_address, resource_address):
        raise HTTPException(status_code=400, detail=f"Cannot write to individual version address: {resource_address}")
    try:
        await asyncio.to_thread(backend.check_write_permission_on_address, resource_address)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except (PermissionError, IsADirectoryError, OSError) as e:
        raise HTTPException(status_code=403, detail=f"Can't write to that resource address: {e}") from e

    upload_id, previous_version, fail_if_exists = await asyncio.to_thread(backend.decode_upload_id, completion.upload_id)
    if_match_etag = await asyncio.to_thread(backend.decode_upload_if_match_etag, completion.upload_id)
    if not await asyncio.to_thread(backend.upload_session_exists, upload_id):
        raise HTTPException(400, detail=f"No active multipart upload for upload id {upload_id}")

    native_metadata = await asyncio.to_thread(backend.get_upload_session_native_metadata, upload_id)
    try:
        _validate_and_gate_native_metadata_for_write(resource_address, native_metadata, backend)
    except HTTPException as e:
        if e.status_code == 501:
            await asyncio.to_thread(backend.cleanup_upload_session, upload_id)
        raise
    if previous_version:
        # Check if backend supports optimistic locking for write
        if not backend.get_optimistic_locking_support().write:
            raise HTTPException(
                status_code=501,
                detail=f"Multipart upload with previous_version parameter is not supported by {type(backend).__name__} backend.",
            )
        raise_on_previous_version_not_latest(resource_address, previous_version)
    if if_match_etag is not None:
        await raise_on_if_match_mismatch(resource_address, if_match_etag)

    assembled_data = bytearray()
    # Assemble the parts into the final file
    i = 0
    for part in completion.parts:
        # Make sure the parts are sorted (not a global requirement for all storage services)
        if part.part_number != i:
            raise HTTPException(status_code=400, detail=f"Invalid part number: {i}")
        i += 1
        completion_headers = {header.name: header.value for header in part.additional_headers}
        try:
            assembled_data.extend(await asyncio.to_thread(backend.read_upload_part, upload_id, part.part_number, completion_headers))
        except (ValueError, FileNotFoundError) as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    try:
        written_identity = await asyncio.to_thread(
            backend.write_version,
            resource_address,
            assembled_data,
            previous_version,
            fail_if_exists,
            native_metadata,
            if_match_etag=if_match_etag,
        )
    except FileExistsError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except EtagMismatchError as e:
        await asyncio.to_thread(backend.cleanup_upload_session, upload_id)
        raise HTTPException(status_code=412, detail=str(e)) from e
    backend.cleanup_upload_session(upload_id)
    # Bound to the version this upload created, not to the destination head: see write() above.
    return await _resource_info_for_identity(backend, written_identity, resource_address, first_class)


abort_multipart_upload_route_params: Dict[str, Any] = {
    "path": "/by-address/{resource_address:path}/multipart/abort",
    "status_code": 204,
    "responses": {status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}}},
    "methods": ["POST"],
}


async def abort_multipart_upload(resource_address: RESOURCE_ADDRESS_TYPE, params: MultipartUploadAbortRequest):
    """Cancel a multipart upload and clean up resources.

    Aborts an in-progress multipart upload and removes any uploaded parts.
    This operation is idempotent - aborting a non-existent upload succeeds.

    Args:
        resource_address: Target address (currently unused, but required for routing)
        params: MultipartUploadAbortRequest containing:
               - upload_id: Upload session identifier

    Returns:
        Response with status 204 (No Content).

    Raises:
        HTTPException(501): If backend doesn't support multipart uploads

    Note:
        Always returns success, even if the upload_id doesn't exist.
        This matches the behavior of cloud storage services where you
        cannot inspect abort status.
    """
    # Check if backend supports multipart uploads
    backend = get_backend()
    if not backend.supports_multipart_upload():
        raise HTTPException(
            status_code=501,
            detail=f"Multipart uploads not supported by {type(backend).__name__} backend",
        )

    upload_id, _, _ = backend.decode_upload_id(params.upload_id)
    backend.cleanup_upload_session(upload_id)
    # Abort always returns success, even if there was nothing to abort. The reason is the hyperscalers do not allow
    # to inspect the status of an abort, so the client can just trust it worked ot it has to inspect the status afterward
    return Response(status_code=204)


async def delete_data_object(
    resource_address: RESOURCE_ADDRESS_TYPE,
    previous_version: RESOURCE_IDENTITY_TYPE | None = None,
):
    """_delete_data_object() for v1alpha and v1beta: previous_version, no if-match header."""
    return await _delete_data_object(resource_address, previous_version=previous_version, if_match_etag=None)


delete_route_params: Dict[str, Any] = {
    "path": "/by-address/{resource_address:path}",
    "status_code": status.HTTP_204_NO_CONTENT,
    "methods": ["DELETE"],
}


async def delete_data_object_beta2(
    resource_address: RESOURCE_ADDRESS_TYPE,
    if_match_etag: IF_MATCH_ETAG_QUERY = None,
):
    """_delete_data_object() for v1beta2: the if-match header, no previous_version."""
    return await _delete_data_object(resource_address, previous_version=None, if_match_etag=if_match_etag)


async def _delete_data_object(
    resource_address: str,
    previous_version: Optional[str],
    if_match_etag: Optional[str],
):
    """Delete a file and all its versions.

    Removes a file from the storage service, deleting all versions.
    This operation is idempotent - deleting a non-existent file succeeds.

    Args:
        resource_address: File address to delete
        previous_version: Optional expected current version (for optimistic locking, v1alpha and v1beta)
        if_match_etag: Optional expected current ETag (for optimistic locking, v1beta2)

    Returns:
        Response with status 204 (No Content).

    Raises:
        HTTPException(400): If address is invalid, versioned, or not a file
        HTTPException(412): If previous_version or if_match_etag doesn't match the current version

    Note:
        - Cannot delete individual versions, only the entire file
        - Cannot delete versioned addresses or folders
        - Supports optimistic locking via previous_version
    """
    _abort_if_read_only("Delete")
    backend = get_backend()

    if not await asyncio.to_thread(backend.is_address_valid, resource_address):
        raise HTTPException(status_code=400, detail=f"Invalid resource address: {resource_address}")

    if await asyncio.to_thread(backend.is_version_address, resource_address):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot delete individual version address: {resource_address}",
        )

    # This runs before the exists / is_file checks, as it does on write, so a malformed if-match header always fails with
    # 400 instead of with whatever the target's state happens to produce (412 for a missing object, "not a file"
    # for a folder).
    if_match_etag = reject_empty_if_match(if_match_etag)

    # Idempotent: deleting a non-existent object still succeeds -- but not when the caller supplied a
    # concurrency token. A client holding etag E that issues DELETE(X, if_match_etag=E) after someone else
    # removed X must be able to tell "I deleted the version I checked" from "the world changed under me".
    if not await asyncio.to_thread(backend.exists, resource_address):
        if if_match_etag:
            raise HTTPException(412, detail="if_match_etag was specified, but no object was found at the address")
        return

    if not await asyncio.to_thread(backend.is_file, resource_address):
        raise HTTPException(400, detail=f"Failed to remove {resource_address}, not a  file")
    if previous_version is not None:
        # Check if backend supports optimistic locking for delete
        if not backend.get_optimistic_locking_support().delete:
            raise HTTPException(
                status_code=501,
                detail=f"Delete operation with previous_version parameter is not supported by {type(backend).__name__} backend.",
            )
        raise_on_previous_version_not_latest(resource_address, previous_version)
    if if_match_etag:
        if not backend.get_optimistic_locking_support().delete:
            raise HTTPException(
                status_code=501,
                detail=f"Delete with if_match_etag is not supported by {type(backend).__name__} backend.",
            )
        if_match_etag = await matched_if_match_etag(resource_address, if_match_etag)
    # Hand the precondition itself to the backend so it is re-evaluated in the same critical section as the
    # removal. A pre-check alone would let a write landing between the check and the removal be deleted.
    try:
        if is_versioning_enabled():
            # Versioned storage keeps prior versions readable by identity after delete.
            await asyncio.to_thread(backend.remove_by_address, resource_address, previous_version, if_match_etag=if_match_etag)
        else:
            # Unversioned storage has no history: hard-delete so identity reads of the removed
            # object fail with NOT_FOUND.
            await asyncio.to_thread(backend.obliterate, resource_address, previous_version, if_match_etag=if_match_etag)
    except EtagMismatchError as e:
        raise HTTPException(412, detail=str(e)) from e


@fileobject_service_alpha.post(
    "/by-identity/{resource_identity:path}/copy",
    status_code=201,
    responses={
        status.HTTP_201_CREATED: {
            "description": "Successful response",
        },
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}},
    },
)
async def copy_(
    resource_identity: RESOURCE_IDENTITY_TYPE,
    copy_request: CopyRequest,
) -> CopyResponse:
    """Copy a file version to a new destination (v1alpha only).

    Creates a copy of a specific file version at a new address, creating
    a new version at the destination.

    Args:
        resource_identity: Identity of version to copy
        copy_request: CopyRequest containing:
                     - destination_resource_address: Target address
                     - previous_version: Optional expected version at destination (for optimistic locking)

    Returns:
        CopyResponse containing:
        - resource_identity: Identity of the newly created version at destination

    Raises:
        HTTPException(400): If identities/addresses invalid, or destination is versioned
        HTTPException(404): If source identity doesn't exist
        HTTPException(412): If previous_version doesn't match destination current version
        HTTPException(403): If read permission denied on source
        HTTPException(500): If source identity refers to a directory (unexpected state)

    Note:
        This is a v1alpha-only method, not available in v1beta.
        The copy creates a new version at the destination.
    """
    _abort_if_read_only("Copy")
    backend = get_backend()

    # Convert source identity to resource address
    # Use url_from_identity to preserve version info for versioned copies
    try:
        source_address = await asyncio.to_thread(backend.url_from_identity, resource_identity)
    except (ValueError, KeyError) as e:
        raise HTTPException(400, detail=f"Invalid source identity: {e}")

    # Validate source exists
    if not await asyncio.to_thread(backend.exists, source_address):
        raise HTTPException(404, detail="Source resource not found")

    # Validate source is a file, not a folder
    if await asyncio.to_thread(backend.is_dir, source_address):
        raise HTTPException(400, detail="Cannot copy folders, only files")

    # Validate destination address
    if not await asyncio.to_thread(backend.is_address_valid, copy_request.destination_resource_address):
        raise HTTPException(
            400,
            detail=f"{copy_request.destination_resource_address} is not a valid destination address",
        )

    if await asyncio.to_thread(backend.is_version_address, copy_request.destination_resource_address):
        raise HTTPException(
            400,
            detail=f"Cannot copy to individual version address: {copy_request.destination_resource_address}",
        )
    await raise_if_legacy_destination_is_folder(copy_request.destination_resource_address)

    copy_fail_if_exists = bool(copy_request.fail_if_exists)
    if copy_request.previous_version is not None and copy_fail_if_exists:
        raise HTTPException(
            status_code=400,
            detail="fail_if_exists and previous_version are mutually exclusive",
        )

    # Check previous version if specified
    if copy_request.previous_version is not None:
        # Check if backend supports optimistic locking for copy
        if not backend.get_optimistic_locking_support().copy:
            raise HTTPException(
                status_code=501,
                detail=f"Copy operation with previous_version parameter is not supported by {type(backend).__name__} backend.",
            )
        raise_on_previous_version_not_latest(copy_request.destination_resource_address, copy_request.previous_version)

    if copy_fail_if_exists and not backend.get_optimistic_locking_support().copy_fail_if_exists:
        raise HTTPException(
            status_code=501,
            detail=f"Copy operation with fail_if_exists is not supported by {type(backend).__name__} backend.",
        )

    try:
        # Perform the copy using backend's copy method
        new_identity = await asyncio.to_thread(
            backend.copy,
            source_address,
            copy_request.destination_resource_address,
            copy_fail_if_exists,
        )
        return CopyResponse(resource_identity=new_identity)
    except FileExistsError as e:
        raise HTTPException(409, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(403, detail=str(e)) from e
    except (FileNotFoundError, ValueError, IsADirectoryError) as e:
        # IsADirectoryError: a folder appeared at the destination after the pre-check.
        raise HTTPException(400, detail=str(e)) from e


def _documented_as(implementation) -> Dict[str, Any]:
    """Route parameters publishing the implementation's docstring for a thin per-version wrapper of it."""
    return {"description": inspect.cleandoc(implementation.__doc__ or "")}


# v1alpha and v1beta are served through thin wrappers of the v1beta2 implementation that leave out the v1beta2
# parameters and answer with the v1alpha/v1beta messages, so their published contracts are unchanged.
for fileobject_service in [fileobject_service_alpha, fileobject_service_beta]:
    fileobject_service.add_api_route(**enumerate_root_route_params, endpoint=enumerate_root)
    fileobject_service.add_api_route(**enumerate_route_params, **_documented_as(_enumerate), endpoint=enumerate_)
    fileobject_service.add_api_route(**_pre_v1beta2_route_params(stat_route_params), **_documented_as(_stat), endpoint=stat_)
    fileobject_service.add_api_route(
        **_pre_v1beta2_route_params(read_from_address_route_params),
        **_documented_as(_read_from_address),
        endpoint=read_from_address,
    )
    fileobject_service.add_api_route(**_pre_v1beta2_route_params(read_route_params), **_documented_as(_read), endpoint=read)
    fileobject_service.add_api_route(
        **complete_redirect_route_params, **_documented_as(_complete_redirect_upload), endpoint=complete_redirect_upload
    )
    fileobject_service.add_api_route(
        **complete_multipart_upload_route_params, **_documented_as(_complete_multipart_upload), endpoint=complete_multipart_upload
    )
    fileobject_service.add_api_route(**delete_route_params, **_documented_as(_delete_data_object), endpoint=delete_data_object)

# The operations whose contract is unchanged from v1beta share their implementation across all versions; v1beta2
# only serves them at its own paths (see _v1beta2_route_params()).
for fileobject_service in [fileobject_service_alpha, fileobject_service_beta]:
    fileobject_service.add_api_route(**get_upload_options_route_params, endpoint=get_upload_options)
    fileobject_service.add_api_route(
        **prepare_multipart_upload_route_params,
        endpoint=prepare_multipart_upload_part_request,
    )
    fileobject_service.add_api_route(**abort_multipart_upload_route_params, endpoint=abort_multipart_upload)


fileobject_service_alpha.add_api_route(**write_route_params, **_documented_as(_write), endpoint=write)
fileobject_service_alpha.add_api_route(**native_metadata_support_route_params, endpoint=get_native_metadata_support)
fileobject_service_alpha.add_api_route(**read_only_route_params, endpoint=is_read_only)
fileobject_service_beta.add_api_route(**write_route_params, endpoint=write_beta)

# v1beta2: the address+etag surface, at /{resource_address}/<sub-operation>. It has no read by identity.
fileobject_service_beta2.add_api_route(
    **_v1beta2_route_params(enumerate_route_params), **_documented_as(_enumerate), endpoint=enumerate_beta2
)
fileobject_service_beta2.add_api_route(**_v1beta2_route_params(get_upload_options_route_params), endpoint=get_upload_options)
fileobject_service_beta2.add_api_route(
    **_v1beta2_route_params(prepare_multipart_upload_route_params), endpoint=prepare_multipart_upload_part_request
)
fileobject_service_beta2.add_api_route(**_v1beta2_route_params(abort_multipart_upload_route_params), endpoint=abort_multipart_upload)
fileobject_service_beta2.add_api_route(
    **_v1beta2_route_params(complete_redirect_route_params),
    **_documented_as(_complete_redirect_upload),
    endpoint=complete_redirect_upload_beta2,
)
fileobject_service_beta2.add_api_route(
    **_v1beta2_route_params(complete_multipart_upload_route_params),
    **_documented_as(_complete_multipart_upload),
    endpoint=complete_multipart_upload_beta2,
)
fileobject_service_beta2.add_api_route(**_v1beta2_route_params(stat_route_params), **_documented_as(_stat), endpoint=stat_beta2)
fileobject_service_beta2.add_api_route(
    **_v1beta2_route_params(read_from_address_route_params), **_documented_as(_read_from_address), endpoint=read_beta2
)
fileobject_service_beta2.add_api_route(
    **_v1beta2_route_params(delete_route_params), **_documented_as(_delete_data_object), endpoint=delete_data_object_beta2
)
fileobject_service_beta2.add_api_route(
    **_v1beta2_route_params(write_route_params, response_model=ResourceInfoV1Beta2), endpoint=write_beta2
)


@fileobject_service_alpha.get(
    "/optimistic-locking-support/{resource_address:path}",
    status_code=200,
)
async def get_optimistic_locking_support(
    resource_address: RESOURCE_ADDRESS_TYPE,
) -> OptimisticLockingSupportResponse:
    """Query the server's support for optimistic locking.

    Returns information about which operations support conditional execution
    with previous_version parameter for the given resource address. This allows
    clients to determine capabilities before attempting conditional operations.

    Args:
        resource_address: The resource address to check optimistic locking support for

    Returns:
        OptimisticLockingSupportResponse containing boolean flags for:
        - write: True if Write supports previous_version
        - delete: True if Delete supports previous_version
        - copy: True if Copy supports previous_version
        - move: True if Move supports source_previous_version/destination_previous_version
    """
    # Note: Currently, the backend returns the same support for all addresses.
    # In the future, this could vary based on the resource_address.
    backend = get_backend()
    support = backend.get_optimistic_locking_support()

    return OptimisticLockingSupportResponse(
        supports_write=support.write,
        supports_delete=support.delete,
        supports_copy=support.copy,
        supports_move=support.move,
        supports_write_fail_if_exists=support.write_fail_if_exists,
        supports_copy_fail_if_exists=support.copy_fail_if_exists,
        supports_move_fail_if_exists=support.move_fail_if_exists,
    )


@fileobject_service_alpha.post(
    "/by-address/{source_resource_address:path}/move",
    status_code=201,
    responses={status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}}},
)
async def move_object(
    source_resource_address: RESOURCE_ADDRESS_TYPE,
    move_request: MoveRequest,
) -> MoveResponse:
    """Move a file object from one resource address to another.

    This operation atomically moves a file to a new location, similar to a rename
    or mv operation. The move can be conditional on the source or destination being
    at a specific version (for conflict resolution).

    Args:
        source_resource_address: Current address of the file to move
        move_request: MoveRequest containing:
            - destination_resource_address: New address for the file
            - source_previous_version: Expected current version (optional, for conflict detection)
            - destination_previous_version: Expected destination version (optional)

    Returns:
        MoveResponse containing the resource_identity of the file at its new location

    Raises:
        HTTPException(400): If addresses are invalid or versioned, or if moving a directory
        HTTPException(404): If source doesn't exist or expected version not found
        HTTPException(412): If precondition fails (version mismatch)
        HTTPException(403): If permission denied

    Note:
        - Source must be a file, not a directory
        - Cannot move from or to versioned addresses (e.g., address@version)
        - If source_previous_version is specified, move fails if it's not the current version
        - The file's version history is preserved at the new location
    """
    _abort_if_read_only("Move")
    backend = get_backend()

    if not source_resource_address:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="source_resource_address is required")
    if not await asyncio.to_thread(backend.is_address_valid, source_resource_address):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Invalid source resource address")

    if await asyncio.to_thread(backend.is_version_address, source_resource_address):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Invalid source resource address. Versioned addresses can't be moved from.",
        )

    # Check source exists
    if not await asyncio.to_thread(backend.exists, source_resource_address):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Source not found")

    # Check source is a file, not a folder
    if await asyncio.to_thread(backend.is_dir, source_resource_address):
        error_code_to_send = status.HTTP_404_NOT_FOUND if backend.folder_mode() == FolderMode.HYBRID else status.HTTP_400_BAD_REQUEST
        raise HTTPException(error_code_to_send, detail="Cannot move directories")

    # Check source_previous_version if specified
    checked_source_version = None
    if move_request.source_previous_version is not None:
        # Check if backend supports optimistic locking for move
        if not backend.get_optimistic_locking_support().move:
            raise HTTPException(
                status_code=501,
                detail=f"Move operation with source_previous_version parameter is not supported by {type(backend).__name__} backend.",
            )
        try:
            # Force a validity check of the given source identity by parsing it
            try:
                await asyncio.to_thread(backend.address_from_identity, move_request.source_previous_version)
            except ValueError:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST, f"Invalid source_previous_version given: {move_request.source_previous_version}"
                )
            # is_version_latest() compares the versions the identities name, not the encoded strings, so an
            # identity issued before identities became storage-root-relative still matches an unchanged source.
            is_latest = await asyncio.to_thread(backend.is_version_latest, source_resource_address, move_request.source_previous_version)
            if not is_latest:
                raise HTTPException(
                    status.HTTP_412_PRECONDITION_FAILED,
                    detail="source_previous_version no longer matches current version at source_resource_address",
                )
            # Carried into the backend so the check is re-evaluated under the write lock, as move_beta2
            # does with if_match_source_etag: the pre-check above alone leaves the same race open here.
            checked_source_version = move_request.source_previous_version
        except FileNotFoundError:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                detail=f"source_previous_version given, but no versions found at {source_resource_address}",
            )
        except (ValueError, AttributeError) as e:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid source_previous_version: {e}",
            )

    # Validate destination address
    if not await asyncio.to_thread(backend.is_address_valid, move_request.destination_resource_address):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Invalid resource address given to Move as destination resource address",
        )
    if await asyncio.to_thread(backend.is_version_address, move_request.destination_resource_address):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Invalid destination resource address. Versioned addresses can't be used as move destination.",
        )
    await raise_if_legacy_destination_is_folder(move_request.destination_resource_address)

    move_fail_if_exists = bool(move_request.fail_if_exists)
    if move_request.destination_previous_version is not None and move_fail_if_exists:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="fail_if_exists and destination_previous_version are mutually exclusive",
        )

    # Check destination_previous_version if specified
    checked_destination_version = None
    if move_request.destination_previous_version is not None:
        # Check if backend supports optimistic locking for move
        if not backend.get_optimistic_locking_support().move:
            raise HTTPException(
                status_code=501,
                detail=f"Move operation with destination_previous_version parameter is not supported by {type(backend).__name__} backend.",
            )
        raise_on_previous_version_not_latest(
            move_request.destination_resource_address,
            move_request.destination_previous_version,
        )
        checked_destination_version = move_request.destination_previous_version

    if move_fail_if_exists and not backend.get_optimistic_locking_support().move_fail_if_exists:
        raise HTTPException(
            status_code=501,
            detail=f"Move operation with fail_if_exists is not supported by {type(backend).__name__} backend.",
        )

    try:
        # Perform the move using backend's move method
        result_identity = await asyncio.to_thread(
            backend.move,
            source_resource_address,
            move_request.destination_resource_address,
            move_fail_if_exists,
            checked_destination_version,
            checked_source_version,
        )
        return MoveResponse(resource_identity=result_identity)
    except EtagMismatchError as e:
        # The source changed between the pre-check and the commit; the precondition still holds.
        raise HTTPException(status.HTTP_412_PRECONDITION_FAILED, detail=str(e)) from e
    except FileExistsError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(e)) from e
    except FileNotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Source not found")
    except PermissionError:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Permission denied")
    except OSError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc))


@fileobject_service_beta2.post(
    f"/{{resource_address:{ENCODED_SEGMENT}}}/copy",
    status_code=201,
    responses={
        status.HTTP_201_CREATED: {"description": "Successful response"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}},
    },
)
async def copy_beta2(
    resource_address: RESOURCE_ADDRESS_TYPE,
    copy_request: CopyRequestV1Beta2,
    if_match_source_etag: IF_MATCH_ETAG_QUERY = None,
    if_match_destination_etag: IF_MATCH_ETAG_QUERY = None,
    fail_if_exists: OPTIONAL_BOOL_TYPE = None,
) -> CopyResponseV1Beta2:
    """Copy a file object by source resource_address (v1 address+etag replacement for copy). The source is the
    path resource_address; the optional if_match_source_etag pins the source version, and the destination and optional
    if_match_destination_etag are in the body."""
    _abort_if_read_only("Copy")
    backend = get_backend()

    source_address = resource_address
    # if_match_source_etag is optional, but an explicitly empty one is malformed: absence means "do not pin".
    if if_match_source_etag is not None and not if_match_source_etag:
        raise HTTPException(400, detail="if_match_source_etag must not be empty; omit it to copy the current source")
    if not await asyncio.to_thread(backend.is_address_valid, source_address):
        raise HTTPException(400, detail=f"Invalid source address: {source_address}")
    # Pin the source to the requested etag; 412 if the source no longer matches. Keep the checked identity:
    # copying from the bare address re-resolves head, so a write landing in between would be copied instead.
    # Evaluated before the missing-source check: a conditional operation against an address that holds nothing is
    # a precondition failure, not a not-found. 404 stays the answer when no precondition was sent.
    pinned_source = source_address
    source_pinned = False
    if if_match_source_etag:
        source_pinned = True
        pinned_source = backend.url_from_identity(await raise_on_if_match_mismatch(source_address, if_match_source_etag))
    if not await asyncio.to_thread(backend.exists, source_address):
        raise HTTPException(404, detail="Source resource not found")
    if await asyncio.to_thread(backend.is_dir, source_address):
        raise HTTPException(400, detail="Cannot copy folders, only files")
    if not await asyncio.to_thread(backend.is_address_valid, copy_request.destination_resource_address):
        raise HTTPException(400, detail=f"{copy_request.destination_resource_address} is not a valid destination address")
    if await asyncio.to_thread(backend.is_version_address, copy_request.destination_resource_address):
        raise HTTPException(400, detail=f"Cannot copy to individual version address: {copy_request.destination_resource_address}")

    fail_if_exists = bool(fail_if_exists)
    destination_if_match = None
    if_match_destination_etag = reject_empty_if_match(if_match_destination_etag, "if_match_destination_etag")
    if if_match_destination_etag and fail_if_exists:
        raise HTTPException(
            400,
            detail=(
                "if_match_destination_etag and fail_if_exists are mutually exclusive: if_match_destination_etag requires the "
                "destination to exist and match, fail_if_exists requires it not to exist. Set only one."
            ),
        )
    await raise_if_destination_is_folder(copy_request.destination_resource_address, fail_if_exists)
    if if_match_destination_etag:
        if not backend.get_optimistic_locking_support().copy:
            raise HTTPException(501, detail=f"Copy with if_match_destination_etag is not supported by {type(backend).__name__} backend.")
        destination_if_match = await matched_if_match_etag(copy_request.destination_resource_address, if_match_destination_etag)
    if fail_if_exists and not backend.get_optimistic_locking_support().copy_fail_if_exists:
        raise HTTPException(501, detail=f"Copy with fail_if_exists is not supported by {type(backend).__name__} backend.")

    try:
        # The destination etag goes down to the backend so the precondition is re-evaluated in the same critical
        # section as the write, not merely pre-checked here.
        new_identity = await asyncio.to_thread(
            backend.copy,
            pinned_source,
            copy_request.destination_resource_address,
            fail_if_exists,
            destination_if_match_etag=destination_if_match,
        )
        # Bind the response to the newly created version (new_identity), not the destination head.
        return CopyResponseV1Beta2(
            resource_info=cast(
                ResourceInfoV1Beta2, await _resource_info_for_identity(backend, new_identity, copy_request.destination_resource_address)
            ),
        )
    except EtagMismatchError as e:
        # The destination changed between the pre-check and the commit; the precondition still holds.
        raise HTTPException(412, detail=str(e)) from e
    except FileExistsError as e:
        raise HTTPException(409, detail=str(e)) from e
    except IsADirectoryError as e:
        # A folder appeared at the destination after the pre-check: the backend's folder_destination_error().
        raise_with_status(e, FOLDER_DESTINATION_ERRORS)
    except PermissionError as e:
        raise HTTPException(403, detail=str(e)) from e
    except FileNotFoundError as e:
        if source_pinned:
            # The pinned version disappeared after the pre-check (an unversioned backend drops superseded versions
            # on overwrite): the source the caller asserted is gone, so the precondition failed.
            raise HTTPException(412, detail="the pinned source version no longer exists") from e
        # The source went away after the pre-check (e.g. a concurrent delete): not found, as the pre-check answers.
        raise HTTPException(404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(400, detail=str(e)) from e


@fileobject_service_beta2.post(
    f"/{{resource_address:{ENCODED_SEGMENT}}}/move",
    status_code=201,
    responses={
        status.HTTP_201_CREATED: {"description": "Successful response"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"content": {"application/json": HTTPValidationError.model_json_schema()}},
    },
)
async def move_beta2(
    resource_address: RESOURCE_ADDRESS_TYPE,
    move_request: MoveRequestV1Beta2,
    if_match_source_etag: IF_MATCH_ETAG_QUERY = None,
    if_match_destination_etag: IF_MATCH_ETAG_QUERY = None,
    fail_if_exists: OPTIONAL_BOOL_TYPE = None,
) -> MoveResponseV1Beta2:
    """Move a file object by source resource_address (v1 address+etag replacement for move). The source is the
    path resource_address; the optional if_match_source_etag is a precondition on the source, and the destination and
    optional if_match_destination_etag are in the body."""
    _abort_if_read_only("Move")
    backend = get_backend()

    source_address = resource_address
    # if_match_source_etag is an optional precondition; an explicitly empty one is malformed.
    if if_match_source_etag is not None and not if_match_source_etag:
        raise HTTPException(400, detail="if_match_source_etag must not be empty; omit it to move the current source")
    if await asyncio.to_thread(backend.is_version_address, source_address) or await asyncio.to_thread(
        backend.is_version_address, move_request.destination_resource_address
    ):
        raise HTTPException(400, detail="Cannot move from/to an individual version address")
    if not await asyncio.to_thread(backend.is_address_valid, source_address):
        raise HTTPException(400, detail="Invalid source resource address")
    # if_match_source_etag asserts the source has not changed; 412 if it no longer matches. Evaluated before the
    # missing-source check: a conditional operation against an address that holds nothing is a precondition
    # failure, not a not-found. 404 stays the answer when no precondition was sent.
    source_if_match = None
    if if_match_source_etag:
        source_if_match = await matched_if_match_etag(source_address, if_match_source_etag)
    if not await asyncio.to_thread(backend.exists, source_address):
        raise HTTPException(404, detail="Source file not found")
    if await asyncio.to_thread(backend.is_dir, source_address):
        # Match the v1beta2 Move over gRPC and the deprecated REST move: a folder source is NOT_FOUND in HYBRID
        # folder mode, where folders are not addressable objects, and INVALID_ARGUMENT otherwise.
        raise HTTPException(
            status.HTTP_404_NOT_FOUND if backend.folder_mode() == FolderMode.HYBRID else status.HTTP_400_BAD_REQUEST,
            detail="Cannot move directories",
        )
    if not await asyncio.to_thread(backend.is_address_valid, move_request.destination_resource_address):
        raise HTTPException(400, detail=f"{move_request.destination_resource_address} is not a valid destination address")

    fail_if_exists = bool(fail_if_exists)
    destination_if_match = None
    if_match_destination_etag = reject_empty_if_match(if_match_destination_etag, "if_match_destination_etag")
    if if_match_destination_etag and fail_if_exists:
        raise HTTPException(
            400,
            detail=(
                "if_match_destination_etag and fail_if_exists are mutually exclusive: if_match_destination_etag requires the "
                "destination to exist and match, fail_if_exists requires it not to exist. Set only one."
            ),
        )
    await raise_if_destination_is_folder(move_request.destination_resource_address, fail_if_exists)
    if if_match_destination_etag and not backend.get_optimistic_locking_support().move:
        raise HTTPException(501, detail=f"Move with if_match_destination_etag is not supported by {type(backend).__name__} backend.")
    if if_match_destination_etag:
        destination_if_match = await matched_if_match_etag(move_request.destination_resource_address, if_match_destination_etag)
    if fail_if_exists and not backend.get_optimistic_locking_support().move_fail_if_exists:
        raise HTTPException(501, detail=f"Move with fail_if_exists is not supported by {type(backend).__name__} backend.")

    try:
        # Both etags go down to the backend so the preconditions are re-evaluated in the same critical section
        # as the write, not merely pre-checked here. Without the source one a write landing between the check
        # and the move is moved away and removed while the caller gets 201.
        result_identity = await asyncio.to_thread(
            backend.move,
            source_address,
            move_request.destination_resource_address,
            fail_if_exists,
            destination_if_match_etag=destination_if_match,
            source_if_match_etag=source_if_match,
        )
        # Bind the response to the newly created version (result_identity), not the destination head.
        return MoveResponseV1Beta2(
            resource_info=cast(
                ResourceInfoV1Beta2,
                await _resource_info_for_identity(backend, result_identity, move_request.destination_resource_address),
            ),
        )
    except EtagMismatchError as e:
        # The source or destination changed between the pre-check and the commit; the precondition holds.
        raise HTTPException(412, detail=str(e)) from e
    except FileExistsError as e:
        raise HTTPException(409, detail=str(e)) from e
    except FileNotFoundError:
        raise HTTPException(404, detail="Source not found")
    except PermissionError:
        raise HTTPException(403, detail="Permission denied")
    except IsADirectoryError as exc:
        # A folder appeared at the destination after the pre-check: the backend's folder_destination_error().
        raise_with_status(exc, FOLDER_DESTINATION_ERRORS)
    except OSError as exc:
        raise HTTPException(400, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc))
