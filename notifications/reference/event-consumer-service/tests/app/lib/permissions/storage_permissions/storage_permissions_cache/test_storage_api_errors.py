# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
import logging
import traceback
import urllib.parse
from types import MappingProxyType
from typing import Callable, NamedTuple
from unittest.mock import AsyncMock

import aiohttp
import pytest
import pytest_asyncio
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL
from notification_common.config.common_settings import common_settings
from notification_common.errors.errors import ServerError, AuthenticationError
from notification_common.header_forwarding import (
    reset_captured_headers,
    set_captured_headers,
    use_forwarded_headers,
)
from notification_common.http_client.http_client import http_client
from opentelemetry import trace

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import storage_api
from app.lib.permissions.storage_permissions import storage_permissions_cache
from app.lib.permissions.storage_permissions.directory_contents import ListingOutcome

# noinspection PyProtectedMember
from app.lib.permissions.storage_permissions.storage_api import (
    fetch_from_storage_api,
    _build_storage_api_url,
)
from tests.fixtures.exception_text import SENTINEL_EXCEPTION_TEXT, record_text
from tests.fixtures.mock_http_response import MockHttpResponse
from tests.fixtures.storage_listing_bodies import (
    AZURE_EMPTY_LISTING_BODY,
    UNSUPPORTED_ADDRESS_BODY,
)
from tests.app.lib.permissions.storage_permissions.storage_permissions_cache.samples import (
    SENTINEL_NAME,
)

SENTINEL_PATH = f"/Users/{SENTINEL_NAME}/f.usd"

#: Text an upstream body carries; finding it means the body was kept.
SENTINEL_BODY = "sentinel-upstream-body"

#: The listing URL ``fetch_from_storage_api`` requests for ``SENTINEL_PATH``,
#: which aiohttp quotes in the text of its response errors.
SENTINEL_URL = (
    "storage-endpoint/v1beta/filefolder/list/"
    f"{urllib.parse.quote(SENTINEL_PATH, safe='')}"
)


def _sentinel_request_info() -> aiohttp.RequestInfo:
    url = URL(f"http://{SENTINEL_URL}")
    return aiohttp.RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url)


def _answer_200_that_is_not_json(response, session_get):
    # aiohttp's ContentTypeError, the error response.json() raises for a 200
    # whose content type is not JSON, quotes the request URL in its text.
    response.json = AsyncMock(
        side_effect=aiohttp.ContentTypeError(
            _sentinel_request_info(),
            (),
            message="Attempt to decode JSON with unexpected mimetype: text/html",
        )
    )


def _fail_in_transport(response, session_get):
    # A transport-level failure whose text quotes the request URL.
    session_get.side_effect = aiohttp.TooManyRedirects(_sentinel_request_info(), ())


def _answer_500_with_a_problem_detail(response, session_get):
    response.status = 500
    response.text_response = json.dumps(
        {
            "status": 500,
            "title": "Internal Server Error",
            "detail": f"listing {SENTINEL_PATH} failed: {SENTINEL_BODY}",
        }
    )


def _answer_401_with_a_body(response, session_get):
    response.status = 401
    response.text_response = f"{SENTINEL_BODY} for {SENTINEL_PATH}"


class _ErrorScenario(NamedTuple):
    arrange: Callable
    #: Text the error names in place of the upstream text: the class or the
    #: status, plus the problem title.
    marker: str
    #: The message a client is sent, which this change leaves as it was.
    user_message: str
    #: Whether the failure is retried, and so logs the retry WARNING.
    retried: bool


_SERVER_ERROR_MESSAGE = "Internal Server Error"

ERROR_SCENARIOS = [
    pytest.param(
        _ErrorScenario(
            _answer_200_that_is_not_json,
            "Storage API listing failed: ContentTypeError",
            _SERVER_ERROR_MESSAGE,
            True,
        ),
        id="200-not-json",
    ),
    pytest.param(
        _ErrorScenario(
            _fail_in_transport,
            "Storage API listing failed: TooManyRedirects",
            _SERVER_ERROR_MESSAGE,
            True,
        ),
        id="transport-error",
    ),
    pytest.param(
        _ErrorScenario(
            _answer_500_with_a_problem_detail,
            "Failed to get data from storage API: 500 (Internal Server Error)",
            _SERVER_ERROR_MESSAGE,
            True,
        ),
        id="500-problem-detail",
    ),
    pytest.param(
        _ErrorScenario(
            _answer_401_with_a_body,
            "HTTP 401",
            "Authentication failed for storage API. "
            "Ensure JWT is valid and not expired.",
            False,
        ),
        id="401-body",
    ),
]

