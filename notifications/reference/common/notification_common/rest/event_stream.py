# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Tell a server-sent-event response from any other, at response start.

This module is the single place the library's REST layer decides that a
response is a server-sent-event stream. Both the tracing middleware (which
records the response's lifetime in ``http.server.stream.duration`` instead of
``http.server.request.duration``) and the access-log middleware (which writes
an opening and a closing record instead of one combined record) call
``is_event_stream``, so the stream-duration histogram and the access-record
shape can never classify the same response differently.

The rule reads the ``content-type`` the response starts with, because it is the
only signal that is fixed by then: ``more_body`` cannot tell a stream from an
ordinary body, since the library's own ``BaseHTTPMiddleware`` layers re-emit
every response as ``more_body=True`` chunks, and the route cannot either, since
a 401 on a server-sent-event route is a short request. Other streamed bodies
are not event streams.
"""

from collections.abc import Iterable
from typing import Final

_EVENT_STREAM_MEDIA_TYPE: Final = b"text/event-stream"


def is_event_stream(headers: Iterable[tuple[bytes, bytes]]) -> bool:
    """
    Return whether the first ``content-type`` header is text/event-stream.

    The header name is matched case-insensitively, and any parameters after the
    media type (``; charset=utf-8``) are ignored.

    :param headers: The raw headers of an ``http.response.start`` message
    :return: True when the response is a server-sent-event stream
    """
    for name, value in headers:
        if name.lower() == b"content-type":
            media_type = value.split(b";", 1)[0].strip().lower()
            return media_type == _EVENT_STREAM_MEDIA_TYPE
    return False
