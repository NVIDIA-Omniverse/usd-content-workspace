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

"""Implementing a provider that serves the local filesystem."""

import base64
import contextlib
import glob
import hashlib
import hmac
import json
import logging
import ntpath
import os
import pathlib
import platform
import random
import re
import shutil
import stat
import string
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import uuid
from datetime import (
    datetime,
    timezone,
)
from enum import Enum
from json import JSONDecodeError
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Generator,
    List,
    Optional,
    Tuple,
)

from filelock import FileLock

if TYPE_CHECKING:
    from fastapi import FastAPI

from urllib.parse import urlparse

from local_filesystem_service.backends.storage_backend_interface import (
    REDIRECT_NATIVE_METADATA_HEADER,
    EtagMismatchError,
    FolderMode,
    ListEntry,
    Metadata,
    MetadataKeyNotFoundError,
    OptimisticLockingSupport,
    ReadOnlyError,
    RedirectUploadResult,
    RedirectUploadState,
    StorageBackendInterface,
    VersionInfo,
    VersionsOrder,
    folder_destination_error,
)
from local_filesystem_service.etag import etag_for_identity

VERSION_SUFFIX_PATTERN = re.compile(r".*;[0-9]+$")
REDIRECT_UPLOAD_METADATA_TTL_SECONDS = 60 * 60
# Upload ids and redirect upload tokens name directories under uploads/, so they are restricted to a
# character set that cannot express a path ("." / ".." / separators / drive letters).
_UPLOAD_ID_PATTERN = re.compile(r"[a-zA-Z0-9_-]+")
# At most 10 digits (uint32 needs 10), so int() never meets Python's 4300-digit conversion limit
_PART_NUMBER_PATTERN = re.compile(r"[0-9]{1,10}")
# Part numbers are uint32 in the API (MultipartUploadPart.part_number)
_MAX_PART_NUMBER = 2**32 - 1
# Response header of a multipart part upload and the completion header the client must hand back for that part.
# Its value is an opaque receipt (the SHA-256 of the stored part), never a filesystem path: the service locates
# parts from its own upload session state, so a client cannot point completion at another file.
UPLOAD_PART_RECEIPT_HEADER = "x-nvidia-storage-part-receipt"

# Limits used by FileSystemProvider.is_pathname_valid. A single name is capped at 255 units on
# the common local filesystems (bytes on ext4/xfs/APFS, UTF-16 code units on NTFS). Whole paths
# are capped by Linux PATH_MAX on POSIX and by the extended-length limit on Windows, since this
# provider uses ``\\?\`` paths there.
_MAX_NAME_LENGTH = 255
_POSIX_MAX_PATH_BYTES = 4096
_WINDOWS_MAX_PATH_CHARS = 32767
_WINDOWS_RESERVED_CHARS = frozenset('<>:"/\\|?*') | frozenset(chr(code) for code in range(32))
_WINDOWS_RESERVED_NAMES = frozenset(["CON", "PRN", "AUX", "NUL"] + [f"COM{n}" for n in range(1, 10)] + [f"LPT{n}" for n in range(1, 10)])


