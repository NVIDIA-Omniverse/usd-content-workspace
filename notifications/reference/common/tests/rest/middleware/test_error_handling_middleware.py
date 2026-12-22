# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from notification_common.errors.error_details import ErrorDetails
from notification_common.rest.middleware import (
    error_handling_middleware as error_handling_middleware_module,
)

#: The text of a route's exception: the client receives it, telemetry must not.
SENTINEL = "-".join(["LEAKED", "ROUTE", "TEXT"])
FAILING_PATH = "/failing"
MIDDLEWARE_LOGGER = error_handling_middleware_module.__name__


def _raise_sentinel():
    raise ValueError(SENTINEL)


@pytest_asyncio.fixture
async def mock_request():
    mock = MagicMock(spec=Request)
    mock.method = "GET"
    mock.url = MagicMock()
    mock.url.path = "/test/path"
    # A real Request always has its ASGI scope, which the message is recorded on.
    mock.scope = {"type": "http"}
    return mock


@pytest_asyncio.fixture
async def mock_call_next():
    mock = AsyncMock()
    mock.return_value = JSONResponse(content={"message": "Success"}, status_code=200)
    return mock


@pytest.mark.asyncio
class TestErrorHandlingMiddleware:

    async def test_request_passes_through_if_no_exception(
        self, mock_request, mock_call_next
    ):
        response = await error_handling_middleware_module.error_handling_middleware(
            mock_request, mock_call_next
        )

        mock_call_next.assert_called_once_with(mock_request)
        assert response.status_code == 200

        body_content = json.loads(response.body)
        assert body_content == {"message": "Success"}

    async def test_http_exception_is_reraised(self, mock_request, mock_call_next):
        custom_exception = HTTPException(status_code=418, detail="I'm a teapot")
        mock_call_next.side_effect = custom_exception

        with pytest.raises(HTTPException) as exc_info:
            await error_handling_middleware_module.error_handling_middleware(
                mock_request, mock_call_next
            )

        assert exc_info.value == custom_exception

    async def test_json_response_message_contents_for_exception(
        self,
        mock_request,
        mock_call_next,
        mocker,
    ):
        test_exception = Exception("Something unexpected happened")
        mock_call_next.side_effect = test_exception

        mocked_error_detail = ErrorDetails(ValueError("Mocked Internal Error"))

        mock_get_detail = mocker.patch.object(
            error_handling_middleware_module,
            "ErrorDetails",
            return_value=mocked_error_detail,
        )

        response = await error_handling_middleware_module.error_handling_middleware(
            mock_request, mock_call_next
        )

        mock_get_detail.assert_called_once_with(test_exception)

        assert response.status_code == mocked_error_detail.status_code

        body_content = json.loads(response.body)
        assert body_content == {"detail": mocked_error_detail.message}

    async def test_records_the_telemetry_message_for_the_access_log(
        self, mock_request, mock_call_next, mocker
    ):
        mock_call_next.side_effect = ValueError(SENTINEL)
        recorded = mocker.patch.object(
            error_handling_middleware_module, "record_error_message"
        )

        await error_handling_middleware_module.error_handling_middleware(
            mock_request, mock_call_next
        )

        # The telemetry copy names the class of a non-domain ValueError; the
        # client message would quote its text.
        recorded.assert_called_once_with(mock_request.scope, "ValueError")

    class TestWhenARouteRaises:
        """A ``create_app`` route raises: the response and the ERROR record."""

        @pytest.fixture
        def client(self, make_rest_app):
            app = make_rest_app()

            @app.get(FAILING_PATH)
            def failing():
                _raise_sentinel()

            return TestClient(app)

        @pytest.fixture
        def error_record(self, client, debug_logs):
            """Request the failing route, and return the middleware's record."""

            def _request():
                client.get(FAILING_PATH)
                (record,) = [
                    r
                    for r in debug_logs.records
                    if r.name == MIDDLEWARE_LOGGER and r.levelno == logging.ERROR
                ]
                return record

            return _request

        def test_client_receives_the_exception_text(self, client):
            response = client.get(FAILING_PATH)

            assert (response.status_code, response.json()) == (
                400,
                {"detail": SENTINEL},
            )

        def test_error_record_names_method_path_and_class(self, error_record):
            assert error_record().getMessage() == (
                f"Exception while handling the request GET {FAILING_PATH}: ValueError"
            )

        def test_error_record_carries_no_exc_info(self, error_record):
            assert error_record().exc_info is None

        def test_error_record_traceback_holds_the_frames(self, error_record):
            assert _raise_sentinel.__name__ in error_record().exc_text

        def test_no_record_carries_the_exception_text(self, client, debug_logs):
            client.get(FAILING_PATH)

            assert SENTINEL not in debug_logs.text
