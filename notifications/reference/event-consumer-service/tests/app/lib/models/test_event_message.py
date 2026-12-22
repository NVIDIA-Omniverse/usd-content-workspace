# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import codecs
import json
import time

import pytest

from app.lib.models.event_message import UNPARSEABLE_BODY_EXC, EventMessage


def test_initializes_with_message_and_current_time(mocker):
    message = {"event_type": "test_event", "data": "test"}

    mocker.patch.object(time, "perf_counter", return_value=100.0)
    event_msg = EventMessage(message)

    assert event_msg.message == message
    assert event_msg.processing_started_at == 100.0


def test_initializes_with_custom_start_time():
    message = {"event_type": "test_event"}
    custom_start_time = 50.0

    event_msg = EventMessage(message, processing_started_at=custom_start_time)

    assert event_msg.message == message
    assert event_msg.processing_started_at == custom_start_time


class TestEventType:

    def test_returns_event_type_from_message(self):
        message = {"event_type": "user_created", "data": "test"}
        event_msg = EventMessage(message)

        assert event_msg.event_type == "user_created"

    def test_returns_unknown_when_event_type_missing(self):
        message = {"data": "test"}
        event_msg = EventMessage(message)

        assert event_msg.event_type == "unknown"

    def test_returns_unknown_when_event_type_is_none(self):
        message = {"event_type": None, "data": "test"}
        event_msg = EventMessage(message)

        assert event_msg.event_type == "unknown"

    def test_returns_unknown_when_event_type_is_empty_string(self):
        message = {"event_type": "", "data": "test"}
        event_msg = EventMessage(message)

        assert event_msg.event_type == "unknown"


class TestProcessingDurationMs:

    def test_calculates_duration_in_milliseconds(self, mocker):
        message = {"event_type": "test_event"}

        mocker.patch.object(time, "perf_counter", side_effect=[100.0, 100.5])
        event_msg = EventMessage(message)
        duration = event_msg.processing_duration_ms

        assert duration == 500.0


#: Deeper than the interpreter's recursion limit, so the JSON parser raises
#: ``RecursionError`` before it reaches the end of the body.
_NESTING_PAST_THE_RECURSION_LIMIT = 100_000

#: More digits than the interpreter's default integer string limit (4300).
_DIGITS_PAST_THE_INT_LIMIT = 5_000

#: The UTF-8 byte-order mark, which ``from_body`` strips once from the front.
_BOM = codecs.BOM_UTF8

#: Bodies that are not a UTF-8 JSON object, with the exception class each
#: one raises. The JSON ``\u`` escapes are spelled in raw bytes, so each is
#: the six characters a publisher would send, not a decoded character.
_UNPARSEABLE_BODIES = [
    pytest.param(b'\xff{"a": 1}', UnicodeDecodeError, id="not_utf8"),
    pytest.param('{"a": 1}'.encode("utf-16"), UnicodeDecodeError, id="utf16"),
    pytest.param(b"not json", json.JSONDecodeError, id="not_json"),
    pytest.param(b"[1]", TypeError, id="array"),
    pytest.param(b'"s"', TypeError, id="string"),
    pytest.param(b"1", TypeError, id="number"),
    pytest.param(b"true", TypeError, id="boolean"),
    pytest.param(b"null", TypeError, id="null"),
    pytest.param(
        b"[" * _NESTING_PAST_THE_RECURSION_LIMIT, RecursionError, id="too_deep"
    ),
    pytest.param(
        b'{"a": ' + b"1" * _DIGITS_PAST_THE_INT_LIMIT + b"}",
        ValueError,
        id="integer_past_the_digit_limit",
    ),
    pytest.param(
        rb'{"event_type": "x", "message": {"k": "\ud800"}}',
        UnicodeEncodeError,
        id="lone_surrogate_in_a_value",
    ),
    pytest.param(rb'{"\ud800": 1}', UnicodeEncodeError, id="lone_surrogate_in_a_key"),
    pytest.param(
        rb'{"a": [{"b": ["\udfff"]}]}',
        UnicodeEncodeError,
        id="lone_surrogate_nested",
    ),
    pytest.param(
        rb'{"a": "\uD800"}', UnicodeEncodeError, id="lone_surrogate_in_upper_case"
    ),
    pytest.param(rb'{"a": "\udc00\ud800"}', UnicodeEncodeError, id="reversed_pair"),
    pytest.param(
        rb'{"a": "\\\ud800"}',
        UnicodeEncodeError,
        id="escaped_backslash_then_lone_surrogate",
    ),
    pytest.param(_BOM + b"[1]", TypeError, id="bom_then_array"),
    pytest.param(_BOM + _BOM + b'{"a": 1}', json.JSONDecodeError, id="two_boms"),
    pytest.param(
        _BOM + rb'{"a": "\ud800"}',
        UnicodeEncodeError,
        id="bom_then_lone_surrogate",
    ),
]


class TestFromBody:
    def test_returns_the_parsed_object(self):
        body = b'{"event_type": "test_event", "data": {"k": [1, 2]}}'

        event_msg = EventMessage.from_body(body)

        assert event_msg.message == {"event_type": "test_event", "data": {"k": [1, 2]}}

    def test_accepts_a_valid_surrogate_pair(self):
        # json.dumps escapes a character outside the BMP as a surrogate pair,
        # which matches the surrogate pre-check; the round-trip must then
        # clear it, because json.loads joins the pair into one character.
        body = json.dumps({"a": "\N{GRINNING FACE}"}).encode()

        event_msg = EventMessage.from_body(body)

        assert event_msg.message == {"a": "\N{GRINNING FACE}"}

    def test_accepts_an_escaped_backslash_before_surrogate_like_text(self):
        # "\\ud800" is an escaped backslash followed by the text "ud800", not
        # a surrogate escape, though it matches the pre-check.
        event_msg = EventMessage.from_body(rb'{"a": "\\ud800"}')

        assert event_msg.message == {"a": "\\ud800"}

    def test_accepts_a_leading_byte_order_mark(self):
        event_msg = EventMessage.from_body(_BOM + b'{"a": 1}')

        assert event_msg.message == {"a": 1}

    def test_keeps_a_byte_order_mark_inside_a_value(self):
        # Only the one at the front of the body is stripped.
        body = _BOM + b'{"a": "' + _BOM + b'x"}'

        event_msg = EventMessage.from_body(body)

        assert event_msg.message == {"a": "\N{ZERO WIDTH NO-BREAK SPACE}x"}

    @pytest.mark.parametrize("body, error", _UNPARSEABLE_BODIES)
    def test_raises_the_class_for_the_bodys_shape(self, body, error):
        with pytest.raises(UNPARSEABLE_BODY_EXC) as exc_info:
            EventMessage.from_body(body)

        assert type(exc_info.value) is error
