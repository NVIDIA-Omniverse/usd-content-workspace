# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The report of the storage events dropped against an unauthorized
storage-permissions cache entry.

Each unauthorized entry's unreported drop count is reported once, when the
entry leaves a stream's cache. These are the pieces the tests of every exit
point share: the report line's opening text and that of the fetch-time
unauthorized-listing line, a way to recognise a line by it, a distinctive
count, and a builder for an entry carrying that count. The
``drop_reports`` fixture that captures the report lines is in
``tests/app/conftest.py``.

Each line's message is its fixed opening text followed by its values in
parentheses, such as ``(queue_ref=..., dropped_events=7)``: the log formatters
write no record extras, so the values have to be in the message to reach a
log sink. A line is therefore recognised by its opening text, not by its
whole message.
"""

import logging

from app.lib.permissions.storage_permissions.directory_contents import (
    DirectoryContents,
    ListingOutcome,
)

#: The opening text of the line that reports the events dropped against an
#: unauthorized entry as it leaves the stream's cache.
DROP_REPORT_MESSAGE = (
    "storage events were dropped for a directory the storage listing "
    "did not authorize"
)

#: The opening text of the line that records a listing which left a
#: directory unauthorized.
UNAUTHORIZED_LISTING_MESSAGE = (
    "storage listing did not authorize a directory; "
    "its storage events are dropped until the recheck"
)


def opens_with(record: logging.LogRecord, message: str) -> bool:
    """
    Whether ``record`` is the line whose opening text is ``message``: its
    message is that text followed by its parenthesised values.
    """
    return record.getMessage().startswith(f"{message} (")


#: A drop count no other value in these tests collides with, so a record
#: carrying it is a report of these drops.
DROPPED = 7


def unauthorized_entry_with_drops(
    dir_path: str,
    outcome: ListingOutcome | None = ListingOutcome.FORBIDDEN,
    dropped: int = DROPPED,
) -> DirectoryContents:
    """
    An unauthorized entry for ``dir_path`` with ``dropped`` unreported drops
    against it.

    ``outcome=None`` builds it the way Redis hydration does, which records
    no outcome.
    """
    if outcome is None:
        entry = DirectoryContents.from_redis(
            authorized=False,
            files=None,
            folders=None,
            expires_at=0,
            prev={},
            dir_path=dir_path,
        )
    else:
        entry = DirectoryContents(dir_path=dir_path, outcome=outcome)
    # Incremented as the readers in storage_permissions do.
    entry.dropped_events += dropped
    return entry
