# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import logging
import sys
from unittest.mock import call

import pytest

from notification_common.access_log import records

ENDPOINT = "GET /api/v1/events/{eid}"
#: An access object whose values would break a naive line format.
AWKWARD_ACCESS = {"transport": "REST", "endpoint": "GET /a\nb", "note": "café"}


class _NotJson:
    """A value ``json.dumps`` cannot serialize."""

    def __str__(self):
        return "not-json"


@pytest.fixture
def mock_stdout(mocker):
    """
    Return a callable that replaces ``sys.stdout`` with a mock and returns it.

    It is called from the test body, not at fixture setup: pytest installs its
    own capture stream again when the test's call phase starts.
    """

    def _patch():
        return mocker.patch.object(sys, "stdout")

    return _patch


@pytest.fixture
def logging_disabled():
    """Disable every log level for the test, then restore logging."""
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


class TestAccessRecord:
    def test_keys_are_in_contract_order(self):
        access = records.access_record(
            "REST",
            ENDPOINT,
            header_fields=[("rid", "r-1")],
            operation="get_event",
            request={"params": {}},
            response={"status": 200},
        )

        assert list(access) == [
            "transport",
            "rid",
            "operation",
            "endpoint",
            "request",
            "response",
        ]

    def test_omits_every_part_left_as_none(self):
        assert records.access_record("gRPC", "/pkg.Service/Method") == {
            "transport": "gRPC",
            "endpoint": "/pkg.Service/Method",
        }


class TestResponseObject:
    def test_status_only(self):
        assert records.response_object(404) == {"status": 404}

    def test_empty_detail_is_omitted(self):
        assert records.response_object(200, {}) == {"status": 200}

    def test_detail_is_kept(self):
        assert records.response_object(16, {"code": "UNAUTHENTICATED"}) == {
            "status": 16,
            "detail": {"code": "UNAUTHENTICATED"},
        }

    def test_final_comes_first(self):
        assert list(records.response_object(0, {"code": "OK"}, final=True)) == [
            "final",
            "status",
            "detail",
        ]


class TestOpeningRequest:
    def test_is_index_zero_with_params(self):
        assert records.opening_request({"topic": "t"}) == {
            "index": 0,
            "params": {"topic": "t"},
        }


class TestCombinedRequest:
    def test_is_params_only(self):
        assert records.combined_request({"eid": "e"}) == {"params": {"eid": "e"}}


class TestIndexedRequest:
    def test_is_index_then_params(self):
        assert list(records.indexed_request(1, {"kind": "k"}).items()) == [
            ("index", 1),
            ("params", {"kind": "k"}),
        ]


class TestCombinedRequests:
    def test_indexed_items_carry_their_position(self):
        assert records.combined_requests([{"k": "a"}, {"k": "b"}], indexed=True) == [
            {"index": 0, "params": {"k": "a"}},
            {"index": 1, "params": {"k": "b"}},
        ]

    def test_unindexed_items_are_params_only(self):
        assert records.combined_requests([{"k": "a"}], indexed=False) == [
            {"params": {"k": "a"}}
        ]


class TestWriteRecords:
    def test_writes_every_line_in_one_write_then_flushes_once(self, mock_stdout):
        stdout = mock_stdout()
        accesses = [AWKWARD_ACCESS, {"transport": "gRPC"}, {"transport": "REST"}]

        records.write_records(accesses)

        text = "".join(
            json.dumps({"type": "access", "access": access}) + "\n"
            for access in accesses
        )
        assert stdout.mock_calls == [call.write(text), call.flush()]

    def test_line_is_ascii_json_with_the_default_separators(self, mock_stdout):
        # The writer's settings, which written_length shares, as literal text:
        # non-ASCII escaped, ", " and ": " separators, str() for other values.
        stdout = mock_stdout()

        records.write_records([{"note": "café", "value": _NotJson()}])

        stdout.write.assert_called_once_with(
            '{"type": "access", "access": {"note": "caf\\u00e9", '
            '"value": "not-json"}}\n'
        )

    def test_each_line_holds_exactly_one_newline_at_its_end(self, mock_stdout):
        stdout = mock_stdout()

        records.write_records([AWKWARD_ACCESS, AWKWARD_ACCESS, AWKWARD_ACCESS])

        (text,) = stdout.write.call_args.args
        assert (text.count("\n"), text.endswith("\n")) == (3, True)

    def test_unserializable_record_writes_none_of_them(self, mock_stdout):
        stdout = mock_stdout()

        records.write_records([AWKWARD_ACCESS, _circular(), AWKWARD_ACCESS])

        assert stdout.mock_calls == []

    def test_unserializable_record_is_logged_by_class(
        self, mock_stdout, caplog, real_get_logger
    ):
        mock_stdout()

        with caplog.at_level(logging.WARNING):
            records.write_records([AWKWARD_ACCESS, _circular()])

        assert [record.getMessage() for record in caplog.records] == [
            "Could not write an access record: ValueError"
        ]


