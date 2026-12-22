# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
from unittest.mock import MagicMock

import grpc
import pytest
from grpc import StatusCode

from notification_common.access_log import AccessLogHooks
from notification_common.interceptors import access_log_call, access_log_interceptor
from notification_common.interceptors.access_log_interceptor import (
    AccessLogHandlerInterceptor,
)
from tests.interceptors.access_log_interceptor.conftest import (
    ABORT_MESSAGE,
    DECODE_UNARY,
    REQUEST_BYTES,
    SERVER_STREAM,
    UNARY,
    _call_details,
    _publish_event,
)

# Tracing and metrics stay out, so only the access log is under test.
pytestmark = pytest.mark.usefixtures("plain_interceptors")


@pytest.mark.asyncio
class TestAccessLogHandlerInterceptor:
    class TestInterceptService:
        async def test_without_call_state_returns_the_handler_unwrapped(self, mocker):
            handler = grpc.unary_unary_rpc_method_handler(_publish_event)

            result = await AccessLogHandlerInterceptor().intercept_service(
                mocker.AsyncMock(return_value=handler), _call_details(UNARY)
            )

            assert result is handler


class TestGrpcCall:
    class TestOpen:
        def test_writes_the_opening_record_once(self, access_records):
            call = access_log_interceptor._GrpcCall(
                _call_details(SERVER_STREAM), AccessLogHooks()
            )

            call.open(REQUEST_BYTES)
            call.open(REQUEST_BYTES)

            assert len(access_records.lines()) == 1

    class TestWriteUndecodable:
        @pytest.fixture
        def call(self):
            return access_log_interceptor._GrpcCall(
                _call_details(DECODE_UNARY), AccessLogHooks()
            )

        def test_writes_the_record_once(self, call, access_records):
            call.write_undecodable("DecodeError")
            call.write_undecodable("DecodeError")

            assert len(access_records.lines()) == 1

        def test_is_the_call_terminal_record(self, call, access_records):
            call.write_undecodable("DecodeError")
            call.finish(StatusCode.OK, MagicMock(), streaming=False)

            assert len(access_records.lines()) == 1


class TestStatusOnReturn:
    def test_unreadable_status_is_ok(self):
        context = MagicMock()
        context.code.side_effect = RuntimeError

        assert access_log_interceptor._status_on_return(context) is StatusCode.OK

    def test_status_never_set_is_ok(self):
        context = MagicMock()
        context.code.return_value = None

        assert access_log_interceptor._status_on_return(context) is StatusCode.OK


class TestDetails:
    def test_bytes_are_decoded(self):
        context = MagicMock()
        context.details.return_value = ABORT_MESSAGE.encode()

        assert access_log_call._details(context) == ABORT_MESSAGE

    def test_unreadable_details_are_none(self):
        context = MagicMock()
        context.details.side_effect = RuntimeError

        assert access_log_call._details(context) is None

    def test_details_never_set_are_none(self):
        context = MagicMock()
        context.details.return_value = None

        assert access_log_call._details(context) is None


class TestGuarded:
    def test_failure_is_logged_not_raised(self, caplog, real_get_logger):
        def fail():
            raise KeyError("a-value")

        with caplog.at_level(logging.WARNING):
            access_log_interceptor._guarded(fail)

        assert [record.getMessage() for record in caplog.records] == [
            "Access-log bookkeeping failed: KeyError"
        ]


class TestWrite:
    def test_failing_build_writes_nothing(self, access_records):
        def fail():
            raise KeyError("a-value")

        access_log_call._write(fail)

        assert access_records.lines() == []

    def test_failing_build_is_logged_by_class(self, caplog, real_get_logger):
        def fail():
            raise KeyError("a-value")

        with caplog.at_level(logging.WARNING):
            access_log_call._write(fail)

        assert [record.getMessage() for record in caplog.records] == [
            "Could not build an access record: KeyError"
        ]
