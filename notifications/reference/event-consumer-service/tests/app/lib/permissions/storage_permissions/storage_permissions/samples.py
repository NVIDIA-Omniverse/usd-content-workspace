# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Listing outcomes shared by the ``storage_permissions`` tests."""

from app.lib.permissions.storage_permissions.directory_contents import (
    DirectoryContents,
    ListingOutcome,
)

#: The outcomes that let the principal list the folder.
AUTHORIZED_OUTCOMES = [ListingOutcome.LISTED, ListingOutcome.EMPTY_LISTING]

#: The outcomes that do not.
UNAUTHORIZED_OUTCOMES = [
    ListingOutcome.FORBIDDEN,
    ListingOutcome.UNSUPPORTED_ADDRESS,
    ListingOutcome.UNRECOGNIZED_NOT_FOUND,
]


def listing(outcome: ListingOutcome) -> DirectoryContents:
    """
    The ``DirectoryContents`` ``fetch_from_storage_api`` returns for an
    ``outcome``: empty sets for an authorized listing, ``None`` otherwise,
    and the outcome itself, which ``_dir_was_not_deleted`` keys on.
    """
    if outcome in AUTHORIZED_OUTCOMES:
        return DirectoryContents(file_paths=[], folder_paths=[], outcome=outcome)
    return DirectoryContents(outcome=outcome)
