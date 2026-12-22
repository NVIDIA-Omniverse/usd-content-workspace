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

from typing import (
    Any,
)

from google.protobuf.json_format import (
    MessageToDict,
    ParseDict,
)
from google.protobuf.struct_pb2 import (
    Struct,
)
from google.protobuf.timestamp_pb2 import Timestamp
from local_filesystem_service.etag import etag_for_identity as _etag_for_identity
from local_filesystem_service.filesystem import (
    get_backend,
    versioned_resource_address,
)
from local_filesystem_service.native_metadata import native_metadata_for_response


def native_metadata_from_proto(native_metadata) -> dict[str, Any]:
    """Convert a protobuf native_metadata map into a Python dictionary."""
    native_struct = Struct()
    for key, value in native_metadata.items():
        native_struct.fields[key].CopyFrom(value)
    decoded = MessageToDict(native_struct)
    if isinstance(decoded, dict):
        return decoded
    return {}


def metadata_message(
    fileobject_version,
    backend_metadata,
    native_metadata_support_scope: str | None = None,
    backend=None,
    include_native_metadata: bool = True,
):
    """Create a FileObject Metadata protobuf message from backend metadata."""
    selected_backend = backend or get_backend()
    support_scope = native_metadata_support_scope
    if support_scope is None:
        support_scope = getattr(backend_metadata, "native_metadata_support_scope", None)
    timestamp = Timestamp()
    timestamp.FromDatetime(backend_metadata.last_modified_timestamp)
    metadata = fileobject_version.Metadata(
        data_object_size=backend_metadata.data_object_size,
        last_modified_timestamp=timestamp,
    )
    if include_native_metadata and "native_metadata" in metadata.DESCRIPTOR.fields_by_name:
        native_struct = Struct()
        ParseDict(
            native_metadata_for_response(backend_metadata.native_metadata, support_scope, backend=selected_backend),
            native_struct,
        )
        for key, value in native_struct.fields.items():
            metadata.native_metadata[key].CopyFrom(value)
    return metadata


def resource_info(
    fileobject_version,
    resource_address: str,
    native_metadata_support_scope: str | None = None,
    backend=None,
    include_native_metadata: bool = True,
):
    """Create a ResourceInfo protobuf message for a resource address.

    Constructs a complete ResourceInfo message containing both the resource
    identity (opaque identifier) and metadata (size, modification time) for
    the latest version at the given resource address.

    Args:
        fileobject_version: The fileobject protobuf module (v1alpha, v1beta or v1beta2)
                           containing ResourceInfo and related message types.
        resource_address: Storage API resource address (e.g., 'file-storage://server/path').

    Returns:
        A ResourceInfo protobuf message containing the metadata (file size and modification timestamp) and,
        in v1alpha and v1beta, the opaque encoded identity of the latest version, or, in v1beta2, its
        addresses and strong etag.

    Note:
        This automatically resolves to the latest version of the resource.
    """
    backend = backend or get_backend()
    encoded_identity = backend.create_identity_from_resource_address(resource_address)
    # Use backend's stat method to get metadata
    version_info = backend.stat(resource_address)

    support_scope = native_metadata_support_scope
    if support_scope is None:
        support_scope = resource_address

    metadata = metadata_message(
        fileobject_version,
        version_info.metadata,
        support_scope,
        backend=backend,
        include_native_metadata=include_native_metadata,
    )

    return _resource_info_message(fileobject_version, encoded_identity, encoded_identity, metadata, backend)


def _resource_info_message(fileobject_version, encoded_identity: str, version_identity: str, metadata, backend):
    """Build a ResourceInfo of the version-specific shape.

    v1alpha and v1beta carry the resource_identity; v1beta2 has none and carries the resource_address, the
    versioned_resource_address (when the backend exposes one) and the strong etag of the instance instead,
    derived from version_identity.
    """
    info = fileobject_version.ResourceInfo(metadata=metadata)
    info_fields = {f.name for f in info.DESCRIPTOR.fields}
    if "resource_identity" in info_fields:
        info.resource_identity.encoded_identity = encoded_identity
    if "etag" in info_fields:
        _set_addresses(info, info_fields, backend, version_identity)
        info.etag = _etag_for_identity(version_identity)
    return info


def current_version_identity(backend, encoded_identity: str) -> str:
    """The version identity to derive address + etag from: see FileSystemProvider.current_version_identity().

    Backends whose identities always name a version need not implement it.
    """
    resolve = getattr(backend, "current_version_identity", None)
    return resolve(encoded_identity) if resolve is not None else encoded_identity


def _set_addresses(info, info_fields, backend, encoded_identity: str) -> None:
    """Fill resource_address and versioned_resource_address on a v1beta2 ResourceInfo.

    Both addresses are derived from the identity the message describes, never from the address the caller
    happened to send: Stat and a pinned ReadFromAddress are both reached with a versioned address, and passing
    that through would put a versioned URL in resource_address and leave versioned_resource_address unset --
    the exact inversion of the contract, and an address that Write, Delete and Move all reject.

    resource_address is therefore always the plain, unversioned address (address_from_identity() strips the
    version suffix) -- what a later Write, Delete or Move must be given. versioned_resource_address names the
    exact instance (url_from_identity() keeps the suffix), and is what makes the address+etag pair a
    replacement for the identity. On storage without versions it stays unset and only the plain one is set
    (see versioned_resource_address()).
    """
    if "resource_address" in info_fields:
        info.resource_address = backend.address_from_identity(encoded_identity)
    if "versioned_resource_address" in info_fields:
        versioned = versioned_resource_address(backend, encoded_identity)
        if versioned is not None:
            info.versioned_resource_address = versioned


def resource_info_for_identity(
    fileobject_version,
    encoded_identity: str,
    native_metadata_support_scope: str,
    backend=None,
    include_native_metadata: bool = True,
):
    """Create a ResourceInfo bound to one exact version, given its identity.

    resource_info() resolves the address to whatever is at head, which is a race for any caller that has just
    created a version: a concurrent writer's version would be described instead of the one this request made,
    and the client would then pass that etag as if_match_etag believing it guards its own content. Callers
    holding the identity of the version they produced (write, copy, move, multipart/redirect completion) use
    this instead, so resource_address, etag and metadata all describe that instance.
    """
    backend = backend or get_backend()
    version_info = backend.stat_identity(encoded_identity)
    return resource_info_from_metadata(
        fileobject_version,
        encoded_identity,
        version_info.metadata,
        native_metadata_support_scope,
        backend=backend,
        include_native_metadata=include_native_metadata,
    )


def resource_info_from_metadata(
    fileobject_version,
    encoded_identity: str,
    backend_metadata,
    native_metadata_support_scope: str,
    backend=None,
    include_native_metadata: bool = True,
):
    """resource_info_for_identity() for a caller that already holds the version's backend metadata."""
    backend = backend or get_backend()
    metadata = metadata_message(
        fileobject_version,
        backend_metadata,
        native_metadata_support_scope,
        backend=backend,
        include_native_metadata=include_native_metadata,
    )
    # Derive both addresses from the identity rather than from the caller's scope argument, so the pair always
    # describes the instance this ResourceInfo is about. A content-path identity (FileFolder.List) is resolved to
    # the version it currently denotes first, so its etag is the one conditional operations compare against.
    version_identity = current_version_identity(backend, encoded_identity)
    return _resource_info_message(fileobject_version, encoded_identity, version_identity, metadata, backend)


# Re-exported from the single source of truth so gRPC and REST derive byte-for-byte identical ETags.
etag_for_identity = _etag_for_identity