def _circular():
    """Return an access object that refers to itself, which JSON cannot hold."""
    access = {"transport": "REST"}
    access["self"] = access
    return access


class TestWrittenLength:
    @pytest.mark.parametrize(
        "value, length",
        [
            ("", 0),
            ("abc", 3),
            ("é", 6),
            ("\U0001f600", 12),
            ("\n", 2),
            ('"', 2),
            ("a\x01", 7),
        ],
        ids=["empty", "ascii", "non-ascii", "astral", "newline", "quote", "control"],
    )
    def test_counts_every_escape_in_full(self, value, length):
        assert records.written_length(value) == length

    @pytest.mark.parametrize("value", ["abc", "café", "a\nb", "\U0001f600"])
    def test_is_the_length_the_value_takes_in_a_written_record(
        self, access_records, value
    ):
        records.write_record({"value": value})

        written = access_records.text().split('"value": "', 1)[1].rsplit('"}}', 1)[0]
        assert records.written_length(value) == len(written)

    @pytest.mark.parametrize(
        "value, type_name",
        [(1024, "int"), (b"abc", "bytes"), (None, "NoneType")],
        ids=["int", "bytes", "none"],
    )
    def test_anything_but_a_str_is_refused(self, value, type_name):
        with pytest.raises(TypeError) as error:
            records.written_length(value)

        assert str(error.value) == f"written_length measures a str, not {type_name}"


class TestWriteRecord:
    def test_writes_one_line_in_one_write_then_flushes(self, mock_stdout):
        stdout = mock_stdout()

        records.write_record(AWKWARD_ACCESS)

        line = json.dumps({"type": "access", "access": AWKWARD_ACCESS}) + "\n"
        assert stdout.mock_calls == [call.write(line), call.flush()]

    def test_line_holds_exactly_one_newline_at_its_end(self, mock_stdout):
        stdout = mock_stdout()

        records.write_record(AWKWARD_ACCESS)

        (line,) = stdout.write.call_args.args
        assert (line.count("\n"), line.endswith("\n")) == (1, True)

    def test_envelope_carries_the_access_object(self, access_records):
        records.write_record(AWKWARD_ACCESS)

        assert json.loads(access_records.text()) == {
            "type": "access",
            "access": AWKWARD_ACCESS,
        }

    def test_is_written_while_every_log_level_is_disabled(
        self, access_records, logging_disabled
    ):
        records.write_record(AWKWARD_ACCESS)

        assert access_records.records() == [AWKWARD_ACCESS]

    def test_value_that_is_not_json_is_written_as_its_str(self, access_records):
        records.write_record({"transport": "REST", "value": _NotJson()})

        assert access_records.record()["value"] == "not-json"

    def test_failing_write_does_not_raise(self, mock_stdout):
        mock_stdout().write.side_effect = OSError("pipe closed")

        records.write_record(AWKWARD_ACCESS)

    def test_failing_write_logs_the_exception_class_only(
        self, mock_stdout, caplog, real_get_logger
    ):
        mock_stdout().write.side_effect = OSError("pipe closed")

        with caplog.at_level(logging.WARNING):
            records.write_record(AWKWARD_ACCESS)

        assert [record.getMessage() for record in caplog.records] == [
            "Could not write an access record: OSError"
        ]
