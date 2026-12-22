# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import base64
import logging

import pytest

from notification_common.access_log import headers
from tests.conftest import HEADERS_LOGGER

CREDENTIAL_HEADERS = ["Authorization", "COOKIE", "Proxy-Authorization", "set-cookie"]
RESERVED_FIELDS = ["transport", "operation", "endpoint", "request", "response"]
#: Header values around ``ACCESS_LOG_MAX_HEADER_FIELD_LENGTH`` (1024) as
#: written, and whether each is copied: a non-ASCII character is written as a
#: 6-character escape and a newline as a 2-character one.
BOUNDED_VALUES = {
    "ascii-1024": ("a" * 1024, True),
    "ascii-1025": ("a" * 1025, False),
    "non-ascii-1020": ("é" * 170, True),
    "non-ascii-1026": ("é" * 171, False),
    "control-1024": ("\n" * 512, True),
    "control-1026": ("\n" * 513, False),
}
#: An over-length value that a WARNING must never quote: 1400 as written.
LONG_SECRET = "secret-" * 200


def _rest_fields(**values):
    """Run ``rest_header_fields`` on headers named after ``values``' keys."""
    return headers.rest_header_fields(
        [(name.encode(), value.encode("latin-1")) for name, value in values.items()]
    )


def _grpc_fields(**values):
    """Run ``grpc_header_fields`` on metadata named after ``values``' keys."""
    return headers.grpc_header_fields(list(values.items()))


#: Each transport's header-field function, taking the request's headers as
#: ``header=value`` keywords (passed through a dict, as the names hold ``-``).
TRANSPORTS = {"rest": _rest_fields, "grpc": _grpc_fields}


@pytest.fixture
def bounded_map(access_log_headers):
    """Map ``big`` to ``x-big`` and ``rid`` to ``x-request-id``, in that order."""
    access_log_headers({"big": "x-big", "rid": "x-request-id"})