def _utf16_length(text: str) -> int:
    """Length of ``text`` in UTF-16 code units, the unit Windows path limits are counted in."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


class NoVersionFoundException(Exception):
    """Raised when no versions found for a resource address."""

    def __init__(self, resource_address: str):
        self.resource_address = resource_address
        super().__init__(f"No versions found for resource address: {resource_address}")


class FolderSimulationMode(Enum):
    NATIVE = 0
    NO_EMPTY = 1
    PLACEHOLDER_FILE = 2

    def __eq__(self, other):
        return self.value == other.value


def _as_url_path(relative_path: str) -> str:
    """Render a relative filesystem path as the path part of a URL.

    os.path.relpath returns OS-native separators, so on Windows a resource
    address built from one comes back with backslashes -- which is not a valid
    URL path, and breaks the invariant that the versioned address extends the
    plain one.
    """
    return relative_path.replace(os.sep, "/") if os.sep != "/" else relative_path


class FileSystemProvider(StorageBackendInterface):
    # Example schema to use when creating resource identities, making them routable and connected to this instance
    # of the file system provider when using the same netloc as the base_uri
    IDENTITY_SCHEMA = "file-storage-id"

    def __init__(
        self,
        static_dir: str,
        base_uri: str,
        test_folder_mode: str,
        read_only: bool = False,
        versioned: bool = True,
    ) -> None:
        # Read-only and versioning are per-instance so the running service can be served
        # read-only / unversioned while test-data generators keep a writable, versioned
        # provider for fixture setup (they manipulate the backend directly, out of band).
        self._read_only = read_only
        self._versioned = versioned
        self._base_uri = base_uri
        self._static_dir = static_dir
        if not self._base_uri.endswith("/"):
            self._base_uri += "/"
        self._content_dir = os.path.join(static_dir, "content")
        if test_folder_mode == "native":
            self._test_folder_mode = FolderSimulationMode.NATIVE
        elif test_folder_mode == "no_empty":
            self._test_folder_mode = FolderSimulationMode.NO_EMPTY
        elif test_folder_mode == "hybrid":
            self._test_folder_mode = FolderSimulationMode.PLACEHOLDER_FILE
        else:
            raise ValueError(f"Got invalid value for test_folder_mode: {test_folder_mode}, use one of 'native', 'no_empty', 'hybrid'")
        os.makedirs(FileSystemProvider._to_extended_path(self._content_dir), exist_ok=True)
        self._versions_dir = os.path.join(static_dir, "versions")
        os.makedirs(FileSystemProvider._to_extended_path(self._versions_dir), exist_ok=True)
        self._metadata_dir = os.path.join(static_dir, "metadata")
        os.makedirs(FileSystemProvider._to_extended_path(self._metadata_dir), exist_ok=True)
        self._native_metadata_dir = os.path.join(static_dir, "native_metadata")
        os.makedirs(FileSystemProvider._to_extended_path(self._native_metadata_dir), exist_ok=True)
        self._native_metadata_support_scope_dir = os.path.join(static_dir, "native_metadata_support_scope")
        os.makedirs(FileSystemProvider._to_extended_path(self._native_metadata_support_scope_dir), exist_ok=True)
        self._uploads_dir = os.path.join(static_dir, "uploads")
        os.makedirs(FileSystemProvider._to_extended_path(self._uploads_dir), exist_ok=True)
        # Highest version number an address has ever used, recorded when obliterate removes every version. See
        # _new_version_path(): without it a recreated object restarts at ";0" and gets back the identity, and so
        # the ETag, of the object that was obliterated. Flat directory of fixed-length, hash-named records; see
        # _version_floor_path().
        self._version_floor_dir = os.path.join(static_dir, "version_floors")
        os.makedirs(FileSystemProvider._to_extended_path(self._version_floor_dir), exist_ok=True)
        # Lock for thread-safe version creation
        self._version_lock = threading.Lock()
        # Check if we can set permissions and remember that
        try:
            testpath = pathlib.Path(self._versions_dir) / f"test_permissions.{''.join(random.choices(string.ascii_lowercase, k=6))}"
            self._test_if_open_for_write_denied(testpath)
            self._respects_permissions = True
        except AssertionError:
            # That didn't work, need to remember this
            self._respects_permissions = False

    @property
    def base_uri(self) -> str:
        """Base URI for this storage backend instance."""
        return self._base_uri

    def folder_mode(self) -> FolderMode:
        """Get the folder mode for this storage backend.

        Maps the internal FolderSimulationMode to the interface's FolderMode.

        Returns:
            FolderMode enum from the interface.
        """
        if self._test_folder_mode == FolderSimulationMode.NATIVE:
            return FolderMode.NATIVE
        elif self._test_folder_mode == FolderSimulationMode.NO_EMPTY:
            return FolderMode.NO_EMPTY
        elif self._test_folder_mode == FolderSimulationMode.PLACEHOLDER_FILE:
            return FolderMode.HYBRID
        else:
            raise ValueError(f"Unknown folder simulation mode: {self._test_folder_mode}")

    def does_respect_permissions(self):
        # Return whether the constructor tested succesfully that this FileSystemProvider respects file permissions
        # If not, set_permissions doesn't make much sense. This can happen when run as root, or in a container.
        return self._respects_permissions

    def get_optimistic_locking_support(self) -> OptimisticLockingSupport:
        """FileSystemProvider supports optimistic locking and fail_if_exists for all operations."""
        return OptimisticLockingSupport(
            write=True,
            delete=True,
            copy=True,
            move=True,
            write_fail_if_exists=True,
            copy_fail_if_exists=True,
            move_fail_if_exists=True,
        )

    def check_read_permission_on_address(self, resource_address: str) -> bool:
        path = self.force_relative_path(resource_address)
        if self._is_versioned_address(resource_address):
            # Check permissions in versions directory for versioned addresses
            return FileSystemProvider.check_read_permission(FileSystemProvider._to_extended_path(os.path.join(self._versions_dir, path)))
        else:
            # Check permissions in content directory for regular addresses
            return FileSystemProvider.check_read_permission(FileSystemProvider._to_extended_path(os.path.join(self._content_dir, path)))

    def check_write_permission_on_address(self, resource_address: str) -> bool:
        """Check prospective write permission without creating filesystem state."""
        if not self.is_address_valid(resource_address):
            raise ValueError(f"Invalid resource address: {resource_address}")
        if self._is_versioned_address(resource_address):
            raise ValueError(f"Cannot write to individual version address: {resource_address}")
        if self.is_dir(resource_address):
            raise IsADirectoryError(f"{resource_address} is a directory")

        relative_path = self.force_relative_path(resource_address)
        destination_path = os.path.join(self._content_dir, relative_path)
        destination_dir = os.path.dirname(destination_path) or self._content_dir
        existing_parent = self._nearest_existing_parent(destination_dir)

        if not os.path.isdir(FileSystemProvider._to_extended_path(existing_parent)):
            raise NotADirectoryError(f"Parent path is not a directory: {existing_parent}")
        if not FileSystemProvider._is_sub_path(existing_parent, self._content_dir):
            raise PermissionError(f"Refusing to write outside of allowed directory: {destination_path}")

        FileSystemProvider.check_write_permission(existing_parent)
        extended_destination_path = FileSystemProvider._to_extended_path(destination_path)
        if os.path.exists(extended_destination_path):
            FileSystemProvider.check_read_permission(extended_destination_path)
        return True

    def _nearest_existing_parent(self, path: str) -> str:
        candidate = FileSystemProvider._strip_extended_prefix(path)
        content_dir = FileSystemProvider._strip_extended_prefix(self._content_dir)
        while not os.path.exists(FileSystemProvider._to_extended_path(candidate)):
            parent = os.path.dirname(candidate)
            if candidate == parent or not FileSystemProvider._is_sub_path(parent, content_dir):
                return content_dir
            candidate = parent
        return candidate

    @staticmethod
    def check_read_permission(path: str) -> bool:
        """Test if the path can actually be read from."""
        if platform.system() == "Windows":
            # No easy way to check, fall through to read attempt
            pass
        else:
            # Check the read bit via stat
            if not FileSystemProvider._can_user_read(path):
                raise PermissionError
        with open(path, "rb") as f:
            if not f.readable():
                raise PermissionError
            else:
                # Try to provode another PermissionError by reading the first 10 bytes
                f.readline(10)
        return True

    @staticmethod
    def check_write_permission(path: str) -> bool:
        """Test if the path is writable without creating or modifying it."""
        extended_path = FileSystemProvider._to_extended_path(path)
        if platform.system() == "Windows":
            if not os.access(extended_path, os.W_OK):
                raise PermissionError
        else:
            if not FileSystemProvider._can_user_write(extended_path):
                raise PermissionError
        return True

    def exists(self, resource_address: str) -> bool:
        if self._is_versioned_address(resource_address):
            return self._versioned_exists(resource_address)
        else:
            path = self.force_relative_path(resource_address)
            full_path = FileSystemProvider._to_extended_path(os.path.join(self._content_dir, path))
            if self._test_folder_mode == FolderSimulationMode.NATIVE:
                return os.path.exists(full_path)
            elif path == "":
                # The root is the advertised top-level address: it exists (and is enumerable) even while empty,
                # unlike an empty sub-folder, which the simulated folder modes report as absent.
                return os.path.isdir(full_path)
            else:
                if os.path.exists(full_path) and os.path.isdir(full_path):
                    # Special case - we report existence of non-native folders only if the directory is non-empty
                    return len(os.listdir(full_path)) > 0
                else:
                    return os.path.exists(full_path)

    def _is_versioned_address(self, resource_address: str) -> bool:
        """Check if the resource address has a version suffix (;version_number)."""
        # Parse the URI to extract only the path component
        # urlparse separates a trailing ;version into params for HTTP(S).
        # urlsplit keeps it in the path, where checkpoint filenames need it.
        parsed_address = urllib.parse.urlsplit(resource_address)
        path = parsed_address.path
        return VERSION_SUFFIX_PATTERN.match(path) is not None

    def _versioned_exists(self, resource_address: str) -> bool:
        """Check if a versioned address exists in the "versions" directory."""
        if not self._is_versioned_address(resource_address):
            raise ValueError(f"{resource_address} is not a versioned address, but handed into _versioned_exists")
        path = self.force_relative_path(resource_address)
        return os.path.exists(FileSystemProvider._to_extended_path(os.path.join(self._versions_dir, path)))

    def _version_path_exists(self, path: str) -> bool:
        return os.path.exists(FileSystemProvider._to_extended_path(os.path.join(self._versions_dir, path)))

    def is_file(self, resource_address: str) -> bool:
        if self._is_versioned_address(resource_address):
            path = self.force_relative_path(resource_address)
            return self._versioned_exists(resource_address) and os.path.isfile(
                FileSystemProvider._to_extended_path(os.path.join(self._versions_dir, path))
            )
        else:
            path = self.force_relative_path(resource_address)
            return self.exists(resource_address) and os.path.isfile(
                FileSystemProvider._to_extended_path(os.path.join(self._content_dir, path))
            )

    def is_dir(self, resource_address: str) -> bool:
        path = self.force_relative_path(resource_address)
        return self.exists(resource_address) and os.path.isdir(FileSystemProvider._to_extended_path(os.path.join(self._content_dir, path)))

    def create_folder(self, resource_address: str) -> None:
        self._ensure_writable("CreateFolder")
        path = self.force_relative_path(resource_address)
        full_path = os.path.join(self._content_dir, path)
        extended_full_path = FileSystemProvider._to_extended_path(full_path)

        # Check if a file exists at this path
        if os.path.exists(extended_full_path) and os.path.isfile(extended_full_path):
            raise FileExistsError("A file exists at the requested folder path")

        # In no_empty mode, do not bother to create the folder. Uploads will do that as a side effect
        if self._test_folder_mode == FolderSimulationMode.NO_EMPTY:
            return

        # Create the folder (and parents if needed)
        pathlib.Path(extended_full_path).mkdir(parents=True, exist_ok=True)

        # If in PLACEHOLDER mode, create the .folder file that keeps the folder alive
        if self._test_folder_mode == FolderSimulationMode.PLACEHOLDER_FILE:
            placeholder = FileSystemProvider._to_extended_path(os.path.join(full_path, ".folder"))
            if not os.path.exists(placeholder):
                with open(placeholder, "wt"):
                    pass
                assert os.path.exists(placeholder)

    def create_identity_from_resource_address(self, resource_address: str) -> str:
        """Create an identity from a resource_address."""
        if self._is_versioned_address(resource_address):
            # If the address is already versioned, use it directly
            path = self.force_relative_path(resource_address)
            version_path = os.path.join(self._versions_dir, path)
            return self.create_identity_from_version_path(version_path)
        else:
            # For non-versioned addresses, find the latest version
            if self.is_dir(resource_address):
                raise ValueError("Program error: Cannot create identity for a folder: {resource_address}")
            return self.create_identity_from_version_path(self._latest_version_path(resource_address))

    @staticmethod
    def string_to_base64(value: str) -> str:
        return base64.urlsafe_b64encode(value.encode()).decode()

    @staticmethod
    def base64_to_string(value: str) -> str:
        return base64.urlsafe_b64decode(value).decode()

    def _wrap_identity_in_url(self, identity: str) -> str:
        parsed = urllib.parse.urlparse(self._base_uri)
        return f"{FileSystemProvider.IDENTITY_SCHEMA}://{parsed.netloc}/{identity}"

    def _canonical_identity_path(self, path: str) -> str:
        """The path form embedded in an identity: relative to the storage root, with URL separators.

        Identities are handed to clients (resource-identity header, ResourceInfo.resource_identity, Copy/Move
        and versioning responses), so they must not carry the server's filesystem layout: an absolute path
        discloses the storage root, and for a relative static dir the process CWD as well. Relative to the
        storage root the encoding is also byte-identical whichever code path produced it -- the point of
        canonicalizing at all, since the ETag is a function of the identity and the glob/stat path arrives
        absolute while the write path arrives static-dir-relative. Separators are normalized to "/" so an
        identity minted on Windows and one minted on Linux for the same version are the same string.

        The extended-length prefix is stripped first. Paths reach here from callers that already converted
        them for the Win32 API (stat() hands _stat() an extended path), and os.path.relpath treats
        "\\\\?\\C:\\store" and "C:\\store" as different mounts -- it raises
        ValueError("path is on mount '\\\\?\\C:', start on mount 'C:'") rather than returning a relative path.
        """
        stripped = FileSystemProvider._strip_extended_prefix(path)
        static_dir = FileSystemProvider._strip_extended_prefix(self._static_dir)
        relative = os.path.relpath(os.path.abspath(stripped), os.path.abspath(static_dir))
        return relative.replace(os.sep, "/")

    def _resolve_identity_path(self, identity_path: str) -> str:
        """Inverse of _canonical_identity_path: an identity path back to a real path inside the store.

        The identity payload is client-supplied -- it is base64 of JSON that a client can mint itself -- so
        the resolved path is never trusted: whatever it decodes to must land inside _versions_dir or
        _content_dir, or it is rejected. Without that check an identity of {"path": "/etc/hostname"} or
        {"path": "../../../etc/hostname"} reads an arbitrary host file through Read/Stat by identity.

        Two encodings are accepted, in order, and the first one that lands inside the store wins:
          1. storage-root-relative (what _canonical_identity_path mints today), joined onto the static dir;
          2. the path exactly as embedded, for identities minted before identities became root-relative.
             Those carry os.path.normpath() of the server-side path: absolute when the static dir was
             absolute, process-CWD-relative when it was not. Both still resolve, which is what the
             identities-are-opaque contract promises -- clients hand back what they were given and cannot
             know a server-side encoding changed. _check_previous_version() compares resolved paths rather
             than encoded strings for the same reason.
        """
        candidates = []
        if not os.path.isabs(identity_path) and not os.path.isabs(identity_path.replace("/", os.sep)):
            candidates.append(os.path.normpath(os.path.join(self._static_dir, *identity_path.split("/"))))
        candidates.append(os.path.normpath(identity_path.replace("/", os.sep)))

        roots = [self._versions_dir, self._content_dir]
        for candidate in candidates:
            if FileSystemProvider._is_sub_path(candidate, roots):
                return candidate
        raise ValueError(f"Invalid resource identity, path resolves outside the storage root: {identity_path}")

    def create_identity_from_version_path(self, path: str) -> str:
        identity = FileSystemProvider.string_to_base64(json.dumps({"path": self._canonical_identity_path(path)}))
        return self._wrap_identity_in_url(identity)

    @staticmethod
    def _identity_and_netloc_from_identity(resource_identity: str) -> Tuple[str, str]:
        parsed = urlparse(resource_identity)
        if parsed.scheme != FileSystemProvider.IDENTITY_SCHEMA:
            raise ValueError(f"Invalid resource identity, expected schema '{FileSystemProvider.IDENTITY_SCHEMA}': {resource_identity}")
        path = parsed.path
        if path.startswith("/"):
            path = path[1:]
        return path, parsed.netloc

    @staticmethod
    def _decode_identity_path(identity: str, resource_identity: str) -> str:
        """Decode the base64/JSON identity payload and extract its 'path'.

        This is the single strict decoder for identity payloads. It normalizes
        every malformed-payload failure into a ValueError so callers surface an
        INVALID_ARGUMENT/400 rather than leaking INTERNAL/500: bad base64
        (binascii.Error/UnicodeDecodeError) and non-JSON (json.JSONDecodeError)
        are already ValueError subclasses, while a wrong JSON shape (e.g. {} or a
        list, missing/non-string 'path') would otherwise raise KeyError/TypeError.
        """
        try:
            decoded = FileSystemProvider.base64_to_string(identity)
            json_identity = json.loads(decoded)
            full_path = json_identity["path"]
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"Invalid resource identity, malformed identity payload: {resource_identity}") from exc
        if not isinstance(full_path, str):
            raise ValueError(f"Invalid resource identity, 'path' must be a string: {resource_identity}")
        return full_path

    def address_from_identity(self, resource_identity: str) -> str:
        identity, netloc = FileSystemProvider._identity_and_netloc_from_identity(resource_identity)
        parsed_base = urllib.parse.urlparse(self._base_uri)
        if netloc != parsed_base.netloc:
            raise ValueError(
                f"Invalid resource identity, netloc is different from configured base URI '{self._base_uri}': {resource_identity}"
            )
        full_path = self._resolve_identity_path(FileSystemProvider._decode_identity_path(identity, resource_identity))
        if FileSystemProvider._is_sub_path(full_path, self._content_dir):
            # A content-path identity (FileFolder.List, the Stat fallback) already names the plain address: there
            # is no version suffix to drop, and taking it relative to the versions dir would yield "../content/..."
            # and strip it down to the storage root.
            return self._base_uri + _as_url_path(os.path.relpath(full_path, self._content_dir))
        rel_path = os.path.relpath(full_path, self._versions_dir)
        # Drop everything after the last semicolon
        parts = rel_path.split(";")[:-1]
        return self._base_uri + _as_url_path(";".join(parts))

    def url_from_identity(self, resource_identity: str) -> str:
        """Convert a resource identity to the full URL including version.

        Unlike address_from_identity(), this preserves the version suffix
        in the URL, which is needed for operations on specific versions (like copy).
        """
        identity, netloc = FileSystemProvider._identity_and_netloc_from_identity(resource_identity)
        parsed_base = urllib.parse.urlparse(self._base_uri)
        if netloc != parsed_base.netloc:
            raise ValueError(
                f"Invalid resource identity, netloc is different from configured base URI '{self._base_uri}': {resource_identity}"
            )
        full_path = self._resolve_identity_path(FileSystemProvider._decode_identity_path(identity, resource_identity))

        # Determine if path is in versions_dir or content_dir and compute relative path accordingly
        norm_full_path = os.path.normpath(full_path)
        norm_versions_dir = os.path.normpath(self._versions_dir)
        norm_content_dir = os.path.normpath(self._content_dir)

        if norm_full_path.startswith(norm_versions_dir + os.sep) or norm_full_path == norm_versions_dir:
            rel_path = os.path.relpath(full_path, self._versions_dir)
        elif norm_full_path.startswith(norm_content_dir + os.sep) or norm_full_path == norm_content_dir:
            rel_path = os.path.relpath(full_path, self._content_dir)
        else:
            # Fallback - shouldn't happen in normal usage
            rel_path = os.path.relpath(full_path, self._versions_dir)

        # Keep the version suffix (unlike address_from_identity which strips it)
        return self._base_uri + _as_url_path(rel_path)

    def create_identity_from_path(self, path: str) -> str:
        """Create an identity from a path."""
        if os.path.isdir(path):
            raise ValueError(f"Cannot create Identity for folder: {path}")
        identity = FileSystemProvider.string_to_base64(json.dumps({"path": self._canonical_identity_path(path)}))
        return self._wrap_identity_in_url(identity)

    def get_path_from_identity(self, resource_identity: str) -> str:
        """Convert identity back to a path."""
        identity, _ = FileSystemProvider._identity_and_netloc_from_identity(resource_identity)
        return self._resolve_identity_path(FileSystemProvider._decode_identity_path(identity, resource_identity))

    def get_full_path_from_address(self, resource_address: str) -> str:
        """Convert resource address to full file system path."""
        relative_path = self.force_relative_path(resource_address)
        if self._is_versioned_address(resource_address):
            return os.path.join(self._versions_dir, relative_path)
        else:
            return os.path.join(self._content_dir, relative_path)

    def enumerate(self, resource_address: str, start_index: int = 0, limit: Optional[int] = None) -> Generator[List[ListEntry], None, None]:
        """Enumerate is a recursive list with optional pagination support.

        Args:
            resource_address: The resource address to enumerate
            start_index: Index to start from (for pagination)
            limit: Maximum number of items to return (for early termination)
        """
        path = self.force_relative_path(resource_address)
        current_index = 0
        items_yielded = 0

        for root, dirs, files in os.walk(FileSystemProvider._to_extended_path(os.path.join(self._content_dir, path))):
            # Strip extended path prefix from root for consistent path operations
            # os.walk returns extended paths when given extended input on Windows
            normalized_root = FileSystemProvider._strip_extended_prefix(root)

            entries: List[ListEntry] = []
            # Skip directories - enumerate only returns files per interface spec

            for name in files:
                if self._test_folder_mode == FolderSimulationMode.PLACEHOLDER_FILE and name == ".folder":
                    # Suppress outputting the magic file
                    continue

                # Check if we should process this item
                if current_index < start_index:
                    current_index += 1
                    continue
                if limit is not None and items_yielded >= limit:
                    if entries:
                        yield entries
                    return

                full_path = os.path.join(normalized_root, name)
                # Resource addresses are URIs, so their paths always use forward
                # slashes even when the backing filesystem uses Windows separators.
                sub_address = os.path.relpath(full_path, self._content_dir).replace(os.sep, "/")
                resource_address = self._base_uri + sub_address
                try:
                    stat_result = os.stat(FileSystemProvider._to_extended_path(full_path))
                    metadata = Metadata(
                        data_object_size=stat_result.st_size,
                        last_modified_timestamp=datetime.fromtimestamp(stat_result.st_mtime, tz=timezone.utc),
                        native_metadata=self._load_native_metadata_for_latest_version(resource_address),
                        native_metadata_support_scope=self._load_native_metadata_support_scope_for_latest_version(resource_address),
                    )
                    # Carry the identity so AddressInfo.etag can be populated: without it every enumerated
                    # entry reports etag == "", which reads as "this backend exposes no validator" even though
                    # Stat on the same object returns one, and forces a per-file Stat to use address+etag at all.
                    # Derived the same way Stat does, so the two agree. An entry whose versions are gone (a
                    # deleted object still present in the content dir) simply carries no identity, as before.
                    try:
                        entry_identity = self.create_identity_from_version_path(self._latest_version_path(resource_address))
                    except (NoVersionFoundException, FileNotFoundError, ValueError):
                        entry_identity = None
                    entries.append(
                        ListEntry(
                            resource_address=resource_address,
                            metadata=metadata,
                            resource_identity=entry_identity,
                        )
                    )
                    current_index += 1
                    items_yielded += 1
                except (OSError, PermissionError):
                    # Skip files we can't stat
                    pass

            if entries:
                yield entries

    def _new_version_path(self, resource_address: str) -> str:
        """Path of the next version for an address. Version numbers are never reused.

        The identity names the version path and the ETag is a function of the identity, so reusing a number
        would hand a recreated object the ETag of the one it replaced: a client holding that ETag from before an
        obliterate (unversioned Delete) would pass If-Match against different content -- the ABA case a strong
        validator must rule out. obliterate() records the highest number it removed, and numbering resumes
        above it.
        """
        if self.is_dir(resource_address):
            raise ValueError(f"Cannot create new version for folder path: {resource_address}")
        all_versions, _ = self.enumerate_versions(resource_address)
        # Parse out the version numbers, convert to int
        max_version = max(
            (
                (int(v.sorting_key) if v.sorting_key is not None else int(self.get_path_from_identity(v.resource_identity).split(";")[-1]))
                for v in all_versions
            ),
            default=-1,
        )
        floor = self._read_version_floor(resource_address)
        if floor is not None:
            max_version = max(max_version, floor)
        path = self.force_relative_path(resource_address)
        return os.path.join(self._versions_dir, path + ";" + str(max_version + 1))

    def _version_floor_path(self, resource_address: str) -> str:
        """Path of the version-floor record for an address.

        Records live in one flat directory, named by the SHA-256 of the address's relative path. Mirroring the
        address hierarchy instead lets one address's record collide with another address: the record for "a"
        sits where the folder for "a;floor/child" would, so whichever is written first blocks the other for
        good. A fixed-length hex name has no separators, so no address can produce a path inside or on top of
        another record. The path is case-folded where the filesystem is case-insensitive, so the addresses that
        share a version history also share a floor.
        """
        relative_path = os.path.normcase(self.force_relative_path(resource_address))
        key = hashlib.sha256(relative_path.encode("utf-8")).hexdigest()
        return os.path.join(self._version_floor_dir, key)

    def _read_version_floor(self, resource_address: str) -> Optional[int]:
        extended = FileSystemProvider._to_extended_path(self._version_floor_path(resource_address))
        try:
            with open(extended, "r", encoding="utf-8") as floor_file:
                return int(floor_file.read().strip())
        except FileNotFoundError:
            return None

    def _record_version_floor(self, resource_address: str, version_number: int) -> None:
        """Remember that version_number was used at this address. Callers hold the write lock."""
        current = self._read_version_floor(resource_address)
        if current is not None and current >= version_number:
            return
        floor_path = self._version_floor_path(resource_address)
        with open(FileSystemProvider._to_extended_path(floor_path), "w", encoding="utf-8") as floor_file:
            floor_file.write(str(version_number))

    def _latest_version_path(self, resource_address: str) -> str:
        versioned_paths = self._version_paths_for_resource(resource_address)
        if len(versioned_paths) == 0:
            raise NoVersionFoundException(resource_address)
        return versioned_paths[-1]

    def _load_native_metadata_for_latest_version(self, resource_address: str) -> Dict[str, Any]:
        try:
            return self._load_native_metadata_for_version_path(self._latest_version_path(resource_address))
        except NoVersionFoundException:
            return {}

    def _load_native_metadata_support_scope_for_latest_version(self, resource_address: str) -> Optional[str]:
        try:
            return self._load_native_metadata_support_scope_for_version_path(self._latest_version_path(resource_address))
        except NoVersionFoundException:
            return None

    def _version_paths_for_resource(self, resource_address: str) -> List[str]:
        path = self.force_relative_path(resource_address)
        version_glob = FileSystemProvider._to_extended_path(f"{glob.escape(os.path.join(self._versions_dir, path))};*")
        versions = glob.glob(version_glob)

        # Strip extended path prefix from paths returned by glob.
        normalized_versions = [FileSystemProvider._strip_extended_prefix(v) for v in versions]
        matching_versions = [v for v in normalized_versions if VERSION_SUFFIX_PATTERN.match(v)]
        return sorted(matching_versions, key=lambda version_path: int(version_path.rsplit(";", 1)[-1]))

    def enumerate_versions(
        self, resource_address: str, start_index: int = 0, limit: Optional[int] = None
    ) -> Tuple[List[VersionInfo], VersionsOrder]:
        """
        Enumerate the versions of a file. Those are stored with ';<version>' suffix.

        Args:
            resource_address: The resource address to enumerate versions for
            start_index: Index to start from (for pagination)
            limit: Maximum number of versions to return

        Returns:
            Tuple[List[VersionInfo], VersionsOrder]:
                A tuple containing:
                - A list of VersionInfo objects representing each file version.
                - An enum representing the version ordering.
        """
        if self.is_dir(resource_address):
            raise ValueError(f"Cannot enumerate versions of folder {resource_address}")
        versioned_paths = self._version_paths_for_resource(resource_address)

        # Apply pagination
        end_index = start_index + limit if limit is not None else len(versioned_paths)
        paged_paths = versioned_paths[start_index:end_index]

        # Only process versions in the current page
        entries = []
        for version_path in paged_paths:
            version_number = int(version_path.split(";")[-1])
            stat_result = os.stat(FileSystemProvider._to_extended_path(version_path))
            resource_identity = self.create_identity_from_version_path(version_path)
            # Create version-specific resource address
            version_resource_address = f"{resource_address};{version_number}"

            entries.append(
                VersionInfo(
                    resource_identity=resource_identity,
                    metadata=Metadata(
                        data_object_size=stat_result.st_size,
                        last_modified_timestamp=datetime.fromtimestamp(stat_result.st_mtime, tz=timezone.utc),
                        native_metadata=self._load_native_metadata_for_version_path(version_path),
                        native_metadata_support_scope=self._load_native_metadata_support_scope_for_version_path(version_path),
                    ),
                    sorting_key=f"{version_number:010d}",
                    resource_address=version_resource_address,
                )
            )
        return (
            entries,
            VersionsOrder.BY_KEY,
        )

    def stat(self, resource_address: str) -> VersionInfo:
        """Stat just checks a single file.

        For non-versioned addresses, returns the metadata of the latest version
        with the identity pointing to the versioned file in _versions_dir.
        This ensures the identity matches what write_version returns, which is
        required for optimistic locking to work correctly.
        """
        path = self.force_relative_path(resource_address)
        if self._is_versioned_address(resource_address):
            # For versioned addresses, look in the versions directory
            # _stat() converts to an extended path itself for the Win32 calls; hand it the plain path so the
            # identity it mints is canonicalized against the plain static dir (see _canonical_identity_path).
            full_path = os.path.join(self._versions_dir, path)
            return self._stat(full_path)
        else:
            # For regular addresses, get metadata from content directory but
            # return identity from the latest version in versions directory
            content_path = os.path.join(self._content_dir, path)
            extended_content_path = FileSystemProvider._to_extended_path(content_path)

            if not os.path.exists(extended_content_path):
                raise FileNotFoundError(f"Resource not found: {resource_address}")
            if os.path.isdir(extended_content_path):
                raise IsADirectoryError(f"{resource_address} is a directory")

            FileSystemProvider.check_read_permission(extended_content_path)
            size = os.path.getsize(extended_content_path)
            modification_time = os.path.getmtime(extended_content_path)
            modification_dt = datetime.fromtimestamp(modification_time, tz=timezone.utc)

            # Get the identity from the latest version in _versions_dir
            try:
                latest_version_path = self._latest_version_path(resource_address)
                resource_identity = self.create_identity_from_version_path(latest_version_path)
                native_metadata = self._load_native_metadata_for_version_path(latest_version_path)
                native_metadata_support_scope = self._load_native_metadata_support_scope_for_version_path(latest_version_path)
            except NoVersionFoundException:
                # No versions exist yet - this shouldn't happen for a file that exists
                # Fall back to creating identity from content path
                resource_identity = self.create_identity_from_path(content_path)
                native_metadata = {}
                native_metadata_support_scope = None

            return VersionInfo(
                resource_identity=resource_identity,
                metadata=Metadata(
                    data_object_size=size,
                    last_modified_timestamp=modification_dt,
                    native_metadata=native_metadata,
                    native_metadata_support_scope=native_metadata_support_scope,
                ),
            )

    def stat_identity(self, resource_identity: str) -> VersionInfo:
        """Get metadata for a specific version by its identity.

        Unlike stat(), this method takes a resource_identity and returns metadata
        even if the address was deleted.
        """
        try:
            identity_path = self.get_path_from_identity(resource_identity)
            return self._stat(identity_path)
        except (ValueError, json.JSONDecodeError) as e:
            raise ValueError(f"Invalid resource identity: {resource_identity}") from e

    def _stat(self, full_path: str) -> VersionInfo:
        """Stat just checks a single file."""
        extended_path = FileSystemProvider._to_extended_path(full_path)
        if os.path.exists(extended_path):
            if not os.path.isdir(extended_path):
                FileSystemProvider.check_read_permission(extended_path)
                size = os.path.getsize(extended_path)
                modification_time = os.path.getmtime(extended_path)
                modification_dt = datetime.fromtimestamp(modification_time, tz=timezone.utc)
                return VersionInfo(
                    resource_identity=self.create_identity_from_path(full_path),
                    metadata=Metadata(
                        data_object_size=size,
                        last_modified_timestamp=modification_dt,
                        native_metadata=self._load_native_metadata_for_version_path(full_path),
                        native_metadata_support_scope=self._load_native_metadata_support_scope_for_version_path(full_path),
                    ),
                )
            else:
                raise IsADirectoryError(f"{full_path} is a directory")
        else:
            raise FileNotFoundError(f"Resource not found: {full_path}")

    def list_stat(self, resource_address: str, start_index: int = 0, limit: Optional[int] = None) -> tuple[list[str], list[ListEntry]]:
        """List files and directories in the specified resource address (non-recursively) with pagination support.

        Args:
            resource_address: The resource address to list
            start_index: Index to start from (for pagination)
            limit: Maximum number of items to return
        """
        path = self.force_relative_path(resource_address)
        full_path = os.path.join(self._content_dir, path)
        extended_full_path = FileSystemProvider._to_extended_path(full_path)

        # Get all directory entries first (we need to separate folders/files)
        all_entries = os.listdir(extended_full_path)
        folders = []
        files = []

        for name in all_entries:
            entry_path = os.path.join(full_path, name)
            extended_entry_path = FileSystemProvider._to_extended_path(entry_path)
            if os.path.isdir(extended_entry_path):
                folders.append(name)
            elif os.path.isfile(extended_entry_path):
                if self._test_folder_mode == FolderSimulationMode.PLACEHOLDER_FILE and name == ".folder":
                    continue
                files.append((name, entry_path))

        # Combine folders and files into single list with type tags for pagination
        all_items = [(name, True, None) for name in folders] + [(name, False, path) for name, path in files]

        # Apply pagination to unified list
        end_index = start_index + limit if limit is not None else len(all_items)
        paged_items = all_items[start_index:end_index]

        # Split back into folders and files
        paged_folders = [name for name, is_folder, _ in paged_items if is_folder]
        paged_file_items = [(name, entry_path) for name, is_folder, entry_path in paged_items if not is_folder]

        # Only stat files that are in the result page
        file_metadata = []
        for _, paged_entry_path in paged_file_items:
            try:
                if not paged_entry_path:
                    # Skip empty entry for mypy
                    continue
                extended_paged_entry_path = FileSystemProvider._to_extended_path(paged_entry_path)
                FileSystemProvider.check_read_permission(extended_paged_entry_path)
                size = os.path.getsize(extended_paged_entry_path)
                modification_time = os.path.getmtime(extended_paged_entry_path)
                modification_dt = datetime.fromtimestamp(modification_time, tz=timezone.utc)
                rel_path = os.path.relpath(paged_entry_path, full_path)
                file_metadata.append(
                    ListEntry(
                        resource_address=rel_path,
                        resource_identity=self.create_identity_from_path(paged_entry_path),
                        metadata=Metadata(
                            data_object_size=size,
                            last_modified_timestamp=modification_dt,
                            native_metadata=self._load_native_metadata_for_latest_version(
                                self._base_uri + os.path.relpath(paged_entry_path, self._content_dir)
                            ),
                            native_metadata_support_scope=self._load_native_metadata_support_scope_for_latest_version(
                                self._base_uri + os.path.relpath(paged_entry_path, self._content_dir)
                            ),
                        ),
                    )
                )
            except (PermissionError, OSError):
                # Skip files we can't read
                pass

        return paged_folders, file_metadata

    def list(self, resource_address: str) -> Tuple[List[str], List[str]]:
        """List immediate children of a folder, returning (subfolders, files)."""
        return self.list_(resource_address)

    def list_(self, resource_address: str):
        path = self.force_relative_path(resource_address)
        full_path = os.path.join(self._content_dir, path)
        extended_full_path = FileSystemProvider._to_extended_path(full_path)
        folders = []
        files = []

        if not os.path.exists(extended_full_path):
            raise FileNotFoundError(f"Resource address {resource_address} not found")

        for name in os.listdir(extended_full_path):
            sub_path = os.path.join(full_path, name)
            extended_sub_path = FileSystemProvider._to_extended_path(sub_path)
            if os.path.isdir(extended_sub_path):
                folders.append(name)
            elif os.path.isfile(extended_sub_path):
                if self._test_folder_mode == FolderSimulationMode.PLACEHOLDER_FILE and name == ".folder":
                    # Suppress outputting the magic file
                    continue
                files.append(name)

        return folders, files

    @staticmethod
    def read(identity_path: str) -> Generator[bytes, None, None]:
        """Read a file."""
        extended_path = FileSystemProvider._to_extended_path(identity_path)
        if os.path.exists(extended_path):
            with open(extended_path, "rb") as f:
                while chunk := f.read(1024):
                    yield chunk
        else:
            raise FileNotFoundError(f"Resource not found: {identity_path}")

    def read_from_address(self, resource_address: str) -> Generator[bytes, None, None]:
        """Read a file."""
        path = self.force_relative_path(resource_address)

        if self._is_versioned_address(resource_address):
            # Read from versions directory for versioned addresses
            full_path = os.path.join(self._versions_dir, path)
        elif self.is_dir(resource_address):
            raise ValueError("Cannot read from folder address: {resource_address}")
        else:
            # Read from content directory for regular addresses
            full_path = os.path.join(self._content_dir, path)

        extended_full_path = FileSystemProvider._to_extended_path(full_path)
        if os.path.exists(extended_full_path):
            with open(extended_full_path, "rb") as f:
                while chunk := f.read(1024):
                    yield chunk
        else:
            raise FileNotFoundError(f"Resource not found: {resource_address}")

    def read_from_identity(self, resource_identity: str) -> Generator[bytes, None, None]:
        """Read file content from a specific version by its identity."""
        try:
            identity_path = self.get_path_from_identity(resource_identity)
        except (ValueError, json.JSONDecodeError) as e:
            raise ValueError(f"Invalid resource identity: {resource_identity}") from e

        # Use the static read method with the decoded path
        yield from FileSystemProvider.read(identity_path)

    def _ensure_writable(self, operation: str = "This operation") -> None:
        """Reject a mutating backend operation when this provider is served read-only.

        Enforced at the backend boundary so every write path is covered uniformly —
        direct writes, redirect uploads, multipart completion, and folder/metadata
        mutations — regardless of the transport handler that reached this point.
        """
        if self._read_only:
            raise ReadOnlyError(operation)

    def _is_versioning_enabled(self) -> bool:
        """Whether this provider keeps a version history (versioned) or is unversioned."""
        return self._versioned

    def _remove_other_versions(self, resource_address: str, keep_version_path: str) -> None:
        """Delete every stored version of an address except ``keep_version_path``.

        Used by unversioned storage so an overwrite retains no readable history: the
        prior object identities point at version files that no longer exist, so a read
        of an old identity fails with NOT_FOUND rather than returning stale content.
        """
        keep_extended = FileSystemProvider._to_extended_path(keep_version_path)
        for version_path in self._version_paths_for_resource(resource_address):
            if FileSystemProvider.paths_eq(version_path, keep_version_path):
                continue
            extended_version_path = FileSystemProvider._to_extended_path(version_path)
            if FileSystemProvider.paths_eq(extended_version_path, keep_extended):
                continue
            FileSystemProvider.remove_file_if_exists(extended_version_path, self._versions_dir)
            self._delete_native_metadata_for_version_path(version_path)
            self._delete_native_metadata_support_scope_for_version_path(version_path)

    @contextlib.contextmanager
    def _write_lock(self):
        """The one cross-process lock that serializes version creation, deletion and move for this store.

        It is NOT reentrant -- filelock takes a fresh OS lock per instance, so a nested acquire in the same
        process deadlocks. Every operation that needs more than one step to be atomic therefore takes it once
        at the top and calls the _locked helpers below, instead of chaining the public methods.
        """
        lock_file_path = os.path.join(self._versions_dir, ".write_lock")
        pathlib.Path(os.path.dirname(lock_file_path)).mkdir(parents=True, exist_ok=True)
        with FileLock(lock_file_path):
            yield

    def write_version(
        self,
        resource_address: str,
        content: bytes,
        previous_version: Optional[str] = None,
        fail_if_exists: bool = False,
        native_metadata: Optional[Dict[str, Any]] = None,
        *,
        if_match_etag: Optional[str] = None,
    ) -> str:
        with self._write_lock():
            return self._write_version_locked(
                resource_address, content, previous_version, fail_if_exists, native_metadata, if_match_etag=if_match_etag
            )

    def _write_version_locked(
        self,
        resource_address: str,
        content: bytes,
        previous_version: Optional[str] = None,
        fail_if_exists: bool = False,
        native_metadata: Optional[Dict[str, Any]] = None,
        *,
        if_match_etag: Optional[str] = None,
    ) -> str:
        """write_version() with the write lock already held by the caller. See _write_lock()."""
        self._ensure_writable("Write")
        # First write the latest file
        if self.is_dir(resource_address):
            raise ValueError(f"Cannot write to folder addresses: {resource_address}")

        path = self.force_relative_path(resource_address)
        latest_version_path = os.path.join(self._content_dir, path)
        if latest_version_path.endswith("/"):
            latest_version_path = latest_version_path[:-1]
        extended_latest_version_path = FileSystemProvider._to_extended_path(latest_version_path)

        # Write content to a unique temp file first to avoid race conditions
        # between multiple processes (pytest-xdist workers)
        pathlib.Path(FileSystemProvider._to_extended_path(os.path.dirname(latest_version_path))).mkdir(parents=True, exist_ok=True)
        temp_fd, temp_path = tempfile.mkstemp(dir=os.path.dirname(extended_latest_version_path))
        try:
            os.write(temp_fd, content)
            os.close(temp_fd)

            self._check_preconditions(resource_address, previous_version, if_match_etag)
            # fail_if_exists is checked under the write lock so concurrent writes
            # serialize through the same critical section. The "latest" file under
            # _content_dir is the canonical "exists" indicator at this address.
            if fail_if_exists and os.path.exists(extended_latest_version_path):
                raise FileExistsError(f"Resource already exists at {resource_address}")
            if os.path.exists(extended_latest_version_path):
                FileSystemProvider.check_read_permission(extended_latest_version_path)

            # Get the next version path within the critical section
            version_path = self._new_version_path(resource_address)
            extended_version_path = FileSystemProvider._to_extended_path(version_path)
            pathlib.Path(FileSystemProvider._to_extended_path(os.path.dirname(version_path))).mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy(temp_path, extended_version_path)
                self._save_native_metadata_for_version_path(version_path, native_metadata)
                self._save_native_metadata_support_scope_for_version_path(version_path, resource_address)

                # Update the "latest" file after the version and sidecar have
                # been written, so a sidecar failure does not advance the address.
                os.replace(temp_path, extended_latest_version_path)
            except Exception:
                if os.path.exists(extended_version_path):
                    os.remove(extended_version_path)
                self._delete_native_metadata_for_version_path(version_path)
                self._delete_native_metadata_support_scope_for_version_path(version_path)
                raise

            # Unversioned storage keeps no history: once the new version is committed,
            # drop every prior version for this address so a read of a superseded
            # identity fails with NOT_FOUND instead of returning stale content.
            if not self._is_versioning_enabled():
                self._remove_other_versions(resource_address, version_path)
        finally:
            # Clean up temp file
            if os.path.exists(temp_path):
                os.unlink(temp_path)

        # Return the resource identity, not the relative path
        return self.create_identity_from_version_path(version_path)

    def _check_preconditions(self, resource_address: str, previous_version: Optional[str], if_match_etag: Optional[str]) -> None:
        """Validate whichever precondition the caller supplied while the caller holds the write lock.

        previous_version (deprecated, identity-typed) and if_match_etag (address+etag) are two independent
        preconditions, never translated into one another; a request may carry at most one of them.
        """
        if previous_version is not None and if_match_etag is not None:
            raise ValueError("previous_version and if_match_etag are mutually exclusive")
        self._check_previous_version(resource_address, previous_version)
        self._check_if_match_etag(resource_address, if_match_etag)

    def _require_live_object(self, resource_address: str, expected: str) -> None:
        """Fail a precondition on a plain address that currently holds nothing.

        A retained historical version must not satisfy a precondition on an address that currently holds
        nothing. Versioned Delete removes only the content file, so without this a conditional operation that
        lost a race against a concurrent Delete would still find "its" version in the versions dir and succeed:
        a second conditional delete would report success as a silent no-op, and a conditional copy or move
        would recreate a destination that was deleted in between.
        """
        if not self._is_versioned_address(resource_address):
            content_path = os.path.join(self._content_dir, self.force_relative_path(resource_address))
            if not os.path.isfile(FileSystemProvider._to_extended_path(content_path)):
                raise EtagMismatchError(resource_address, expected, "<no object exists>")

    def _check_if_match_etag(self, resource_address: str, if_match_etag: Optional[str]) -> None:
        """Validate an address+etag precondition while the caller holds the write lock.

        The ETag is an opaque validator compared by equality: the precondition holds when the ETag of the object
        currently at resource_address equals if_match_etag. No identity is involved on the caller's side.
        """
        if if_match_etag is None:
            return
        self._require_live_object(resource_address, if_match_etag)
        try:
            current_etag = etag_for_identity(self.create_identity_from_version_path(self._latest_version_path(resource_address)))
        except NoVersionFoundException:
            raise EtagMismatchError(resource_address, if_match_etag, "<no version exists>")
        if current_etag != if_match_etag:
            raise EtagMismatchError(resource_address, if_match_etag, current_etag)

    def _check_previous_version(self, resource_address: str, previous_version: Optional[str]) -> None:
        """Validate an expected latest identity while the caller holds the write lock.

        The comparison is on the version the identity names, not on the identity string: an identity minted
        before identities became storage-root-relative encodes the same version under a different string, and
        comparing strings would answer FAILED_PRECONDITION for an object nobody touched. _resolve_identity_path
        accepts both encodings; this keeps the precondition consistent with it.
        """
        if previous_version is None:
            return
        self._require_live_object(resource_address, previous_version)
        try:
            current_path = self._latest_version_path(resource_address)
            current_identity = self.create_identity_from_version_path(current_path)
        except NoVersionFoundException:
            raise EtagMismatchError(resource_address, previous_version, "<no version exists>")
        if current_identity == previous_version:
            return
        previous_path = self._identity_path_or_none(previous_version)
        if previous_path is not None and FileSystemProvider.paths_eq(previous_path, current_path):
            return
        raise EtagMismatchError(resource_address, previous_version, current_identity)

    def _identity_path_or_none(self, resource_identity: str) -> Optional[str]:
        """Resolve an identity to its version path, or None when it is not a resolvable identity at all."""
        try:
            return self.get_path_from_identity(resource_identity)
        except ValueError:
            return None

    def is_version_latest(self, resource_address: str, version_identity: str) -> bool:
        """Whether version_identity names the latest version at resource_address.

        Compares the versions the identities name, not the encoded strings, for the same reason as
        _check_previous_version(): an identity minted before identities became storage-root-relative names the
        same version under a different string. The handler pre-checks call this, so they agree with the
        commit-time check instead of answering FAILED_PRECONDITION/412 for an object nobody touched.

        Raises:
            FileNotFoundError: If no object exists at the resource address.
        """
        current_identity = self.stat(resource_address).resource_identity
        if current_identity == version_identity:
            return True
        current_path = self._identity_path_or_none(current_identity)
        previous_path = self._identity_path_or_none(version_identity)
        return current_path is not None and previous_path is not None and FileSystemProvider.paths_eq(previous_path, current_path)

    def current_version_identity(self, resource_identity: str) -> str:
        """The identity of the version a resource identity currently denotes.

        FileFolder.List (list_stat) and the Stat fallback mint identities on the content file rather than on a
        version. Such an identity means "whatever the address holds now", so the address+etag that replaces it
        must be derived from the address's current version: hashing the content-path identity would produce an
        ETag that no conditional operation ever matches. Version identities, and identities that do not
        resolve, are returned unchanged.
        """
        path = self._identity_path_or_none(resource_identity)
        if path is None or not FileSystemProvider._is_sub_path(path, self._content_dir):
            return resource_identity
        address = self._base_uri + _as_url_path(os.path.relpath(path, self._content_dir))
        try:
            return self.create_identity_from_version_path(self._latest_version_path(address))
        except (NoVersionFoundException, FileNotFoundError, ValueError):
            return resource_identity

    @staticmethod
    def _can_user_read(path):
        stat_result = os.stat(path)
        mode_string = stat.filemode(stat_result.st_mode)
        return "r" in mode_string

    @staticmethod
    def _can_user_write(path):
        stat_result = os.stat(path)
        mode_string = stat.filemode(stat_result.st_mode)
        return "w" in mode_string

    @staticmethod
    def _test_if_open_for_write_denied(test_path: pathlib.Path):
        if sys.platform == "linux":
            import errno
            import stat

            # Make the file exist and remove all perms
            try:
                if not test_path.exists():
                    test_path.touch()
                os.chmod(test_path, 0o000)

                # Verify mode really is 000 (defense against umask / weird fs)
                st = test_path.stat()
                if stat.S_IMODE(st.st_mode) != 0:
                    raise AssertionError(f"chmod ineffective; mode is {oct(stat.S_IMODE(st.st_mode))}")

                # Now assert open-for-write fails
                try:
                    with open(test_path, "wb") as f:
                        f.write(b"x")  # if this works, we'll fail below
                    raise AssertionError(f"open('wb') unexpectedly succeeded (permissions not enforced)")
                except OSError as e:
                    if e.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
                        raise AssertionError(f"open failed with unexpected errno {e.errno}: {e}") from e
            finally:
                if test_path.exists():
                    test_path.unlink()

    def set_permission(self, resource_address: str, can_read: bool):
        # First write the latest file
        path = self.force_relative_path(resource_address)
        latest_version_path = os.path.join(self._content_dir, path)
        extended_latest_version_path = FileSystemProvider._to_extended_path(latest_version_path)
        if not os.path.exists(extended_latest_version_path):
            raise Exception("Can't set permissions on a non-existent object")
        if platform.system() == "Windows":
            if can_read:
                # Reset file permissions to be those inherited from the folder
                subprocess.check_output(["icacls.exe", extended_latest_version_path, "/inheritance:e"], stderr=subprocess.STDOUT)
            else:
                # Remove the synchronization bit, disallowing reads on Windows
                user = os.environ.get("USERNAME")
                subprocess.check_output(["icacls.exe", extended_latest_version_path, "/deny", f"{user}:(S)"], stderr=subprocess.STDOUT)
        else:
            if can_read:
                # Set Read and Write bits
                subprocess.check_output(["chmod", "a+rw", extended_latest_version_path], stderr=subprocess.STDOUT)
            else:
                # Clear Read and Write bits
                subprocess.check_output(["chmod", "a-rw", extended_latest_version_path], stderr=subprocess.STDOUT)

    def copy(
        self,
        source_resource_address: str,
        destination_resource_address: str,
        fail_if_exists: bool = False,
        destination_previous_version: Optional[str] = None,
        *,
        destination_if_match_etag: Optional[str] = None,
    ) -> str:
        """Copy a resource to a new address.

        Creates a new version at the destination address. When fail_if_exists
        is True and a resource already exists at the destination, raises
        FileExistsError without writing. destination_previous_version / destination_if_match_etag are
        re-checked inside the write lock, so the destination precondition is enforced at commit rather than only
        pre-checked by the handler. A folder at the destination is refused under the same lock, before anything is
        written (see _refuse_folder_destination()).
        """
        if self.is_dir(source_resource_address):
            raise ValueError("Cannot copy folder addresses")
        if not self.exists(source_resource_address):
            raise FileNotFoundError(f"Source resource not found: {source_resource_address}")

        # Get the source path from the address
        source_path = self.get_full_path_from_address(source_resource_address)

        # Read the content from source
        with FileSystemProvider.safe_open(source_path, "rb") as f:
            content = f.read()

        # Write to destination, creating a new version
        with self._write_lock():
            self._refuse_folder_destination(destination_resource_address, fail_if_exists)
            return self._write_version_locked(
                destination_resource_address,
                content,
                previous_version=destination_previous_version,
                fail_if_exists=fail_if_exists,
                if_match_etag=destination_if_match_etag,
            )

    def _refuse_folder_destination(self, destination_resource_address: str, fail_if_exists: bool) -> None:
        """Refuse a Copy or Move onto an existing folder, with the write lock held and before anything is written.

        A file cannot replace a folder: that is a state conflict (IsADirectoryError, FAILED_PRECONDITION), not a
        malformed request. Under fail_if_exists something is there, so it is FileExistsError (ALREADY_EXISTS).
        """
        error = folder_destination_error(self, destination_resource_address, fail_if_exists)
        if error is not None:
            raise error

    def copy_and_create_version(self, source_path: str, resource_address: str) -> str:
        """Internal helper: Copy from a filesystem path to a resource address."""
        # First copy the source to the destination "latest"
        path = self.force_relative_path(resource_address)
        latest_version_path = os.path.join(self._content_dir, path)
        extended_latest_version_path = FileSystemProvider._to_extended_path(latest_version_path)
        extended_source_path = FileSystemProvider._to_extended_path(source_path)
        pathlib.Path(FileSystemProvider._to_extended_path(os.path.dirname(latest_version_path))).mkdir(parents=True, exist_ok=True)

        with self._write_lock():
            shutil.copy(extended_source_path, extended_latest_version_path)

            # Get the next version path within the critical section
            version_path = self._new_version_path(resource_address)
            extended_version_path = FileSystemProvider._to_extended_path(version_path)
            pathlib.Path(FileSystemProvider._to_extended_path(os.path.dirname(version_path))).mkdir(parents=True, exist_ok=True)
            shutil.copy(extended_latest_version_path, extended_version_path)

        return version_path

    def remove_by_address(
        self, resource_address: str, previous_version: Optional[str] = None, *, if_match_etag: Optional[str] = None
    ) -> None:
        with self._write_lock():
            self._remove_by_address_locked(resource_address, previous_version, if_match_etag=if_match_etag)

    def _remove_by_address_locked(
        self, resource_address: str, previous_version: Optional[str] = None, *, if_match_etag: Optional[str] = None
    ) -> None:
        """remove_by_address() with the write lock already held by the caller. See _write_lock()."""
        self._ensure_writable("Delete")
        # Only delete the current version, old versions still stay
        path = self.force_relative_path(resource_address)
        self._check_preconditions(resource_address, previous_version, if_match_etag)
        FileSystemProvider.remove_file_if_exists(
            FileSystemProvider._to_extended_path(os.path.join(self._content_dir, path)), self._content_dir
        )

    def obliterate(self, resource_address: str, previous_version: Optional[str] = None, *, if_match_etag: Optional[str] = None) -> None:
        self._ensure_writable("Delete")
        path = self.force_relative_path(resource_address)
        with self._deletion_critical_section(resource_address, previous_version, if_match_etag):
            versions, _ = self.enumerate_versions(resource_address)
            if versions:
                # Removing every version must not let the numbering restart; see _new_version_path().
                self._record_version_floor(resource_address, max(int(v.sorting_key) for v in versions))
            for version in versions:
                version_path = self.get_path_from_identity(version.resource_identity)
                FileSystemProvider.remove_file_if_exists(FileSystemProvider._to_extended_path(version_path), self._versions_dir)
                self._delete_native_metadata_for_version_path(version_path)
            FileSystemProvider.remove_file_if_exists(
                FileSystemProvider._to_extended_path(os.path.join(self._content_dir, path)), self._content_dir
            )

    @contextlib.contextmanager
    def _deletion_critical_section(self, resource_address: str, previous_version: Optional[str], if_match_etag: Optional[str] = None):
        """Hold the write lock across a delete, re-checking the precondition inside it.

        A handler that only pre-checks the etag and then calls the backend lets a write landing in between be
        deleted even though the caller's token no longer matches what is there. Write avoids that by passing
        the precondition down to the commit; delete does the same by re-checking under the very lock that
        serializes version creation. Without a token the lock is still taken, so a delete never races a
        half-finished write.
        """
        with self._write_lock():
            self._check_preconditions(resource_address, previous_version, if_match_etag)
            yield

    def move(
        self,
        source_resource_address: str,
        destination_resource_address: str,
        fail_if_exists: bool = False,
        destination_previous_version: Optional[str] = None,
        source_previous_version: Optional[str] = None,
        *,
        destination_if_match_etag: Optional[str] = None,
        source_if_match_etag: Optional[str] = None,
    ) -> str:
        """Move/rename a resource to a new address.

        Creates a new version at the destination and removes the source. When
        fail_if_exists is True and a resource already exists at the destination,
        raises FileExistsError without writing or removing the source.

        Both preconditions are enforced inside the write lock, not merely pre-checked by the handler. The
        source one matters most: a handler that only pre-checks the source etag and then calls move() lets a
        write landing in between be copied to the destination and then deleted while the caller gets OK —
        exactly the lost update if_match_source_etag exists to prevent. The whole move therefore runs under a
        single acquisition of the lock that serializes version creation, so the version checked is the version
        moved and the version removed.

        Raises:
            EtagMismatchError: If source_previous_version or destination_previous_version is no longer the
                latest version at its address, or source_if_match_etag / destination_if_match_etag no longer
                matches the ETag there.
        """
        if self.is_dir(source_resource_address):
            raise ValueError("Cannot move folder addresses")
        if not self.exists(source_resource_address):
            raise FileNotFoundError(f"Source resource not found: {source_resource_address}")

        # If source and destination are the same, this is a no-op
        if source_resource_address == destination_resource_address:
            # When fail_if_exists is set, an address that already exists must fail —
            # even if it's the same one we'd "move" onto.
            if fail_if_exists:
                raise FileExistsError(f"Resource already exists at {destination_resource_address}")
            # Still a conditional operation: the preconditions must hold before reporting success.
            with self._write_lock():
                self._check_preconditions(source_resource_address, source_previous_version, source_if_match_etag)
                self._check_preconditions(destination_resource_address, destination_previous_version, destination_if_match_etag)
                return self.create_identity_from_resource_address(source_resource_address)

        with self._write_lock():
            # Re-check the source under the write lock and read its bytes while still holding it, so no write
            # can land between the check and the copy.
            self._check_preconditions(source_resource_address, source_previous_version, source_if_match_etag)
            self._refuse_folder_destination(destination_resource_address, fail_if_exists)
            source_path = self.get_full_path_from_address(source_resource_address)
            with FileSystemProvider.safe_open(source_path, "rb") as source_file:
                content = source_file.read()

            # Write the destination — propagates FileExistsError (and an EtagMismatchError from the
            # destination precondition) before source removal.
            result_identity = self._write_version_locked(
                destination_resource_address,
                content,
                previous_version=destination_previous_version,
                fail_if_exists=fail_if_exists,
                if_match_etag=destination_if_match_etag,
            )

            # Remove the source, re-asserting the same precondition at the point the bytes actually go away. The
            # destination write above advanced nothing at the source, so the source etag still applies here.
            self._remove_by_address_locked(source_resource_address, source_previous_version, if_match_etag=source_if_match_etag)

        return result_identity

    def move_from_path(self, source_path: str, destination_resource_address: str) -> str:
        """Internal helper: Move from a filesystem path to a resource address."""
        destination_path = self.force_relative_path(destination_resource_address)
        destination_full_path = os.path.join(self._content_dir, destination_path)
        if source_path == destination_full_path:
            return source_path

        path = self.force_relative_path(destination_resource_address)
        latest_version_path = os.path.join(self._content_dir, path)
        extended_latest_version_path = FileSystemProvider._to_extended_path(latest_version_path)
        extended_source_path = FileSystemProvider._to_extended_path(source_path)
        pathlib.Path(FileSystemProvider._to_extended_path(os.path.dirname(latest_version_path))).mkdir(parents=True, exist_ok=True)
        shutil.copy(extended_source_path, extended_latest_version_path)
        version_path = self._new_version_path(destination_resource_address)
        extended_version_path = FileSystemProvider._to_extended_path(version_path)
        pathlib.Path(FileSystemProvider._to_extended_path(os.path.dirname(version_path))).mkdir(parents=True, exist_ok=True)
        shutil.copy(extended_latest_version_path, extended_version_path)
        base_dir = self._versions_dir if VERSION_SUFFIX_PATTERN.match(source_path) else self._content_dir
        FileSystemProvider.remove_file_if_exists(extended_source_path, base_dir)
        return version_path

    def remove_empty_folder(self, resource_address: str) -> bool:
        self._ensure_writable("DeleteFolder")
        path = self.force_relative_path(resource_address)
        if path == "":
            # The root is the content directory itself. Removing it would leave the store
            # unable to list or write anything, so deleting an empty root is a no-op.
            # A populated root is still "not empty", except in hybrid mode, which never checks contents.
            if self._test_folder_mode != FolderSimulationMode.PLACEHOLDER_FILE and os.listdir(
                FileSystemProvider._to_extended_path(self._content_dir)
            ):
                return False
            return True
        folder_path = os.path.join(self._content_dir, path)
        extended_folder_path = FileSystemProvider._to_extended_path(folder_path)
        if not os.path.isdir(extended_folder_path):
            return False
        if self._test_folder_mode == FolderSimulationMode.PLACEHOLDER_FILE:
            FileSystemProvider.remove_file_if_exists(
                FileSystemProvider._to_extended_path(os.path.join(folder_path, ".folder")), self._content_dir
            )
        else:
            content = os.listdir(extended_folder_path)
            if len(content) != 0:
                return False
            FileSystemProvider.remove_file_if_exists(extended_folder_path, self._content_dir)
        return True

    @staticmethod
    def remove_file_if_exists(path: str, base_dir: Optional[str] = None):
        try:
            extended_path = FileSystemProvider._to_extended_path(path)
            if os.path.exists(extended_path):
                if base_dir is not None and not FileSystemProvider._is_sub_path(path, base_dir):
                    raise PermissionError(f"Refusing to delete path outside of allowed directory: {path}")
                if os.path.islink(extended_path) or os.path.isfile(extended_path):
                    os.unlink(extended_path)
                elif os.path.isdir(extended_path):
                    for file in os.listdir(extended_path):
                        FileSystemProvider.remove_file_if_exists(os.path.join(path, file), base_dir=base_dir)
                    os.rmdir(extended_path)
                else:
                    raise RuntimeError(f"Unknown file type: {path}")
            if os.path.exists(extended_path):
                raise RuntimeError(f"Failed to delete: {path}")
        except FileNotFoundError:
            pass

    @staticmethod
    def _strip_extended_prefix(path: str) -> str:
        """
        Strip Windows extended-length path prefix if present.

        This is used to normalize paths returned from os.walk() and glob.glob()
        which return extended paths when given extended input on Windows.

        Args:
            path: Path that may have extended prefix

        Returns:
            Path without extended prefix
        """
        # Define prefixes as string literals (each \\ becomes one backslash)
        extended_unc_prefix = "\\\\?\\UNC\\"
        extended_prefix = "\\\\?\\"

        if path.startswith(extended_unc_prefix):
            # \\?\UNC\server\share -> \\server\share
            return "\\\\" + path[len(extended_unc_prefix) :]
        elif path.startswith(extended_prefix):
            # \\?\C:\path -> C:\path
            return path[len(extended_prefix) :]
        else:
            # No prefix to strip
            return path

    @staticmethod
    def _to_extended_path(path: str) -> str:
        """
        Convert a path to Windows extended-length path format if needed.

        On Windows, paths longer than 260 characters can cause errors.
        This function prepends the '\\\\?\\' prefix for absolute paths on Windows
        to enable extended-length paths (up to ~32,767 characters).

        Args:
            path: The path to convert

        Returns:
            Extended-length path on Windows if applicable, original path otherwise
        """
        if platform.system() != "Windows":
            return path

        # Already an extended path
        if path.startswith("\\\\?\\"):
            return path

        # Convert to absolute path first
        abs_path = os.path.abspath(path)

        # UNC paths need special handling
        if abs_path.startswith("\\\\"):
            # UNC path: \\\\server\\share -> \\\\?\\UNC\\server\\share
            return "\\\\?\\UNC\\" + abs_path[2:]
        else:
            # Regular path: C:\\path -> \\\\?\\C:\\path
            return "\\\\?\\" + abs_path

    @staticmethod
    def _normalize_path(path: str) -> str:
        """
        Normalize a path using realpath and strip Windows extended-length prefix.

        On Windows, realpath can return paths with "\\?\" prefix which can cause
        issues with path comparisons. This function strips that prefix and
        normalizes case for consistent comparisons.
        """
        # First strip any existing extended-length prefix before normalization
        stripped_path = path
        if path.startswith("\\\\?\\"):
            if path.startswith("\\\\?\\UNC\\"):
                # \\\\?\\UNC\\server\\share -> \\\\server\\share
                stripped_path = "\\\\" + path[8:]
            else:
                # \\\\?\\C:\\path -> C:\\path
                stripped_path = path[4:]

        # Now normalize the stripped path
        normalized = os.path.realpath(stripped_path)

        # In case realpath added the prefix back, strip it again
        if normalized.startswith("\\\\?\\"):
            if normalized.startswith("\\\\?\\UNC\\"):
                normalized = "\\\\" + normalized[8:]
            else:
                normalized = normalized[4:]

        # Normalize case (on Windows this converts to lowercase, on Unix it's a no-op)
        normalized = os.path.normcase(normalized)
        return normalized

    @staticmethod
    def _is_sub_path(path: str, of_paths: str | List[str]):
        if isinstance(of_paths, str):
            of_paths = [of_paths]
        abs_path = FileSystemProvider._normalize_path(path)
        abs_base_paths = [FileSystemProvider._normalize_path(p) for p in of_paths]

        return any(os.path.commonpath([abs_path, base]) == base for base in abs_base_paths)

    def force_relative_path(self, resource_address: str) -> str:
        # urlparse separates a trailing ;version into params for HTTP(S).
        # urlsplit keeps it in the path, where checkpoint filenames need it.
        parsed_address = urllib.parse.urlsplit(resource_address)
        base_address = urllib.parse.urlparse(self._base_uri)
        if parsed_address.scheme != base_address.scheme:
            raise ValueError(f"Unsupported scheme: {parsed_address.scheme}, service is configured for '{base_address.scheme}' scheme")
        if parsed_address.netloc != base_address.netloc:
            raise ValueError(f"Unsupported authority: {parsed_address.netloc}, service is configured for '{base_address.netloc}' authority")
        path = parsed_address.path
        # Check if the path is absolute
        if os.path.isabs(path):
            # Remove drive letter (if present)
            path_without_drive = os.path.splitdrive(path)[1]
            # Remove leading slashes or backslashes
            path = path_without_drive.lstrip("/\\")

        # Sanitize path to prevent directory traversal attacks
        return self._sanitize_path(path)

    def _sanitize_path(self, path: str) -> str:
        """Sanitize a path to prevent directory traversal attacks while supporting . and .. operations."""
        # Convert to use forward slashes for consistency
        normalized = path.replace("\\", "/")

        # Split into components and process them with a stack-based approach
        components: list[str] = []
        for component in normalized.split("/"):
            if component == "" or component == ".":
                # Skip empty components and current directory references
                continue
            elif component == "..":
                # Handle parent directory - only pop if we have components to pop
                if components:
                    components.pop()
                else:
                    # Attempting to go above the root - this is a path traversal attack
                    raise ValueError(f"Path traversal attempt detected: {path}")
            else:
                # Regular component - add it to the stack
                components.append(component)

        # Rejoin the safe components
        safe_path = "/".join(components)

        # Ensure the resulting path doesn't start with / (should be relative)
        return safe_path.lstrip("/")

    def construct_redirect_url(self, resource_address: str, redirect_host: str, redirect_port: int) -> str:
        """Construct a redirect URL for the given resource address.

        This method generates HTTP URLs for redirect-based uploads/downloads, simulating
        how cloud storage providers (like S3 or Azure) provide pre-signed URLs or SAS tokens.

        Note: This is specific to the local filesystem provider's implementation. Real cloud
        providers would generate their own signed URLs pointing to their infrastructure.

        Args:
            resource_address: The resource address to construct a URL for
            redirect_host: The host for the redirect URL (e.g., "http://localhost")
            redirect_port: The port for the redirect URL (e.g., 8011)

        Returns:
            A complete HTTP URL pointing to the local filesystem provider's upload/download endpoints
        """
        relative_path = self.force_relative_path(resource_address)
        # Replace backslashes with forward slashes and URL-encode
        encoded_path = urllib.parse.quote_plus(relative_path.replace("\\", "/"))

        if self._is_versioned_address(resource_address):
            # For versioned addresses, use the download-by-identity endpoint
            return f"{redirect_host}:{redirect_port}/download-by-identity/{encoded_path}"
        else:
            # For regular addresses, use the download endpoint
            return f"{redirect_host}:{redirect_port}/download/{encoded_path}"

    def is_address_valid(self, resource_address: str) -> bool:
        try:
            path = self.force_relative_path(resource_address)
            complete_path = os.path.join(self._content_dir, path)
            if FileSystemProvider.is_pathname_valid(complete_path):
                return FileSystemProvider._is_sub_path(complete_path, self._content_dir)
        except ValueError:
            # In this case we want to return False
            pass
        return False

    def is_version_address(self, resource_address: str) -> bool:
        """Check if the resource address is a specific version address (contains ;version)."""
        # Version addresses end with semicolon followed by one or more digits
        return bool(re.search(r";[0-9]+$", resource_address))

    @staticmethod
    def is_pathname_valid(pathname: str) -> bool:
        """Return ``True`` if ``pathname`` is a syntactically usable local path on this host.

        The check is purely lexical and never touches the filesystem, so the path does not
        have to exist. It rejects non-string or empty input, embedded NUL characters, single
        names longer than the usual filesystem limit, and paths longer than the platform
        allows. On Windows it also rejects the characters and device names that the OS
        reserves.
        """
        if not isinstance(pathname, str) or not pathname or "\0" in pathname:
            return False
        if os.name == "nt":
            return FileSystemProvider._is_windows_pathname_valid(pathname)
        return FileSystemProvider._is_posix_pathname_valid(pathname)

    @staticmethod
    def _is_posix_pathname_valid(pathname: str) -> bool:
        """POSIX rules: limits are measured in bytes of the filesystem encoding."""
        try:
            # Same as os.fsencode on POSIX, but spelled out so the result does not depend on the host OS.
            encoded = pathname.encode(sys.getfilesystemencoding(), "surrogateescape")
        except UnicodeError:
            # Lone surrogates and similar cannot be represented on disk.
            return False
        if b"\0" in encoded or len(encoded) >= _POSIX_MAX_PATH_BYTES:
            return False
        return all(len(name) <= _MAX_NAME_LENGTH for name in encoded.split(b"/"))

    @staticmethod
    def _is_windows_pathname_valid(pathname: str) -> bool:
        """Windows rules: limits are in UTF-16 code units; reserved characters and device names are refused."""
        if "\0" in pathname or _utf16_length(pathname) >= _WINDOWS_MAX_PATH_CHARS:
            return False
        # The drive (``C:``, ``\\server\share`` or an extended ``\\?\C:`` prefix) legitimately
        # contains ``:`` or ``?``, so only the part after it is inspected.
        _, tail = ntpath.splitdrive(pathname)
        for name in re.split(r"[\\/]", tail):
            if not name or name in (".", ".."):
                continue
            if _utf16_length(name) > _MAX_NAME_LENGTH:
                return False
            if any(char in _WINDOWS_RESERVED_CHARS for char in name):
                return False
            # ``CON``, ``nul.txt`` and ``com1 .log`` all refer to devices.
            if name.split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_RESERVED_NAMES:
                return False
        return True

    DEFAULT_METADATA_NAMESPACE = "default"

    @staticmethod
    def _resolve_namespace(namespace: Optional[str]) -> str:
        """Normalise a namespace name for storage.

        Empty strings (and ``None``) collapse to the well-known ``default``
        namespace so the API stays backwards compatible with single-namespace
        callers. The namespace is base64-encoded on disk so arbitrary names
        cannot escape the metadata root.
        """
        if not namespace:
            return FileSystemProvider.DEFAULT_METADATA_NAMESPACE
        if len(namespace) > 256:
            raise ValueError(f"Metadata namespace too long ({len(namespace)} > 256)")
        return namespace

    def _metadata_namespace_dir(self, namespace: Optional[str]) -> str:
        resolved = self._resolve_namespace(namespace)
        encoded = FileSystemProvider.string_to_base64(resolved)
        # Mirror the chunking used in ``_metadata_path_for_key`` so a
        # 256-character namespace (which base64-encodes to ~344 chars) cannot
        # blow past typical filesystem component limits.
        chunk_size = 63
        max_filename_length = 200
        if len(encoded) > max_filename_length:
            chunks = [encoded[i : i + chunk_size] for i in range(0, len(encoded), chunk_size)]
            return os.path.join(self._metadata_dir, *chunks)
        return os.path.join(self._metadata_dir, encoded)

    # The path separator older builds used in the metadata key of a resource identity: os.sep, so "\\" on Windows.
    # A class attribute so tests can emulate Windows (ntpath.sep) on any platform.
    _LEGACY_IDENTITY_METADATA_SEP = os.sep

    def _metadata_relative_key(self, metadata_uri: str) -> str:
        """The "/"-separated relative path a metadata_uri is keyed by (before base64 encoding)."""
        if self.is_address_valid(metadata_uri):
            # Optimization possible - this is a valid resource_address, we can shorten the id
            return self.force_relative_path(metadata_uri)
        # This will raise if this is not an identity, but that should have been checked beforehand
        full_path = self.get_path_from_identity(metadata_uri)
        if FileSystemProvider._is_sub_path(full_path, self._versions_dir):
            # "/"-separated like force_relative_path(), so an identity and the versioned address of the same
            # version share one metadata file on Windows too, as they do on POSIX.
            return os.path.relpath(full_path, self._versions_dir).replace(os.sep, "/")
        raise ValueError("Identity does not reference versions directory, invalid argument")

    def _metadata_path_for_resource(self, metadata_uri: str, namespace: Optional[str] = None) -> str:
        """Get the metadata file path for a metadata_uri."""
        return self._metadata_path_for_key(self._metadata_relative_key(metadata_uri), namespace)

    def _legacy_metadata_path_for_resource(self, metadata_uri: str, namespace: Optional[str] = None) -> Optional[str]:
        """The metadata file older builds used for a metadata_uri, where it differs from _metadata_path_for_resource().

        Before metadata keys were "/"-separated, a resource identity of a nested path was keyed with os.sep, so on
        Windows "folder\\file;0" instead of "folder/file;0". Reads merge that file in, and the next write moves its
        contents to the current key (see _load_metadata()). None where the two keys coincide (always on POSIX).
        """
        relative_key = self._metadata_relative_key(metadata_uri)
        legacy_key = relative_key.replace("/", self._LEGACY_IDENTITY_METADATA_SEP)
        if legacy_key == relative_key:
            return None
        return self._metadata_path_for_key(legacy_key, namespace)

    def _metadata_path_for_key(self, relative_key: str, namespace: Optional[str] = None) -> str:
        """The metadata file path of a relative key in a namespace.

        To handle very long paths, the encoded filename is split into chunks
        of 64 characters, creating a reproducible directory structure.
        """
        encoded = self.string_to_base64(relative_key)
        namespace_dir = self._metadata_namespace_dir(namespace)

        # Split long encoded strings into directory structure to avoid filesystem limits
        # Most filesystems have a 255-byte filename limit
        # Use chunk_size - 1 to ensure the final filename is never empty and always
        # has at least one character before .json extension
        chunk_size = 63  # Use 63 characters per directory level (leaves room for at least 1 char in filename)
        max_filename_length = 200  # Start chunking well before filesystem limits

        if len(encoded) > max_filename_length:
            # Split into chunks and create a directory structure
            chunks = [encoded[i : i + chunk_size] for i in range(0, len(encoded), chunk_size)]
            # Last chunk gets the .json extension (guaranteed to be non-empty due to chunk_size < len(encoded))
            chunks[-1] = f"{chunks[-1]}.json"
            return os.path.join(namespace_dir, *chunks)
        else:
            return os.path.join(namespace_dir, f"{encoded}.json")

    @staticmethod
    def _chunked_json_path(root: str, encoded_key: str) -> str:
        """Return a filesystem-safe JSON sidecar path for a pre-encoded key."""
        chunk_size = 63
        max_filename_length = 200
        if len(encoded_key) > max_filename_length:
            chunks = [encoded_key[i : i + chunk_size] for i in range(0, len(encoded_key), chunk_size)]
            chunks[-1] = f"{chunks[-1]}.json"
            return os.path.join(root, *chunks)
        return os.path.join(root, f"{encoded_key}.json")

    def _native_metadata_path_for_version_path(self, version_path: str) -> str:
        """Get the native metadata sidecar path for an exact stored version path."""
        normalized_version_path = os.path.normpath(FileSystemProvider._strip_extended_prefix(version_path))
        if not FileSystemProvider._is_sub_path(normalized_version_path, self._versions_dir):
            raise ValueError("Native metadata sidecars are only defined for version paths")

        relative_version_path = os.path.relpath(normalized_version_path, self._versions_dir)
        encoded = self.string_to_base64(relative_version_path)
        return self._chunked_json_path(self._native_metadata_dir, encoded)

    def _native_metadata_support_scope_path_for_version_path(self, version_path: str) -> str:
        """Get the support-scope sidecar path for an exact stored version path."""
        normalized_version_path = os.path.normpath(FileSystemProvider._strip_extended_prefix(version_path))
        if not FileSystemProvider._is_sub_path(normalized_version_path, self._versions_dir):
            raise ValueError("Native metadata support scopes are only defined for version paths")

        relative_version_path = os.path.relpath(normalized_version_path, self._versions_dir)
        encoded = self.string_to_base64(relative_version_path)
        return self._chunked_json_path(self._native_metadata_support_scope_dir, encoded)

    def _load_native_metadata_for_version_path(self, version_path: str) -> Dict[str, Any]:
        """Load native metadata for an exact version path, returning empty when absent."""
        try:
            native_metadata_path = self._native_metadata_path_for_version_path(version_path)
        except ValueError:
            return {}

        return self._load_native_metadata_file(native_metadata_path)

    def _load_native_metadata_file(self, native_metadata_path: str) -> Dict[str, Any]:
        """Load a native metadata JSON object from a sidecar path."""

        extended_native_metadata_path = FileSystemProvider._to_extended_path(native_metadata_path)
        if not os.path.exists(extended_native_metadata_path):
            return {}

        try:
            with open(extended_native_metadata_path, "r", encoding="utf-8") as f:
                loaded_metadata = json.load(f)
            if isinstance(loaded_metadata, dict):
                return loaded_metadata
            logging.warning(f"Native metadata file '{native_metadata_path}' did not contain a JSON object")
        except (json.JSONDecodeError, OSError) as e:
            logging.warning(f"Failed to load or parse native metadata file '{native_metadata_path}': {e}")
        return {}

    def _load_native_metadata_support_scope_for_version_path(self, version_path: str) -> Optional[str]:
        """Load the resource address that scoped native metadata support for a version."""
        try:
            support_scope_path = self._native_metadata_support_scope_path_for_version_path(version_path)
        except ValueError:
            return None

        extended_support_scope_path = FileSystemProvider._to_extended_path(support_scope_path)
        if not os.path.exists(extended_support_scope_path):
            return None

        try:
            with open(extended_support_scope_path, "r", encoding="utf-8") as f:
                loaded_scope = json.load(f)
            if isinstance(loaded_scope, str):
                return loaded_scope
            if isinstance(loaded_scope, dict) and isinstance(loaded_scope.get("resource_address"), str):
                return loaded_scope["resource_address"]
            logging.warning(f"Native metadata support scope file '{support_scope_path}' did not contain a resource address")
        except (json.JSONDecodeError, OSError) as e:
            logging.warning(f"Failed to load or parse native metadata support scope file '{support_scope_path}': {e}")
        return None

    def _save_native_metadata_file(self, native_metadata_path: str, native_metadata: Optional[Dict[str, Any]]) -> None:
        """Persist a native metadata JSON object to a sidecar path."""
        if not native_metadata:
            return

        extended_native_metadata_path = FileSystemProvider._to_extended_path(native_metadata_path)
        os.makedirs(FileSystemProvider._to_extended_path(os.path.dirname(native_metadata_path)), exist_ok=True)

        with open(extended_native_metadata_path, "w", encoding="utf-8") as f:
            json.dump(native_metadata, f, indent=2, ensure_ascii=False)

    def _save_native_metadata_for_version_path(self, version_path: str, native_metadata: Optional[Dict[str, Any]]) -> None:
        """Persist native metadata for an exact version path."""
        if not native_metadata:
            return

        native_metadata_path = self._native_metadata_path_for_version_path(version_path)
        self._save_native_metadata_file(native_metadata_path, native_metadata)

    def _save_native_metadata_support_scope_for_version_path(self, version_path: str, resource_address: str) -> None:
        """Persist the write destination address used for native metadata support decisions."""
        support_scope_path = self._native_metadata_support_scope_path_for_version_path(version_path)
        extended_support_scope_path = FileSystemProvider._to_extended_path(support_scope_path)
        os.makedirs(FileSystemProvider._to_extended_path(os.path.dirname(support_scope_path)), exist_ok=True)
        with open(extended_support_scope_path, "w", encoding="utf-8") as f:
            json.dump({"resource_address": resource_address}, f, indent=2, ensure_ascii=False)

    def _delete_native_metadata_for_version_path(self, version_path: str) -> None:
        """Delete native metadata for an exact version path if it exists."""
        try:
            native_metadata_path = self._native_metadata_path_for_version_path(version_path)
        except ValueError:
            return

        extended_native_metadata_path = FileSystemProvider._to_extended_path(native_metadata_path)
        if os.path.exists(extended_native_metadata_path):
            os.remove(extended_native_metadata_path)

    def _delete_native_metadata_support_scope_for_version_path(self, version_path: str) -> None:
        """Delete native metadata support scope for an exact version path if it exists."""
        try:
            support_scope_path = self._native_metadata_support_scope_path_for_version_path(version_path)
        except ValueError:
            return

        extended_support_scope_path = FileSystemProvider._to_extended_path(support_scope_path)
        if os.path.exists(extended_support_scope_path):
            os.remove(extended_support_scope_path)

    def _upload_session_path(self, upload_id: str) -> str:
        """Return the directory of a multipart upload session, after validating the client-supplied upload id.

        Raises:
            ValueError: If upload_id could name anything but a session directory directly under uploads/.
        """
        if (
            not isinstance(upload_id, str)
            or not _UPLOAD_ID_PATTERN.fullmatch(upload_id)
            # Case-folded: on case-insensitive filesystems (Windows, macOS) any spelling names the reserved directory
            or upload_id.casefold() == os.path.basename(self._redirect_upload_native_metadata_root()).casefold()
        ):
            raise ValueError("Invalid upload_id - must be alphanum with _ and - only!")
        return os.path.join(self._uploads_dir, upload_id)

    def _upload_session_native_metadata_path(self, upload_id: str) -> str:
        return os.path.join(self._upload_session_path(upload_id), "native_metadata.json")

    def _redirect_upload_native_metadata_root(self) -> str:
        return os.path.join(self._uploads_dir, "redirect_native_metadata")

    def _redirect_upload_native_metadata_path(self, upload_token: str) -> str:
        if not _UPLOAD_ID_PATTERN.fullmatch(upload_token):
            raise ValueError("Invalid redirect upload token - must be alphanum with _ and - only!")
        return os.path.join(self._redirect_upload_native_metadata_root(), upload_token, "native_metadata.json")

    def _redirect_upload_state_path(self, upload_token: str) -> str:
        """Return the state sidecar path for a validated redirect token."""
        return os.path.join(os.path.dirname(self._redirect_upload_native_metadata_path(upload_token)), "state.json")

    def _prune_redirect_upload_native_metadata(self) -> None:
        """Delete expired pending redirect-upload metadata sidecars."""
        metadata_root = self._redirect_upload_native_metadata_root()
        try:
            with os.scandir(FileSystemProvider._to_extended_path(metadata_root)) as entries:
                metadata_entries = list(entries)
        except FileNotFoundError:
            return
        except OSError as e:
            logging.warning(f"Failed to scan redirect upload native metadata directory '{metadata_root}': {e}")
            return

        cutoff_timestamp = datetime.now(timezone.utc).timestamp() - REDIRECT_UPLOAD_METADATA_TTL_SECONDS
        for entry in metadata_entries:
            try:
                if entry.is_dir(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < cutoff_timestamp:
                    self.remove_file_if_exists(entry.path, metadata_root)
            except FileNotFoundError:
                pass
            except OSError as e:
                logging.warning(f"Failed to prune redirect upload native metadata '{entry.path}': {e}")

    def _load_metadata(self, metadata_uri: str, namespace: Optional[str] = None) -> Dict[str, Dict]:
        """Load metadata for a given metadata_uri.

        Also reads the legacy key of older builds (see _legacy_metadata_path_for_resource()), so per-version
        metadata written on Windows before the keys became "/"-separated is still found. Both files can exist (an
        identity's metadata under the legacy key, its versioned address's under the current one): the entries are
        merged, and where both hold a key the current file wins. _save_metadata() writes this merged view to the
        current key and only then removes the legacy file, which migrates it without losing an entry.
        """
        legacy_path = self._legacy_metadata_path_for_resource(metadata_uri, namespace)
        merged: Dict[str, Dict] = {}
        for path in (legacy_path, self._metadata_path_for_resource(metadata_uri, namespace)):
            if path is not None:
                merged.update(self._read_metadata_file(path))
        return merged

    @staticmethod
    def _read_metadata_file(metadata_path: str) -> Dict[str, Dict]:
        """The entries of one metadata file, or {} when it is missing or unreadable."""
        extended_metadata_path = FileSystemProvider._to_extended_path(metadata_path)
        if not os.path.exists(extended_metadata_path):
            return {}
        try:
            with open(extended_metadata_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logging.warning(f"Failed to load or parse metadata file '{metadata_path}': {e}")
            return {}

    def _save_metadata(self, metadata_uri: str, metadata: Dict[str, Dict], namespace: Optional[str] = None) -> None:
        """Save metadata for a metadata_uri: the full set of entries, as _load_metadata() returned it and the
        caller changed it, legacy entries included, so the legacy file can be removed afterwards."""
        metadata_path = self._metadata_path_for_resource(metadata_uri, namespace)
        extended_metadata_path = FileSystemProvider._to_extended_path(metadata_path)
        os.makedirs(FileSystemProvider._to_extended_path(os.path.dirname(metadata_path)), exist_ok=True)

        with open(extended_metadata_path, "w", encoding="utf-8") as f:
            json.dump(metadata, f, indent=2, ensure_ascii=False)
        # The current key now holds the merged entries _load_metadata() read from both files: drop the legacy file.
        self._remove_legacy_metadata(metadata_uri, namespace)

    def _remove_legacy_metadata(self, metadata_uri: str, namespace: Optional[str] = None) -> None:
        legacy_path = self._legacy_metadata_path_for_resource(metadata_uri, namespace)
        if legacy_path is not None and os.path.exists(FileSystemProvider._to_extended_path(legacy_path)):
            os.remove(FileSystemProvider._to_extended_path(legacy_path))

    def _generate_etag(self, value: str) -> str:
        """Generate an ETag for a metadata value."""
        return hashlib.md5(value.encode("utf-8")).hexdigest()

    def _is_metadata_uri_valid(self, metadata_uri):
        if self.is_address_valid(metadata_uri):
            # Resource addresses are valid metadata_uris
            return True
        try:
            # Check if it can be parsed as an identity, then it is valid
            _ = self.address_from_identity(metadata_uri)
            return True
        except (ValueError, JSONDecodeError):
            # Generic strings not allowed, metadata_uris must be routable, so they need to be either
            # resource address or resource identity at the moment.
            return False

    def get_metadata(self, metadata_uri: str, keys: List[str], namespace: str = "default") -> Dict[str, Dict]:
        """Get metadata for a metadata_uri."""
        if not self._is_metadata_uri_valid(metadata_uri):
            raise ValueError(f"Invalid metadata id: {metadata_uri}")

        all_metadata = self._load_metadata(metadata_uri, namespace)

        # If requesting all keys with empty list
        if len(keys) == 0:
            return all_metadata

        # Return only requested keys
        result = {}
        for key in keys:
            if key in all_metadata:
                result[key] = all_metadata[key]

        return result

    def update_metadata(
        self,
        metadata_uri: str,
        key: str,
        value: str,
        expected_etag: Optional[str] = None,
        namespace: str = "default",
    ) -> str:
        """Update metadata for a metadata_uri."""
        self._ensure_writable("UpdateMetadata")
        if not self._is_metadata_uri_valid(metadata_uri):
            raise ValueError(f"Invalid metadata id: {metadata_uri}")

        all_metadata = self._load_metadata(metadata_uri, namespace)

        if expected_etag is not None:
            if key not in all_metadata:
                raise MetadataKeyNotFoundError(key)
            current_etag = all_metadata[key].get("etag", "")
            if current_etag != expected_etag:
                raise EtagMismatchError(key, expected_etag, current_etag)

        new_etag = self._generate_etag(value)

        all_metadata[key] = {"value": value, "etag": new_etag}

        self._save_metadata(metadata_uri, all_metadata, namespace)
        return new_etag

    def delete_metadata(
        self,
        metadata_uri: str,
        key: str,
        expected_etag: Optional[str] = None,
        namespace: str = "default",
    ) -> None:
        """Delete metadata for a metadata_uri."""
        self._ensure_writable("DeleteMetadata")
        if not self._is_metadata_uri_valid(metadata_uri):
            raise ValueError(f"Invalid metadata id: {metadata_uri}")

        all_metadata = self._load_metadata(metadata_uri, namespace)

        if key not in all_metadata:
            return

        if expected_etag is not None:
            current_etag = all_metadata[key].get("etag", "")
            if current_etag != expected_etag:
                raise EtagMismatchError(key, expected_etag, current_etag)

        del all_metadata[key]

        if all_metadata:
            self._save_metadata(metadata_uri, all_metadata, namespace)
        else:
            metadata_path = self._metadata_path_for_resource(metadata_uri, namespace)
            extended_metadata_path = FileSystemProvider._to_extended_path(metadata_path)
            if os.path.exists(extended_metadata_path):
                os.remove(extended_metadata_path)
            # Else the read fallback would bring the deleted entries back from the legacy key.
            self._remove_legacy_metadata(metadata_uri, namespace)

    def encode_upload_id(
        self,
        upload_id: str,
        previous_version: str | None = None,
        fail_if_exists: bool = False,
        *,
        if_match_etag: str | None = None,
    ) -> str:
        """Encode an upload identifier."""

        payload: dict = {"upload_id": upload_id}
        if previous_version:
            payload["previous_version"] = previous_version
        if if_match_etag is not None:
            payload["if_match_etag"] = if_match_etag
        if fail_if_exists:
            payload["fail_if_exists"] = True
        return json.dumps(payload)

    def decode_upload_id(self, value: str) -> tuple[str, str | None, bool]:
        """Parse an upload identifier.

        Returns a (upload_id, previous_version, fail_if_exists) tuple. The third
        element is False when the flag was not encoded into the upload id.
        """

        try:
            decoded = json.loads(value)
            if not isinstance(decoded, dict):
                raise ValueError("Upload identifier must be a JSON dictionary.")

            self._upload_session_path(decoded["upload_id"])  # validates the id
            return (
                decoded["upload_id"],
                decoded.get("previous_version", None),
                bool(decoded.get("fail_if_exists", False)),
            )
        except (KeyError, ValueError) as error:
            raise ValueError("Upload identifier is invalid.") from error

    def decode_upload_if_match_etag(self, value: str) -> str | None:
        """Return the if_match_etag encoded into an upload identifier, or None. See encode_upload_id()."""
        self.decode_upload_id(value)  # same validation as the other fields
        if_match_etag = json.loads(value).get("if_match_etag")
        if if_match_etag is not None and not isinstance(if_match_etag, str):
            raise ValueError("Upload identifier is invalid.")
        return if_match_etag

    @staticmethod
    def paths_eq(path1, path2) -> bool:
        # Convert to absolute paths for consistency
        p1 = os.path.abspath(path1)
        p2 = os.path.abspath(path2)

        # Normalize symbolic links, relative parts, \\?\ prefix, and case (on Windows)
        p1 = FileSystemProvider._normalize_path(p1)
        p2 = FileSystemProvider._normalize_path(p2)

        return p1 == p2

    # =============================================================================
    # Safe wrapper methods for OS operations with extended path support
    # =============================================================================
    # These methods ensure that all filesystem operations use extended path format
    # on Windows (\\?\ prefix) to support paths longer than 260 characters.
    # By centralizing these operations, we keep the max path complexity contained
    # in FileSystemProvider rather than leaking into the gRPC and REST service layers.

    @staticmethod
    def safe_makedirs(path: str, exist_ok: bool = False) -> None:
        """Create directories with extended path support.

        Args:
            path: Directory path to create
            exist_ok: If True, don't raise error if directory exists

        Note:
            Automatically handles Windows extended path format for paths > 260 chars.
        """
        os.makedirs(FileSystemProvider._to_extended_path(path), exist_ok=exist_ok)

    @staticmethod
    def safe_exists(path: str) -> bool:
        """Check if path exists with extended path support.

        Args:
            path: Path to check

        Returns:
            True if path exists, False otherwise

        Note:
            Automatically handles Windows extended path format for paths > 260 chars.
        """
        return os.path.exists(FileSystemProvider._to_extended_path(path))

    @staticmethod
    def safe_isfile(path: str) -> bool:
        """Check if path is a file with extended path support.

        Args:
            path: Path to check

        Returns:
            True if path is a file, False otherwise

        Note:
            Automatically handles Windows extended path format for paths > 260 chars.
        """
        return os.path.isfile(FileSystemProvider._to_extended_path(path))

    @staticmethod
    def safe_isdir(path: str) -> bool:
        """Check if path is a directory with extended path support.

        Args:
            path: Path to check

        Returns:
            True if path is a directory, False otherwise

        Note:
            Automatically handles Windows extended path format for paths > 260 chars.
        """
        return os.path.isdir(FileSystemProvider._to_extended_path(path))

    @staticmethod
    def safe_open(path: str, mode: str, **kwargs):
        """Open file with extended path support.

        Args:
            path: File path to open
            mode: File open mode ('r', 'w', 'rb', 'wb', etc.)
            **kwargs: Additional arguments to pass to open()

        Returns:
            File object

        Note:
            Automatically handles Windows extended path format for paths > 260 chars.
        """
        return open(FileSystemProvider._to_extended_path(path), mode, **kwargs)

    @staticmethod
    def safe_relpath(path: str, start: str) -> str:
        """Get relative path with extended path support.

        Args:
            path: Path to make relative
            start: Base path to compute relative path from

        Returns:
            Relative path from start to path (without extended prefix)

        Note:
            Both input and output paths are handled correctly for Windows
            extended path format. The result has extended prefix stripped.
        """
        extended_path = FileSystemProvider._to_extended_path(path)
        extended_start = FileSystemProvider._to_extended_path(start)
        result = os.path.relpath(extended_path, extended_start)
        return FileSystemProvider._strip_extended_prefix(result)

    @staticmethod
    def safe_getsize(path: str) -> int:
        """Get file size with extended path support.

        Args:
            path: File path to get size of

        Returns:
            File size in bytes

        Note:
            Automatically handles Windows extended path format for paths > 260 chars.
        """
        return os.path.getsize(FileSystemProvider._to_extended_path(path))

    @staticmethod
    def safe_stat(path: str):
        """Get file statistics with extended path support.

        Args:
            path: File path to get statistics for

        Returns:
            os.stat_result object

        Note:
            Automatically handles Windows extended path format for paths > 260 chars.
        """
        return os.stat(FileSystemProvider._to_extended_path(path))

    @staticmethod
    def safe_dirname(path: str) -> str:
        """Get directory name with extended path support.

        Args:
            path: File path to get directory of

        Returns:
            Directory path (without extended prefix)

        Note:
            Result has extended prefix stripped for consistent path handling.
        """
        extended_path = FileSystemProvider._to_extended_path(path)
        result = os.path.dirname(extended_path)
        return FileSystemProvider._strip_extended_prefix(result)

    # =============================================================================
    # Capability Query Methods (implement interface)
    # =============================================================================

    def supports_redirect_download(self) -> bool:
        """FileSystemProvider supports redirect-based downloads."""
        return True

    def supports_redirect_upload(self) -> bool:
        """FileSystemProvider supports redirect-based uploads."""
        return True

    def supports_multipart_upload(self) -> bool:
        """FileSystemProvider supports multipart uploads."""
        return True

    def supports_native_metadata(self, resource_address: str) -> bool:
        """FileSystemProvider stores native metadata for valid addresses."""
        return self.is_address_valid(resource_address)

    # =============================================================================
    # HTTP Route Registration
    # =============================================================================

    def register_http_routes(self, app: "FastAPI") -> None:
        """Register filesystem-specific HTTP routes for redirect operations.

        This registers:
        - Static file mounts for download redirects (/download, /download-by-identity)
        - Upload endpoints for redirect-based uploads (/upload/{path})
        - Multipart upload endpoints (/upload_part/{upload_id}/{part_number}/{path})
        """
        from fastapi import (
            HTTPException,
            Path,
            Request,
        )
        from fastapi.staticfiles import StaticFiles
        from starlette.responses import JSONResponse

        # Mount static file directories for direct HTTP download redirects
        app.mount(
            "/download",
            StaticFiles(directory=self._content_dir, html=False),
            name="download-static",
        )
        app.mount(
            "/download-by-identity",
            StaticFiles(directory=self._versions_dir, html=False),
            name="download-by-identity-static",
        )

        # Capture self for use in closures
        backend = self

        async def materialize_redirect_upload(request: Request, resource_address: str, path_upload_token: Optional[str] = None):
            """Materialize a redirect upload with any one-time bound state."""
            if backend._read_only:
                raise HTTPException(412, "Write is not allowed: the storage is read-only.")
            native_metadata = {}
            previous_version = None
            if_match_etag = None
            fail_if_exists = False
            header_upload_token = request.headers.get(REDIRECT_NATIVE_METADATA_HEADER)
            if path_upload_token is not None and header_upload_token not in (None, path_upload_token):
                raise HTTPException(400, "Redirect upload tokens in URL and header do not match")
            upload_token = path_upload_token or header_upload_token
            if not backend.is_address_valid(resource_address):
                raise HTTPException(400, f"Invalid resource address: {resource_address}")
            if backend.is_version_address(resource_address):
                raise HTTPException(400, f"Cannot write to individual version address: {resource_address}")
            try:
                backend.check_write_permission_on_address(resource_address)
            except ValueError as e:
                raise HTTPException(400, str(e)) from e
            except (PermissionError, IsADirectoryError, OSError) as e:
                raise HTTPException(403, f"Can't write to that resource address: {e}") from e
            if upload_token is not None:
                try:
                    upload_state = backend.consume_redirect_upload_state(upload_token)
                except ValueError as e:
                    raise HTTPException(400, str(e)) from e
                if upload_state is None:
                    raise HTTPException(400, "Redirect upload token is invalid or already consumed")
                if upload_state.resource_address is not None and upload_state.resource_address != resource_address:
                    raise HTTPException(400, "Redirect upload token is bound to a different resource address")
                native_metadata = upload_state.native_metadata
                previous_version = upload_state.previous_version
                if_match_etag = upload_state.if_match_etag
                fail_if_exists = upload_state.fail_if_exists

            if native_metadata:
                from local_filesystem_service.filesystem import (
                    effective_native_metadata_support,
                )

                if not effective_native_metadata_support(resource_address, backend=backend):
                    raise HTTPException(501, "Native metadata is not supported for this resource address")
            try:
                resource_identity = backend.write_version(
                    resource_address,
                    await request.body(),
                    previous_version=previous_version,
                    fail_if_exists=fail_if_exists,
                    native_metadata=native_metadata,
                    if_match_etag=if_match_etag,
                )
            except EtagMismatchError as e:
                raise HTTPException(412, str(e)) from e
            except FileExistsError as e:
                raise HTTPException(409, str(e)) from e
            version_path = self.get_path_from_identity(resource_identity)
            relative_version_path = os.path.relpath(version_path, backend._versions_dir)
            return JSONResponse(headers={"x-nvidia-storage-upload-location": relative_version_path}, content={})

        @app.post("/upload-token/{upload_token}/{resource_address:path}")
        async def upload_file_with_token(
            request: Request,
            upload_token: str = Path(...),
            resource_address: str = Path(...),
        ):
            """Redirect upload endpoint whose URL requires one-time state."""
            return await materialize_redirect_upload(request, resource_address, upload_token)

        @app.post("/upload/{resource_address:path}")
        async def upload_file(request: Request, resource_address: str = Path(...)):
            """Direct upload endpoint for unconditional redirect uploads."""
            return await materialize_redirect_upload(request, resource_address)

        @app.post("/upload_part/{upload_id}/{part_number}/{resource_address:path}")
        async def upload_file_part(request: Request, upload_id: str, part_number: str, resource_address: str = Path(...)):
            """Upload a single part of a multipart upload.

            The part is stored at a location derived only from the upload session (upload_id, part_number);
            resource_address is part of the URL for readability and is not used to build any path.
            """
            if backend._read_only:
                raise HTTPException(412, "Write is not allowed: the storage is read-only.")
            if not _PART_NUMBER_PATTERN.fullmatch(part_number) or int(part_number) > _MAX_PART_NUMBER:
                raise HTTPException(400, "Invalid part_number")
            if "demo-multipart-upload" not in request.headers:
                raise HTTPException(400, "Client did not supply headers returned by multipart prepare part")
            # Answer late or bogus parts before reading the body; store_upload_part checks again for a session
            # that is completed or aborted while the body streams in.
            try:
                backend._upload_session_path(upload_id)
            except ValueError as e:
                raise HTTPException(400, str(e)) from e
            if not backend.upload_session_exists(upload_id):
                raise HTTPException(404, f"Upload session {upload_id} not found")
            try:
                receipt = backend.store_upload_part(upload_id, int(part_number), await request.body())
            except ValueError as e:
                raise HTTPException(400, str(e)) from e
            except FileNotFoundError as e:
                # Like a third party store answering for an unknown, completed or aborted upload (S3: NoSuchUpload)
                raise HTTPException(404, str(e)) from e
            return JSONResponse(content={}, headers={UPLOAD_PART_RECEIPT_HEADER: receipt})

    # =============================================================================
    # Redirect URL Construction for Identity-based Reads
    # =============================================================================

    def construct_redirect_url_for_identity(self, resource_identity: str, redirect_host: str, redirect_port: int) -> str:
        """Construct a redirect URL for reading a specific version by identity."""
        path = self.get_path_from_identity(resource_identity)
        relative_path = self.safe_relpath(path, self._versions_dir).replace("\\", "/")
        encoded_path = urllib.parse.quote_plus(relative_path)
        return f"{redirect_host}:{redirect_port}/download-by-identity/{encoded_path}"

    # =============================================================================
    # Redirect Upload Completion
    # =============================================================================

    def complete_redirect_upload(self, destination_resource_address: str, completion_headers: Dict[str, str]) -> RedirectUploadResult:
        """Complete a redirect-based upload using completion headers."""
        upload_location = completion_headers.get("x-nvidia-storage-upload-location")
        if not upload_location:
            raise ValueError("Missing x-nvidia-storage-upload-location header")

        version_path = os.path.join(self._versions_dir, upload_location)
        # The header comes back from the client: only accept a location inside the versions area.
        if os.path.isabs(upload_location) or not FileSystemProvider._is_sub_path(version_path, self._versions_dir):
            raise ValueError(f"Invalid value for x-nvidia-storage-upload-location: {upload_location}")
        if not self._version_path_exists(upload_location):
            raise FileNotFoundError(f"Invalid value for x-nvidia-storage-upload-location: {upload_location}")

        info = self._stat(version_path)

        return RedirectUploadResult(
            resource_identity=info.resource_identity,
            metadata=info.metadata,
        )

    def create_redirect_upload(
        self,
        native_metadata: Optional[Dict[str, Any]] = None,
        *,
        resource_address: Optional[str] = None,
        previous_version: Optional[str] = None,
        fail_if_exists: bool = False,
        if_match_etag: Optional[str] = None,
    ) -> Optional[str]:
        """Create one-time redirect state and return its bearer token."""
        conditional = previous_version is not None or if_match_etag is not None or fail_if_exists
        if not native_metadata and not conditional:
            return None
        if conditional and resource_address is None:
            raise ValueError("conditional redirect uploads must bind a resource address")

        self._prune_redirect_upload_native_metadata()
        upload_token = uuid.uuid4().hex
        self._save_native_metadata_file(
            self._redirect_upload_native_metadata_path(upload_token),
            native_metadata,
        )
        state_path = self._redirect_upload_state_path(upload_token)
        os.makedirs(FileSystemProvider._to_extended_path(os.path.dirname(state_path)), exist_ok=True)
        with open(FileSystemProvider._to_extended_path(state_path), "w", encoding="utf-8") as state_file:
            json.dump(
                {
                    "resource_address": resource_address,
                    "previous_version": previous_version,
                    "if_match_etag": if_match_etag,
                    "fail_if_exists": fail_if_exists,
                },
                state_file,
            )
        return upload_token

    def consume_redirect_upload_state(self, upload_token: str) -> Optional[RedirectUploadState]:
        """Atomically consume a redirect upload token and its bound state."""
        native_metadata_path = self._redirect_upload_native_metadata_path(upload_token)
        upload_dir = os.path.dirname(native_metadata_path)
        consumed_upload_dir = f"{upload_dir}.consumed.{uuid.uuid4().hex}"
        try:
            os.rename(
                FileSystemProvider._to_extended_path(upload_dir),
                FileSystemProvider._to_extended_path(consumed_upload_dir),
            )
        except FileNotFoundError:
            return None
        except OSError as e:
            logging.warning(f"Failed to consume redirect upload state '{upload_dir}': {e}")
            raise

        try:
            native_metadata = self._load_native_metadata_file(os.path.join(consumed_upload_dir, "native_metadata.json"))
            state_path = os.path.join(consumed_upload_dir, "state.json")
            with open(FileSystemProvider._to_extended_path(state_path), encoding="utf-8") as state_file:
                state = json.load(state_file)
            resource_address = state.get("resource_address")
            previous_version = state.get("previous_version")
            if_match_etag = state.get("if_match_etag")
            fail_if_exists = state.get("fail_if_exists", False)
            if resource_address is not None and not isinstance(resource_address, str):
                raise ValueError("redirect upload resource address is invalid")
            if previous_version is not None and not isinstance(previous_version, str):
                raise ValueError("redirect upload previous version is invalid")
            if if_match_etag is not None and not isinstance(if_match_etag, str):
                raise ValueError("redirect upload if_match_etag is invalid")
            if not isinstance(fail_if_exists, bool):
                raise ValueError("redirect upload fail_if_exists is invalid")
            return RedirectUploadState(resource_address, native_metadata, previous_version, fail_if_exists, if_match_etag)
        except (OSError, json.JSONDecodeError, AttributeError) as e:
            raise ValueError("redirect upload state is invalid") from e
        finally:
            self.remove_file_if_exists(consumed_upload_dir, self._redirect_upload_native_metadata_root())

    def consume_redirect_upload_native_metadata(self, upload_token: str) -> Dict[str, Any]:
        """Consume a redirect token and return only its native metadata."""
        state = self.consume_redirect_upload_state(upload_token)
        return state.native_metadata if state is not None else {}

    def discard_redirect_upload_native_metadata(self, upload_token: str) -> None:
        """Delete pending native metadata for a redirect upload token without loading it."""
        native_metadata_path = self._redirect_upload_native_metadata_path(upload_token)
        upload_dir = os.path.dirname(native_metadata_path)
        self.remove_file_if_exists(upload_dir, self._redirect_upload_native_metadata_root())

    # =============================================================================
    # Multipart Upload Management
    # =============================================================================

    def create_upload_session(self, upload_id: str, native_metadata: Optional[Dict[str, Any]] = None) -> None:
        """Create a new multipart upload session."""
        upload_id_path = self._upload_session_path(upload_id)
        self.safe_makedirs(upload_id_path, exist_ok=True)
        self._save_native_metadata_file(self._upload_session_native_metadata_path(upload_id), native_metadata)

    def get_upload_part_path(self, upload_id: str, part_number: int, resource_address: Optional[str] = None) -> str:
        """Get the filesystem path where an upload part is stored: uploads/<upload_id>/part-<part_number>.

        The path is derived from the upload session only. resource_address is accepted for interface
        compatibility and ignored, so no client-supplied address can steer where a part is written or read.

        Raises:
            ValueError: If upload_id or part_number is invalid, or the path would leave the session directory.
        """
        if isinstance(part_number, bool) or not isinstance(part_number, int) or not 0 <= part_number <= _MAX_PART_NUMBER:
            raise ValueError(f"Invalid part_number: {part_number}")
        session_path = self._upload_session_path(upload_id)
        part_path = os.path.join(session_path, f"part-{part_number}")
        # Resolves symlinks: a session directory that links elsewhere must not redirect part I/O.
        if not FileSystemProvider._is_sub_path(part_path, self._uploads_dir):
            raise ValueError(f"Upload part path is outside of the upload area: upload_id {upload_id}")
        return part_path

    @staticmethod
    def _upload_part_receipt(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def store_upload_part(self, upload_id: str, part_number: int, data: bytes) -> str:
        """Store one part of an existing multipart upload session and return its receipt.

        Returns:
            The opaque receipt the client must hand back in the UPLOAD_PART_RECEIPT_HEADER completion header.

        Raises:
            ValueError: If upload_id or part_number is invalid.
            FileNotFoundError: If no session with this upload_id exists (never started, completed or aborted).
        """
        self._ensure_writable("Upload part")
        part_path = self.get_upload_part_path(upload_id, part_number)
        if not self.safe_isdir(self._upload_session_path(upload_id)):
            raise FileNotFoundError(f"No active multipart upload for upload id {upload_id}")
        # Write to a temporary sibling and rename, so a concurrent completion never reads a half-written part.
        # The session directory is never (re)created here: if it was removed meanwhile, open() fails.
        temp_path = f"{part_path}.{uuid.uuid4().hex}.tmp"
        try:
            with self.safe_open(temp_path, "wb") as part_file:
                part_file.write(data)
            os.replace(FileSystemProvider._to_extended_path(temp_path), FileSystemProvider._to_extended_path(part_path))
        except FileNotFoundError as e:
            raise FileNotFoundError(f"No active multipart upload for upload id {upload_id}") from e
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.remove(FileSystemProvider._to_extended_path(temp_path))
        return self._upload_part_receipt(data)

    def read_upload_part(self, upload_id: str, part_number: int, completion_headers: Dict[str, str]) -> bytes:
        """Return the bytes of a stored part, after checking the client's completion headers against it.

        The part is located from the server-side session only; completion_headers (client input) are used just to
        verify that the client completes the part it uploaded.

        Raises:
            ValueError: If the receipt header is missing or does not match the stored part, or the ids are invalid.
            FileNotFoundError: If the part was never uploaded to this session.
        """
        headers = {name.lower(): value for name, value in completion_headers.items()}
        receipt = headers.get(UPLOAD_PART_RECEIPT_HEADER)
        if not receipt:
            raise ValueError(f"part {part_number} is missing the required header {UPLOAD_PART_RECEIPT_HEADER}")
        part_path = self.get_upload_part_path(upload_id, part_number)
        if not self.safe_isfile(part_path):
            raise FileNotFoundError(f"part {part_number} was not uploaded to upload id {upload_id}")
        with self.safe_open(part_path, "rb") as part_file:
            data = part_file.read()
        # Compare bytes: compare_digest() rejects non-ASCII str with TypeError, and the receipt is client input.
        if not hmac.compare_digest(self._upload_part_receipt(data).encode("ascii"), receipt.encode("utf-8", "surrogatepass")):
            raise ValueError(f"part {part_number} does not match the {UPLOAD_PART_RECEIPT_HEADER} returned by its upload")
        return data

    def cleanup_upload_session(self, upload_id: str) -> None:
        """Clean up resources for a completed or aborted upload session."""
        upload_id_path = self._upload_session_path(upload_id)
        self.remove_file_if_exists(upload_id_path, self._uploads_dir)

    def upload_session_exists(self, upload_id: str) -> bool:
        """Check if an upload session exists."""
        try:
            upload_id_path = self._upload_session_path(upload_id)
        except ValueError:
            return False
        return self.safe_isdir(upload_id_path)

    def get_upload_session_native_metadata(self, upload_id: str) -> Dict[str, Any]:
        """Return native metadata bound to a multipart upload session."""
        return self._load_native_metadata_file(self._upload_session_native_metadata_path(upload_id))

    def construct_upload_part_redirect(
        self, upload_id: str, part_number: int, resource_address: str, redirect_host: str, redirect_port: int
    ) -> Dict[str, Any]:
        """Construct redirect properties for uploading a multipart part."""
        relative_path = self.force_relative_path(resource_address)
        url = f"{redirect_host}:{redirect_port}/upload_part/{upload_id}/{part_number}/" + urllib.parse.quote_plus(
            relative_path.replace("\\", "/")
        )
        return {
            "redirect_target_url": url,
            "method": "POST",
            "additional_headers": [("demo-multipart-upload", "1")],
            "completion_header_names": [UPLOAD_PART_RECEIPT_HEADER],
        }

    # =============================================================================
    # Metadata for Path (FileSystemProvider-specific)
    # =============================================================================

    def get_metadata_for_path(self, path: str) -> Metadata:
        """Get metadata for a filesystem path.

        This is a FileSystemProvider-specific helper for getting metadata
        from raw filesystem paths (used internally for redirect completion, etc.)

        Args:
            path: Filesystem path to get metadata for

        Returns:
            Metadata object with size and modification timestamp
        """
        size = self.safe_getsize(path)
        stat_result = self.safe_stat(path)
        modification_dt = datetime.fromtimestamp(stat_result.st_mtime, tz=timezone.utc)
        return Metadata(data_object_size=size, last_modified_timestamp=modification_dt)