RETRIED_SCENARIOS = [p for p in ERROR_SCENARIOS if p.values[0].retried]

#: A retried failure that raises a ServerError naming the status and title.
_RETRIED_500 = next(p for p in ERROR_SCENARIOS if p.id == "500-problem-detail")


def _carries_a_sentinel(text: str) -> bool:
    return SENTINEL_NAME in text or SENTINEL_BODY in text


@pytest.mark.asyncio
class TestFetchFromStorageApiErrorText:
    """
    A failed listing's error, its traceback and its retry WARNING carry the
    exception class or the HTTP status (plus a problem title), never the
    request URL, an upstream exception's text, a problem detail or a body:
    the URL holds the folder path, and upstream text can echo it. The client
    message is unchanged.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def manage_http_session(self, mock_api_fetch, mocker):
        mocker.patch.object(
            _settings_module, "storage_endpoint", return_value="storage-endpoint/"
        )
        mocker.patch.object(asyncio, "sleep")
        await http_client.open()

        yield

        await http_client.close()

    @pytest.fixture
    def failed_listing(self, mocker, caplog):
        """
        List ``SENTINEL_PATH`` against a storage API arranged by ``scenario``
        and return the error raised and the retry WARNING lines logged.
        """

        async def _run(scenario: _ErrorScenario):
            response = MockHttpResponse()
            future = asyncio.Future()
            future.set_result(response)
            session_get = mocker.patch.object(
                http_client.session, "get", return_value=future
            )
            scenario.arrange(response, session_get)
            with caplog.at_level(
                logging.WARNING, logger=storage_permissions_cache.logger.name
            ):
                with pytest.raises((ServerError, AuthenticationError)) as exc_info:
                    await fetch_from_storage_api(SENTINEL_PATH)
            warnings = [r for r in caplog.records if r.getMessage().startswith("Retry")]
            return exc_info.value, warnings

        return _run

    @pytest.mark.parametrize("scenario", ERROR_SCENARIOS)
    async def test_error_text_carries_no_path_or_body(self, scenario, failed_listing):
        error, _ = await failed_listing(scenario)

        assert not _carries_a_sentinel(str(error))

    @pytest.mark.parametrize("scenario", ERROR_SCENARIOS)
    async def test_error_text_names_the_class_or_status(self, scenario, failed_listing):
        error, _ = await failed_listing(scenario)

        assert str(error).endswith(f" - {scenario.marker}")

    @pytest.mark.parametrize("scenario", ERROR_SCENARIOS)
    async def test_traceback_carries_no_path_or_body(self, scenario, failed_listing):
        # A full traceback renders every exception on the chain, a superset
        # of what the log and span sinks write, so a chained upstream
        # exception would put the URL back in.
        error, _ = await failed_listing(scenario)

        assert not _carries_a_sentinel("".join(traceback.format_exception(error)))

    @pytest.mark.parametrize("scenario", ERROR_SCENARIOS)
    async def test_client_message_is_unchanged(self, scenario, failed_listing):
        error, _ = await failed_listing(scenario)

        assert error.user_message == scenario.user_message

    @pytest.mark.parametrize("scenario", RETRIED_SCENARIOS)
    async def test_retry_warning_carries_no_path_or_body(
        self, scenario, failed_listing
    ):
        _, warnings = await failed_listing(scenario)

        assert not any(_carries_a_sentinel(str(r.__dict__)) for r in warnings)

    @pytest.mark.parametrize("scenario", RETRIED_SCENARIOS)
    async def test_logs_a_retry_warning_before_each_retry(
        self, scenario, failed_listing
    ):
        # Shows the WARNING lines are captured, so the check above cannot
        # pass on an empty list: four attempts, three retries.
        _, warnings = await failed_listing(scenario)

        assert len(warnings) == 3

    @pytest.mark.parametrize("scenario", RETRIED_SCENARIOS)
    async def test_retry_warning_names_the_class_or_status(
        self, scenario, failed_listing
    ):
        _, warnings = await failed_listing(scenario)

        assert all(scenario.marker in r.getMessage() for r in warnings)

    async def test_retry_warning_names_the_retried_function(self, failed_listing):
        _, warnings = await failed_listing(_RETRIED_500.values[0])

        assert all(
            r.getMessage().startswith("Retrying fetch_from_storage_api in ")
            for r in warnings
        )

    async def test_retry_warning_renders_a_server_errors_text(self, failed_listing):
        # A ServerError's text is composed where it is raised, so the line
        # carries it whole: the client and the internal message.
        _, warnings = await failed_listing(_RETRIED_500.values[0])

        assert all(
            r.getMessage().endswith(
                " seconds after ServerError: Internal Server Error - Failed to "
                "get data from storage API: 500 (Internal Server Error)"
            )
            for r in warnings
        )

    @pytest_asyncio.fixture
    async def unexpected_failure_warnings(self, mocker, caplog):
        """
        The retry WARNINGs for a listing that fails with an exception this
        module did not compose, whose text is a sentinel.
        """
        mocker.patch.object(
            storage_api,
            "omniverse_call_headers",
            side_effect=RuntimeError(SENTINEL_EXCEPTION_TEXT),
        )
        with caplog.at_level(
            logging.WARNING, logger=storage_permissions_cache.logger.name
        ):
            with pytest.raises(RuntimeError):
                await fetch_from_storage_api(SENTINEL_PATH)
        return [r for r in caplog.records if r.getMessage().startswith("Retry")]

    async def test_retry_warning_names_an_unexpected_exceptions_class(
        self, unexpected_failure_warnings
    ):
        endings = [
            r.getMessage().endswith(" after RuntimeError")
            for r in unexpected_failure_warnings
        ]

        assert endings == [True, True, True]

    async def test_retry_warning_holds_no_unexpected_exception_text(
        self, unexpected_failure_warnings
    ):
        assert not any(
            SENTINEL_EXCEPTION_TEXT in record_text(r)
            for r in unexpected_failure_warnings
        )

    async def test_retry_warning_is_logged_at_warning(
        self, unexpected_failure_warnings
    ):
        assert {r.levelno for r in unexpected_failure_warnings} == {logging.WARNING}


#: How deep the nested bodies below go: past the JSON parser's recursion
#: limit, so parsing them raises RecursionError, not a JSON decode error.
_NESTING_DEPTH = 100_000


def _deeply_nested(problem_body: str) -> str:
    """``problem_body`` (a JSON object) with a member nested past the limit."""
    nesting = "[" * _NESTING_DEPTH + "]" * _NESTING_DEPTH
    return f'{problem_body[:-1]}, "nested": {nesting}}}'


#: A problem body with no recognised detail, nested past the parser's limit.
_DEEP_PROBLEM = _deeply_nested(
    json.dumps({"status": 500, "title": "Problem", "detail": "d"})
)


@pytest.mark.asyncio
class TestFetchFromStorageApiWithADeeplyNestedBody:
    """
    An error body nested too deeply to parse never makes the listing raise
    RecursionError: the error carries the status alone, and a 400 or 404 is
    still classified by its text, which is matched as raw text when the body
    cannot be parsed.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def manage_http_session(self, mock_api_fetch, mocker):
        mocker.patch.object(
            _settings_module, "storage_endpoint", return_value="storage-endpoint/"
        )
        mocker.patch.object(asyncio, "sleep")
        await http_client.open()

        yield

        await http_client.close()

    @pytest.fixture
    def answered(self, mocker):
        """Answer every listing with ``status`` and ``body``."""

        def _set(status: int, body: str):
            future = asyncio.Future()
            future.set_result(MockHttpResponse(status=status, text=body))
            mocker.patch.object(http_client.session, "get", return_value=future)

        return _set

    @pytest.mark.parametrize("status", [400, 500])
    async def test_an_error_names_the_status_alone(self, answered, status):
        answered(status, _DEEP_PROBLEM)

        with pytest.raises(ServerError) as exc_info:
            await fetch_from_storage_api("test-address")

        assert str(exc_info.value).endswith(
            f"Failed to get data from storage API: {status}"
        )

    async def test_a_401_names_the_status_alone(self, answered):
        answered(401, _DEEP_PROBLEM)

        with pytest.raises(AuthenticationError) as exc_info:
            await fetch_from_storage_api("test-address")

        assert str(exc_info.value).endswith(" - HTTP 401")

    async def test_a_404_is_an_unrecognized_not_found(self, answered):
        answered(404, _DEEP_PROBLEM)

        dir_contents = await fetch_from_storage_api("test-address")

        assert dir_contents.outcome is ListingOutcome.UNRECOGNIZED_NOT_FOUND

    async def test_an_empty_listing_404_is_still_recognised(self, answered):
        answered(404, _deeply_nested(AZURE_EMPTY_LISTING_BODY))

        dir_contents = await fetch_from_storage_api("test-address")

        assert dir_contents.outcome is ListingOutcome.EMPTY_LISTING

    async def test_an_unsupported_address_400_is_still_recognised(self, answered):
        answered(400, _deeply_nested(UNSUPPORTED_ADDRESS_BODY))

        dir_contents = await fetch_from_storage_api("test-address")

        assert dir_contents.outcome is ListingOutcome.UNSUPPORTED_ADDRESS


