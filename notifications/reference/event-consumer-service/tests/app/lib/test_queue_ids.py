# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import re
import uuid

import pytest
from notification_common.errors.errors import UnprocessableError

from app.lib.queue_ids import (
    QUEUE_ID_PATTERN,
    RECONNECT_TOKEN_MAX_LENGTH,
    RECONNECT_TOKEN_PATTERN,
    _QUEUE_ID_ECHO_LIMIT,
    validate_queue_id,
    validate_reconnect_token,
)
from tests.fixtures.queue_id_bounds import MAX_QUEUE_ID_LENGTH
from tests.fixtures.reconnect_token import REFERENCE_SHAPED_TOKEN


class TestValidateQueueId:
    """
    The shared gate every gRPC surface taking a client-supplied queue id
    runs before touching the broker.

    The bound is what keeps the derived broker name inside RabbitMQ's
    255-byte limit, and the alphabet excludes ``:`` because that is the
    separator in the broker name. An id that got past here would die
    several layers down while the AMQP frame was being built, as a bare
    ``ValueError("Max length exceeded for queue")`` that names neither the
    field nor the rule it broke.
    """

    def test_accepts_a_maximum_length_id(self):
        # The bound itself is legal, so the accepted set reaches exactly as
        # far as the byte-budget arithmetic assumes.
        assert validate_queue_id("a" * MAX_QUEUE_ID_LENGTH) is None

    def test_accepts_every_character_the_pattern_allows(self):
        assert validate_queue_id("Aa0._-") is None

    def test_rejects_an_id_one_character_over_the_maximum(self):
        with pytest.raises(UnprocessableError):
            validate_queue_id("a" * (MAX_QUEUE_ID_LENGTH + 1))

    def test_rejects_an_empty_id(self):
        # ``{1,200}`` has no zero-length spelling: an empty id would name
        # the bare prefix, which is a different queue entirely.
        with pytest.raises(UnprocessableError):
            validate_queue_id("")

    @pytest.mark.parametrize(
        "queue_id",
        ["bad:id", "bad id", "bad/id", "bad*id", "café"],
        ids=["colon", "space", "slash", "star", "non-ascii"],
    )
    def test_rejects_a_disallowed_character(self, queue_id):
        with pytest.raises(UnprocessableError):
            validate_queue_id(queue_id)

    def test_the_rejection_names_the_field_and_the_rule(self):
        # The whole point of validating here rather than letting the frame
        # builder fail: the caller is told which field it got wrong and
        # what would have been accepted.
        with pytest.raises(UnprocessableError) as exc_info:
            validate_queue_id("bad:id")

        assert exc_info.value.user_message == (
            f"Invalid queue_id 'bad:id': must match {QUEUE_ID_PATTERN}"
        )