def _warnings(caplog):
    """Return the WARNING messages the header module logged."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and record.name == HEADERS_LOGGER
    ]


@pytest.fixture
def warnings_for(access_log_headers, caplog, real_get_logger):
    """
    Configure the header map, read it once, and return the WARNINGs logged.
    """

    def _read(mapping):
        access_log_headers(mapping)
        with caplog.at_level(logging.WARNING):
            headers.effective_header_map()
        return _warnings(caplog)

    return _read


class TestEffectiveHeaderMap:
    def test_lower_cases_the_header_names_in_configuration_order(
        self, access_log_headers
    ):
        access_log_headers({"ua": "User-Agent", "ip": "X-Forwarded-For"})

        assert headers.effective_header_map() == (
            ("ua", "user-agent"),
            ("ip", "x-forwarded-for"),
        )

    @pytest.mark.parametrize("field", RESERVED_FIELDS)
    def test_reserved_field_is_dropped(self, access_log_headers, field):
        access_log_headers({field: "x-request-id", "rid": "x-request-id"})

        assert headers.effective_header_map() == (("rid", "x-request-id"),)

    @pytest.mark.parametrize("field", RESERVED_FIELDS)
    def test_reserved_field_logs_exactly_one_warning(self, warnings_for, field):
        assert len(warnings_for({field: "x-request-id"})) == 1

    @pytest.mark.parametrize("header", CREDENTIAL_HEADERS)
    def test_credential_header_is_dropped(self, access_log_headers, header):
        access_log_headers({"secret": header, "rid": "x-request-id"})

        assert headers.effective_header_map() == (("rid", "x-request-id"),)

    @pytest.mark.parametrize("header", CREDENTIAL_HEADERS)
    def test_credential_header_logs_exactly_one_warning(self, warnings_for, header):
        assert len(warnings_for({"secret": header})) == 1

    def test_second_call_logs_nothing(self, warnings_for, caplog):
        warnings_for({"transport": "x-request-id"})
        caplog.clear()

        with caplog.at_level(logging.WARNING):
            headers.effective_header_map()

        assert _warnings(caplog) == []

    def test_is_read_once(self, access_log_headers, mocker):
        access_log_headers({"rid": "x-request-id"})
        first = headers.effective_header_map()
        mocker.patch.object(
            headers.common_settings, "access_log_headers", {"ua": "user-agent"}
        )

        assert headers.effective_header_map() is first


@pytest.mark.parametrize("fields_of", TRANSPORTS.values(), ids=list(TRANSPORTS))
class TestAppendBounded:
    """
    ``_append_bounded``, through both header-field functions that call it:
    ``rest_header_fields`` and ``grpc_header_fields`` omit a mapped header whose
    value is longer than ``ACCESS_LOG_MAX_HEADER_FIELD_LENGTH`` (1024) as
    written, and report each such header once per process.
    """

    @pytest.mark.parametrize(
        "value, kept", BOUNDED_VALUES.values(), ids=list(BOUNDED_VALUES)
    )
    def test_value_is_kept_whole_or_omitted_never_truncated(
        self, bounded_map, fields_of, value, kept
    ):
        fields = fields_of(**{"x-big": value, "x-request-id": "r-1"})

        assert fields == ([("big", value)] if kept else []) + [("rid", "r-1")]

    def test_omission_logs_one_warning_naming_the_header_and_length(
        self, bounded_map, fields_of, logger_warnings
    ):
        fields_of(**{"x-big": LONG_SECRET})

        assert logger_warnings(HEADERS_LOGGER) == [
            "Omitting access-log header 'x-big' from a record: its value is 1400 "
            "characters as written, over the limit of 1024; it is reported once"
        ]

    def test_warning_never_quotes_the_value(
        self, bounded_map, fields_of, logger_warnings
    ):
        fields_of(**{"x-big": LONG_SECRET})

        assert "secret-" not in "".join(logger_warnings(HEADERS_LOGGER))

    def test_repeat_logs_nothing_more(self, bounded_map, fields_of, logger_warnings):
        for _ in range(3):
            fields_of(**{"x-big": LONG_SECRET})

        assert len(logger_warnings(HEADERS_LOGGER)) == 1

    def test_repeat_on_the_other_transport_logs_nothing_more(
        self, bounded_map, fields_of, logger_warnings
    ):
        fields_of(**{"x-big": LONG_SECRET})
        other = next(other for other in TRANSPORTS.values() if other is not fields_of)

        fields = other(**{"x-big": LONG_SECRET, "x-request-id": "r-1"})

        assert (fields, len(logger_warnings(HEADERS_LOGGER))) == (
            [("rid", "r-1")],
            1,
        )

    def test_each_header_name_is_reported_once(
        self, access_log_headers, fields_of, logger_warnings
    ):
        access_log_headers({"one": "x-one", "two": "x-two"})

        fields_of(**{"x-one": LONG_SECRET, "x-two": LONG_SECRET})
        fields_of(**{"x-one": LONG_SECRET, "x-two": LONG_SECRET})

        assert [
            message.split("'")[1] for message in logger_warnings(HEADERS_LOGGER)
        ] == ["x-one", "x-two"]

    def test_value_within_the_bound_logs_nothing(
        self, bounded_map, fields_of, logger_warnings
    ):
        fields_of(**{"x-big": "a" * 1024})

        assert (logger_warnings(HEADERS_LOGGER), headers._omitted_for_length) == (
            [],
            set(),
        )


class TestRestHeaderFields:
    def test_mixed_case_configured_header_matches_a_lower_case_one(
        self, access_log_headers
    ):
        access_log_headers({"rid": "X-Request-ID"})

        assert headers.rest_header_fields([(b"x-request-id", b"r-1")]) == [
            ("rid", "r-1")
        ]

    def test_fields_follow_the_header_map_order(self, access_log_headers):
        access_log_headers({"ua": "user-agent", "rid": "x-request-id"})

        assert headers.rest_header_fields(
            [(b"x-request-id", b"r-1"), (b"user-agent", b"probe")]
        ) == [("ua", "probe"), ("rid", "r-1")]

    @pytest.mark.parametrize(
        "raw_headers",
        [[], [(b"x-request-id", b"")]],
        ids=["absent", "empty"],
    )
    def test_absent_or_empty_header_omits_the_field(
        self, access_log_headers, raw_headers
    ):
        access_log_headers({"rid": "x-request-id"})

        assert headers.rest_header_fields(raw_headers) == []

    def test_first_occurrence_wins(self, access_log_headers):
        access_log_headers({"rid": "x-request-id"})

        assert headers.rest_header_fields(
            [(b"X-Request-Id", b"first"), (b"x-request-id", b"second")]
        ) == [("rid", "first")]

    def test_credential_header_is_never_copied(self, access_log_headers):
        access_log_headers({"auth": "Authorization"})

        assert headers.rest_header_fields([(b"authorization", b"Bearer t")]) == []

    def test_empty_map_copies_nothing(self, access_log_headers):
        access_log_headers({})

        assert headers.rest_header_fields([(b"x-request-id", b"r-1")]) == []


class TestGrpcHeaderFields:
    def test_mixed_case_configured_header_matches_the_metadata_key(
        self, access_log_headers
    ):
        access_log_headers({"rid": "X-Request-ID"})

        assert headers.grpc_header_fields([("x-request-id", "r-1")]) == [("rid", "r-1")]

    def test_binary_value_is_recorded_as_its_base64(self, access_log_headers):
        access_log_headers({"tb": "trace-bin"})
        value = b"\x00\xff\x10"

        assert headers.grpc_header_fields([("trace-bin", value)]) == [
            ("tb", base64.b64encode(value).decode("ascii"))
        ]

    def test_bytes_value_of_a_text_key_is_decoded(self, access_log_headers):
        access_log_headers({"rid": "x-request-id"})

        assert headers.grpc_header_fields([("x-request-id", b"r-1")]) == [
            ("rid", "r-1")
        ]

    @pytest.mark.parametrize(
        "metadata",
        [None, [], [("x-request-id", "")]],
        ids=["no-metadata", "absent", "empty"],
    )
    def test_absent_or_empty_metadata_omits_the_field(
        self, access_log_headers, metadata
    ):
        access_log_headers({"rid": "x-request-id"})

        assert headers.grpc_header_fields(metadata) == []

    def test_first_occurrence_wins(self, access_log_headers):
        access_log_headers({"rid": "x-request-id"})

        assert headers.grpc_header_fields(
            [("x-request-id", "first"), ("x-request-id", "second")]
        ) == [("rid", "first")]

    def test_credential_header_is_never_copied(self, access_log_headers):
        access_log_headers({"auth": "authorization"})

        assert headers.grpc_header_fields([("authorization", "Bearer t")]) == []