#: The header the operator lists for forwarding in these tests, and the value a
#: served request carries in it.
FORWARDED_HEADER = "x-request-id"
FORWARDED_VALUE = "request-7f3a"

#: The listing call's own credential, as the test session's auth context holds
#: it (see tests/conftest.py).
OWN_AUTHORIZATION = "Bearer test-token"


def _sent_headers(session_get) -> list[dict]:
    """The headers of every Storage API request ``session_get`` received."""
    return [call.kwargs["headers"] for call in session_get.call_args_list]


def _authorization_values(headers: dict) -> list[str]:
    return [value for name, value in headers.items() if name.lower() == "authorization"]


@pytest.mark.asyncio
class TestFetchFromStorageApiForwardedHeaders:
    """
    A Storage API listing made while a request is served carries the headers
    the operator lists for forwarding, and with tracing on the current span's
    W3C trace context; its own Authorization always wins. One made outside a
    serving context, with no span current, sends only its own Authorization,
    whether tracing is on or off.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def manage_http_session(self, mock_api_fetch, mocker, forwarded_header_names):
        mocker.patch.object(
            _settings_module, "storage_endpoint", return_value="storage-endpoint/"
        )
        mocker.patch.object(asyncio, "sleep")
        mocker.patch.object(common_settings, "tracing_enabled", False)
        forwarded_header_names(FORWARDED_HEADER)
        await http_client.open()

        yield

        await http_client.close()

    @pytest.fixture
    def session_get(self, mocker):
        """Answer every listing with a 200; return the patched ``get``."""

        def _answer(*_args, **_kwargs):
            future = asyncio.Future()
            future.set_result(MockHttpResponse())
            return future

        return mocker.patch.object(http_client.session, "get", side_effect=_answer)

    async def test_a_served_call_carries_a_listed_header(self, session_get):
        with use_forwarded_headers({"X-Request-Id": FORWARDED_VALUE}):
            await fetch_from_storage_api("test-address")

        [headers] = _sent_headers(session_get)
        assert headers[FORWARDED_HEADER] == FORWARDED_VALUE

    async def test_a_served_call_carries_no_unlisted_header(self, session_get):
        with use_forwarded_headers({"x-unlisted": "u"}):
            await fetch_from_storage_api("test-address")

        [headers] = _sent_headers(session_get)
        assert headers == {"Authorization": OWN_AUTHORIZATION}

    async def test_the_calls_own_authorization_wins(self, session_get):
        # The capture layers never capture a credential, so one is planted in
        # the serving context directly, as notification-common's own tests do,
        # in the lower case every captured name has. The call's own header is
        # spelled "Authorization", so a merge that only overwrote the same
        # spelling would send both; this pins that it is sent once, with the
        # call's own value.
        token = set_captured_headers(
            MappingProxyType(
                {FORWARDED_HEADER: "r", "authorization": "Bearer forwarded"}
            )
        )
        try:
            await fetch_from_storage_api("test-address")
        finally:
            reset_captured_headers(token)

        [headers] = _sent_headers(session_get)
        assert _authorization_values(headers) == [OWN_AUTHORIZATION]

    async def test_outside_a_serving_context_only_authorization_goes_out(
        self, session_get
    ):
        await fetch_from_storage_api("test-address")

        [headers] = _sent_headers(session_get)
        assert headers == {"Authorization": OWN_AUTHORIZATION}

    async def test_outside_a_serving_context_with_tracing_on_only_authorization_goes_out(
        self, session_get, recorded_spans
    ):
        # Tracing is on but no span is current, so there is no trace context
        # to continue.
        await fetch_from_storage_api("test-address")

        [headers] = _sent_headers(session_get)
        assert headers == {"Authorization": OWN_AUTHORIZATION}

    async def test_every_retry_carries_the_header(self, session_get, mocker):
        statuses = iter([500, 200])
        mocker.patch.object(
            storage_api,
            "_status_code",
            side_effect=lambda _: next(statuses),
        )

        with use_forwarded_headers({FORWARDED_HEADER: FORWARDED_VALUE}):
            await fetch_from_storage_api("test-address")

        assert [h[FORWARDED_HEADER] for h in _sent_headers(session_get)] == [
            FORWARDED_VALUE,
            FORWARDED_VALUE,
        ]

    async def test_a_task_created_while_serving_carries_the_header(self, session_get):
        # As the stream's own tasks are: a task created in the serving context
        # inherits its forwarded headers. (The connect-time grant check calls
        # the permission service, not the Storage API; it is pinned in
        # tests/app/lib/rabbitmq/durable_queue_consumer/test_denial_signal.py.)
        with use_forwarded_headers({FORWARDED_HEADER: FORWARDED_VALUE}):
            task = asyncio.create_task(fetch_from_storage_api("test-address"))
        await task

        [headers] = _sent_headers(session_get)
        assert headers[FORWARDED_HEADER] == FORWARDED_VALUE

    async def test_with_tracing_on_the_call_continues_the_current_trace(
        self, session_get, recorded_spans
    ):
        with trace.get_tracer("test").start_as_current_span("serving") as span:
            await fetch_from_storage_api("test-address")
        trace_id = format(span.get_span_context().trace_id, "032x")

        [headers] = _sent_headers(session_get)
        assert headers["traceparent"].split("-")[1] == trace_id

    async def test_with_tracing_off_no_trace_context_goes_out(
        self, session_get, recorded_spans, mocker
    ):
        # A recorded span is current, so only the switch keeps the trace
        # context off the call.
        mocker.patch.object(common_settings, "tracing_enabled", False)

        with trace.get_tracer("test").start_as_current_span("serving"):
            await fetch_from_storage_api("test-address")

        [headers] = _sent_headers(session_get)
        assert "traceparent" not in headers


class TestBuildStorageApiUrl:
    def test_returns_base_url_when_no_params(self):
        url = _build_storage_api_url("https://api.example.com/path", False, None)
        assert url == "https://api.example.com/path"

    def test_adds_max_page_size_when_limit_to_one_result(self):
        url = _build_storage_api_url("https://api.example.com/path", True, None)
        assert url == "https://api.example.com/path?max_page_size=1"

    def test_adds_continuation_handle_when_provided(self):
        url = _build_storage_api_url("https://api.example.com/path", False, "handle123")
        assert url == "https://api.example.com/path?continuation_handle=handle123"

    def test_adds_both_params_when_both_provided(self):
        url = _build_storage_api_url("https://api.example.com/path", True, "handle123")
        expected = (
            "https://api.example.com/path?max_page_size=1&continuation_handle=handle123"
        )
        assert url == expected

    def test_url_encodes_continuation_handle(self):
        url = _build_storage_api_url(
            "https://api.example.com/path", False, "handle/with+special=chars"
        )
        assert "continuation_handle=handle%2Fwith%2Bspecial%3Dchars" in url