class TestRejectedQueueIdEcho:
    """
    The rejected id is echoed back, but only enough of it to recognise.

    The value is client-controlled and unbounded until this check runs, and
    the message travels: the rejection is a ``NotificationBaseException``,
    whose text notification_common's ``describe_exception`` renders, so
    ``ExceptionInterceptor`` logs it in its ERROR line and records it on the
    call's span before returning it. Echoing all of it would turn one
    rejected request into a log line as large as the request was.
    """

    @pytest.fixture
    def over_long_id(self):
        return "a" * (MAX_QUEUE_ID_LENGTH + 1)

    @pytest.fixture
    def rejection(self, over_long_id):
        with pytest.raises(UnprocessableError) as exc_info:
            validate_queue_id(over_long_id)
        return exc_info.value.user_message

    def test_echoes_a_short_id_in_full(self):
        # A caller with several queues needs to know which one it got
        # wrong, so nothing is elided when there is nothing to elide.
        with pytest.raises(UnprocessableError) as exc_info:
            validate_queue_id("bad:id")

        assert "'bad:id'" in exc_info.value.user_message

    def test_echoes_an_id_at_the_echo_limit_in_full(self):
        # Exactly at the limit and invalid for its alphabet, not its
        # length: the boundary case that decides whether the truncation is
        # off by one.
        at_limit = "b" * (_QUEUE_ID_ECHO_LIMIT - 1) + ":"

        with pytest.raises(UnprocessableError) as exc_info:
            validate_queue_id(at_limit)

        assert f"'{at_limit}'" in exc_info.value.user_message

    def test_truncates_an_over_long_id_to_the_echo_limit(self, rejection, over_long_id):
        assert f"'{'a' * _QUEUE_ID_ECHO_LIMIT}..." in rejection

    def test_does_not_echo_the_whole_over_long_id(self, rejection, over_long_id):
        assert over_long_id not in rejection

    def test_reports_the_length_that_was_submitted(self, rejection, over_long_id):
        # A length problem stays diagnosable from the message alone, which
        # the truncation would otherwise have hidden.
        assert f"({len(over_long_id)} characters)" in rejection

    def test_still_names_the_rule(self, rejection):
        assert QUEUE_ID_PATTERN in rejection

    def test_the_message_stays_bounded(self, rejection):
        # The property that matters: a rejected request cannot choose how
        # large the resulting log line is.
        assert len(rejection) < 2 * _QUEUE_ID_ECHO_LIMIT + len(QUEUE_ID_PATTERN)

    def test_a_far_longer_id_does_not_make_a_longer_message(
        self, rejection, over_long_id
    ):
        # A 100k-character id grows the message by exactly the extra digits
        # in the reported count -- nothing else scales with input. The delta
        # is derived rather than written out, so the assertion survives a
        # change to MAX_QUEUE_ID_LENGTH.
        far_longer_id = "a" * 100_000
        extra_count_digits = len(str(len(far_longer_id))) - len(str(len(over_long_id)))

        with pytest.raises(UnprocessableError) as exc_info:
            validate_queue_id(far_longer_id)

        assert len(exc_info.value.user_message) == len(rejection) + extra_count_digits


class TestValidateReconnectToken:
    """
    The gate for the other client-supplied id that lands in a broker name.

    The alphabet is deliberately WIDE -- printable ASCII -- because a
    reconnect token is opaque to the client, which only ever echoes back
    one the server minted, so a token that is merely unrecognized has to
    keep reaching the lookup and failing as "queue not found" rather than
    being rejected as malformed. What the pattern rules out is the
    character a broker queue name cannot carry at all: pamqp's
    ``Queue.Declare.validate()`` rejects anything outside printable ASCII
    with a bare ``ValueError('Invalid value for queue')``, raised deep in
    the AMQP frame build after a channel has been checked out, naming
    neither the field nor the rule it broke.
    """

    def test_accepts_a_maximum_length_token(self):
        assert validate_reconnect_token("a" * RECONNECT_TOKEN_MAX_LENGTH) is None

    @pytest.mark.parametrize(
        "token",
        [
            str(uuid.uuid4()),
            REFERENCE_SHAPED_TOKEN,
            "has:colons",
            "has/slashes",
            "ok-token_1.2~",
            "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~",
        ],
        ids=[
            "uuid4",
            "reference-shaped",
            "colon",
            "slash",
            "punctuation",
            "every-printable-punctuation",
        ],
    )
    def test_accepts_a_printable_ascii_token(self, token):
        # A uuid4 is what the server actually mints; the rest are legal
        # shapes a client could echo back. None of them may be turned away
        # here -- an unrecognized token of legal shape is a NOT_FOUND from
        # the lookup, not a 422 from this gate.
        assert validate_reconnect_token(token) is None

    def test_rejects_a_token_one_character_over_the_maximum(self):
        with pytest.raises(UnprocessableError):
            validate_reconnect_token("a" * (RECONNECT_TOKEN_MAX_LENGTH + 1))

    @pytest.mark.parametrize(
        "token",
        ["has spaces", "has\ttabs", "has\nnewlines", "has\x00nulls", "café", ""],
        ids=["space", "tab", "newline", "null", "non-ascii", "empty"],
    )
    def test_rejects_a_token_outside_printable_ascii(self, token):
        # Each of these is a value RabbitMQ cannot name a queue with, so a
        # token carrying one could only ever have failed -- the question is
        # whether it fails here, naming the field, or several layers down
        # in pamqp's frame builder. The empty string is in the set for a
        # different reason: it names no queue at all, and the surfaces that
        # cannot distinguish it from an absent token check for one before
        # calling this.
        with pytest.raises(UnprocessableError):
            validate_reconnect_token(token)

    def test_the_rejection_names_the_field_and_the_rule(self):
        with pytest.raises(UnprocessableError) as exc_info:
            validate_reconnect_token("café")

        assert exc_info.value.user_message == (
            f"Invalid reconnect_token: must be 1 to "
            f"{RECONNECT_TOKEN_MAX_LENGTH} printable ASCII characters "
            f"(no spaces, no control or non-ASCII characters)"
        )

    def test_the_same_message_is_given_for_an_over_long_token(self):
        # One rule, one message: a caller is not told which half of the
        # pattern it broke, because the message names both halves and the
        # value that broke them cannot be echoed.
        with pytest.raises(UnprocessableError) as exc_info:
            validate_reconnect_token("a" * (RECONNECT_TOKEN_MAX_LENGTH + 1))

        assert exc_info.value.user_message.startswith(
            "Invalid reconnect_token: must be"
        )

    def test_the_rejection_does_not_echo_the_token(self):
        # A reconnect token is the queue's identifier: an authorized
        # principal that obtains it could attach to the same queue and take
        # a share of its events (presenting it is not on its own access --
        # that still needs a valid bearer token, and every delivered event
        # is authorized per principal by the permissions policy). An error
        # message travels into logs on both sides of the call, so the
        # offending value stays out of it --
        # including any leading fragment of it, which is why the assertion
        # is on a distinctive marker rather than on the whole string.
        marker = "s3cret"
        token = marker + "a" * RECONNECT_TOKEN_MAX_LENGTH

        with pytest.raises(UnprocessableError) as exc_info:
            validate_reconnect_token(token)

        assert marker not in str(exc_info.value)


