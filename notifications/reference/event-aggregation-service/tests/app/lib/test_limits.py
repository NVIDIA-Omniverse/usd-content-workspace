# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json

import pytest
from notification_common.rabbitmq.omni_event import OmniEvent

from app.lib.limits import (
    MAX_EVENT_MESSAGE_BYTES,
    MAX_EVENT_TYPE_LENGTH,
    event_type_violation,
    length_violation,
    message_size_violation,
)
from tests.conftest import EMAIL_SHAPED_TYPE, OFF_GRAMMAR_TYPES

# The violations an event type can have, as the API reports them.
UNSPECIFIED = "must be specified"
OVER_LENGTH = (
    f"must be at most {MAX_EVENT_TYPE_LENGTH} characters, "
    f"but is {MAX_EVENT_TYPE_LENGTH + 1}"
)
OFF_GRAMMAR = "must match ^[a-zA-Z0-9._-]+$"


class TestMessageSizeViolation:
    def test_accepts_a_message_at_the_limit(self, message_of_size):
        assert message_size_violation(message_of_size(MAX_EVENT_MESSAGE_BYTES)) is None

    def test_rejects_a_message_over_the_limit(self, message_of_size):
        violation = message_size_violation(message_of_size(MAX_EVENT_MESSAGE_BYTES + 1))

        assert violation == (
            f"must be at most {MAX_EVENT_MESSAGE_BYTES} bytes when encoded as JSON, "
            f"but is {MAX_EVENT_MESSAGE_BYTES + 1}"
        )

    def test_counts_non_ascii_as_escaped(self):
        # json.dumps escapes the one character U+00E9 as the six characters
        # \u00e9. A sixth of the limit in that character escapes to 65532
        # bytes, and the 9-byte {"k": ""} wrapper takes it to 65541, over it.
        message = {"k": chr(0xE9) * (MAX_EVENT_MESSAGE_BYTES // 6)}

        assert message_size_violation(message) is not None

    def test_measures_the_message_as_the_published_event_encodes_it(self):
        # The limit is only meaningful if it measures the message the way the
        # published event serializes it, so the measured encoding must appear
        # verbatim in the body OmniEvent publishes, its encoded_for_publish().
        message = {"k": chr(0xE9), "n": [1, 2.5, None, True]}
        event = OmniEvent(
            event_type="t",
            occurred_at="2024-10-23T00:00:00Z",
            resource_id="",
            message=message,
        )

        assert json.dumps(message) in event.encoded_for_publish().decode()


class TestLengthViolation:
    def test_accepts_a_value_at_the_limit(self):
        assert length_violation("x" * 8, 8) is None

    def test_rejects_a_value_over_the_limit(self):
        assert length_violation("x" * 9, 8) == "must be at most 8 characters, but is 9"


class TestEventTypeViolation:
    def test_accepts_a_type_using_every_character_class(self):
        # Upper and lower case letters, a digit, ".", "_" and "-".
        assert event_type_violation("Storage.file_created-v2") is None

    def test_accepts_a_type_of_exactly_the_maximum_length(self):
        assert event_type_violation("a" * MAX_EVENT_TYPE_LENGTH) is None

    def test_reports_an_empty_type_as_unspecified(self):
        assert event_type_violation("") == UNSPECIFIED

    @pytest.mark.parametrize(
        "event_type",
        [
            pytest.param("a" * (MAX_EVENT_TYPE_LENGTH + 1), id="grammar-valid"),
            # Off the grammar too, so this tells the length check running
            # first, as on REST, from the grammar check running first.
            pytest.param("@" * (MAX_EVENT_TYPE_LENGTH + 1), id="off-grammar"),
        ],
    )
    def test_reports_a_type_over_the_maximum_length_by_its_length(self, event_type):
        assert event_type_violation(event_type) == OVER_LENGTH

    @pytest.mark.parametrize("event_type", OFF_GRAMMAR_TYPES)
    def test_reports_an_off_grammar_type_by_the_grammar(self, event_type):
        assert event_type_violation(event_type) == OFF_GRAMMAR

    @pytest.mark.parametrize(
        "event_type",
        [
            pytest.param(EMAIL_SHAPED_TYPE, id="off-grammar"),
            pytest.param(
                EMAIL_SHAPED_TYPE + "x" * MAX_EVENT_TYPE_LENGTH, id="over-maximum"
            ),
        ],
    )
    def test_does_not_quote_the_type(self, event_type):
        assert EMAIL_SHAPED_TYPE not in event_type_violation(event_type)
