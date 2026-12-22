# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from notification_common.rest.event_stream import is_event_stream


class TestIsEventStream:
    @pytest.mark.parametrize(
        "headers",
        [
            [(b"content-type", b"text/event-stream")],
            [(b"Content-Type", b"Text/Event-Stream")],
            [(b"content-type", b"text/event-stream; charset=utf-8")],
            [(b"x-other", b"1"), (b"content-type", b" text/event-stream ")],
        ],
        ids=["plain", "mixed-case", "with-parameters", "after-another-header"],
    )
    def test_event_stream_media_type_is_a_stream(self, headers):
        assert is_event_stream(headers) is True

    @pytest.mark.parametrize(
        "headers",
        [
            [],
            [(b"content-type", b"application/json")],
            [(b"content-type", b"text/plain"), (b"content-type", b"text/event-stream")],
        ],
        ids=["no-content-type", "json", "only-the-first-content-type-counts"],
    )
    def test_anything_else_is_not_a_stream(self, headers):
        assert is_event_stream(headers) is False