class TestReconnectTokenPatternIsSharedWithRest:
    """
    One constraint, one spelling.

    The gRPC half runs ``RECONNECT_TOKEN_PATTERN`` through
    ``validate_reconnect_token``; the REST half hands the same string to
    FastAPI as a declarative ``pattern=`` on the query parameter and the
    ``Last-Event-ID`` header. Both halves therefore reject the same tokens
    only for as long as the pattern stays one value carrying one bound.
    """

    def test_the_pattern_interpolates_the_shared_length_bound(self):
        # The bound is written once and interpolated, so the byte-budget
        # arithmetic behind it cannot drift from the regex that enforces it.
        assert f"{{1,{RECONNECT_TOKEN_MAX_LENGTH}}}" in RECONNECT_TOKEN_PATTERN

    def test_the_pattern_is_the_documented_printable_ascii_range(self):
        assert RECONNECT_TOKEN_PATTERN.startswith(r"^[\x21-\x7e]")

    @pytest.mark.parametrize(
        "token",
        [
            "ok-token",
            REFERENCE_SHAPED_TOKEN,
            "has spaces",
            "café",
            "",
            "a" * (RECONNECT_TOKEN_MAX_LENGTH + 1),
        ],
        ids=["ordinary", "reference-shaped", "space", "non-ascii", "empty", "too-long"],
    )
    def test_the_validator_agrees_with_the_declarative_pattern(self, token):
        # The gRPC half is imperative and the REST half is declarative, so
        # nothing but this makes them the same rule. Asserted as "the two
        # verdicts match", which stays true if the pattern changes and both
        # halves follow it -- and fails the moment the validator grows a
        # rule of its own.
        matches_pattern = re.fullmatch(RECONNECT_TOKEN_PATTERN, token) is not None

        try:
            validate_reconnect_token(token)
            validator_accepts = True
        except UnprocessableError:
            validator_accepts = False

        assert validator_accepts is matches_pattern
