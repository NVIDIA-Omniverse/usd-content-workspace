# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
``set_response_detail`` and ``record_request_message`` from a REST handler, the
per-call context they reach the request through, and the error messages a
REST record carries.

The ``INSIDE_*`` routes run the app's ``inside.action`` in their handler, so
each test sets what the handler calls, raises or returns.
"""

import asyncio

import pytest
from fastapi import Depends, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from notification_common.access_log import (
    handler_api,
    record_request_message,
    set_response_detail,
)
from notification_common.config.common_settings import common_settings
from notification_common.errors.errors import BadRequestError
from notification_common.rest.middleware.access_log_call import _RestCall
from tests.conftest import (
    HANDLER_API_SECRET,
    RaisingMapping,
    in_fresh_context,
    setting_response_detail,
)
from tests.rest.middleware.access_log_middleware.conftest import (
    INSIDE_BATCH_PATH,
    INSIDE_FEED_PATH,
    INSIDE_PATH,
    INSIDE_SYNC_PATH,
    JSON_HEADERS,
    _batch_body,
)

#: The logger of the REST call state, which reports a misplaced call.
REST_CALL_LOGGER = "notification_common.rest.middleware.access_log_call"
#: The path of a route whose dependency runs the app's ``inside`` action.
DEPENDENCY_PATH = "/api/v1/dependency"
#: The status and body of a service's own ``HTTPException`` handler.
TEAPOT = 418


@pytest.fixture
def inside_app(access_app, batch_hooks):
    """
    An ``access_app`` with ``batch_hooks``, and a route whose dependency runs
    ``app.inside.action``.
    """
    app = access_app(batch_hooks)

    def _dependency():
        app.inside.run()

    @app.get(DEPENDENCY_PATH)
    def get_dependency(_=Depends(_dependency)):
        return {}

    return app


@pytest.fixture
def run_inside(inside_app, access_records):
    """
    Return a callable: one request whose handler runs ``action``.

    It takes the action, the path (``INSIDE_PATH`` by default) and, for
    ``INSIDE_BATCH_PATH``, the number of batch events; it returns every record
    written.
    """
    client = TestClient(inside_app, raise_server_exceptions=False, headers=JSON_HEADERS)

    def _run(action, path=INSIDE_PATH, events=None):
        inside_app.inside.action = action
        if events is None:
            client.get(path)
        else:
            client.post(path, content=_batch_body(events))
        return access_records.records()

    return _run


def _responses(records):
    """Return each record's ``response``."""
    return [record["response"] for record in records]


def _raising(exception):
    """An action that raises ``exception``."""

    def _raise():
        raise exception

    return _raise


class TestSetResponseDetail:
    def test_item_gets_its_own_detail(self, run_inside):
        records = run_inside(
            setting_response_detail([{"n": 0}, {"n": 1}]), INSIDE_BATCH_PATH, events=2
        )

        assert _responses(records) == [
            {"status": 200, "detail": {"n": 0}},
            {"status": 200, "detail": {"n": 1}},
        ]

    def test_service_code_is_kept_as_rest_has_no_library_keys(self, run_inside):
        records = run_inside(setting_response_detail({"code": "MINE"}))

        assert _responses(records) == [{"status": 200, "detail": {"code": "MINE"}}]

    def test_shorter_sequence_leaves_the_rest_without_detail(
        self, run_inside, handler_api_warnings
    ):
        records = run_inside(
            setting_response_detail([{"n": 0}]), INSIDE_BATCH_PATH, events=2
        )

        assert (_responses(records), handler_api_warnings(REST_CALL_LOGGER)) == (
            [{"status": 200, "detail": {"n": 0}}, {"status": 200}],
            [],
        )

    def test_longer_sequence_drops_the_extra_elements(
        self, run_inside, handler_api_warnings
    ):
        records = run_inside(
            setting_response_detail([{"n": n} for n in range(4)]),
            INSIDE_BATCH_PATH,
            events=2,
        )

        assert (_responses(records), handler_api_warnings(REST_CALL_LOGGER)) == (
            [{"status": 200, "detail": {"n": 0}}, {"status": 200, "detail": {"n": 1}}],
            [],
        )

    def test_mapping_goes_on_every_item(self, run_inside):
        records = run_inside(
            setting_response_detail({"x": 1}), INSIDE_BATCH_PATH, events=2
        )

        assert _responses(records) == [{"status": 200, "detail": {"x": 1}}] * 2

    @pytest.mark.parametrize(
        "path",
        [INSIDE_PATH, INSIDE_SYNC_PATH, DEPENDENCY_PATH],
        ids=["async", "sync", "dependency"],
    )
    def test_mapping_goes_on_a_single_record(self, run_inside, path):
        records = run_inside(setting_response_detail({"x": 1}), path)

        assert _responses(records) == [{"status": 200, "detail": {"x": 1}}]

    def test_non_empty_sequence_on_a_single_record_is_ignored_with_a_warning(
        self, run_inside, handler_api_warnings
    ):
        records = run_inside(setting_response_detail([{"x": HANDLER_API_SECRET}]))

        assert (_responses(records), handler_api_warnings(REST_CALL_LOGGER)) == (
            [{"status": 200}],
            [
                "set_response_detail for operation 'get_inside' got a sequence, "
                "but the call did not unwind into item records; ignoring it"
            ],
        )

    @pytest.mark.parametrize("empty", [[], ()], ids=["list", "tuple"])
    @pytest.mark.parametrize(
        "path, events",
        [(INSIDE_BATCH_PATH, 0), (INSIDE_PATH, None)],
        ids=["empty-batch", "single-record"],
    )
    def test_empty_sequence_is_no_detail_and_no_warning(
        self, run_inside, handler_api_warnings, path, events, empty
    ):
        # An empty batch never unwinds: its extractor's empty sequence writes
        # one record of empty params without an index.
        records = run_inside(setting_response_detail(empty), path, events=events)

        assert (
            [(record["request"], record["response"]) for record in records],
            handler_api_warnings(REST_CALL_LOGGER),
        ) == ([({"params": {}}, {"status": 200})], [])

    @pytest.mark.parametrize(
        "status, response",
        [(399, {"status": 399, "detail": {"x": 1}}), (400, {"status": 400})],
        ids=["399", "400"],
    )
    def test_detail_applies_below_400_only(self, run_inside, status, response):
        def _set_and_answer():
            set_response_detail({"x": 1})
            return JSONResponse({}, status_code=status)

        assert _responses(run_inside(_set_and_answer)) == [response]

    def test_sequence_on_a_failed_single_record_call_warns_nothing(
        self, run_inside, handler_api_warnings
    ):
        # On a failed request the detail is never considered, so a non-empty
        # sequence on a request that did not unwind is not reported either; on
        # success it is
        # (test_non_empty_sequence_on_a_single_record_is_ignored_with_a_warning).
        def _set_and_fail():
            set_response_detail([{"x": HANDLER_API_SECRET}])
            raise BadRequestError("bad input")

        records = run_inside(_set_and_fail)

        assert (_responses(records), handler_api_warnings(REST_CALL_LOGGER)) == (
            [{"status": 400, "detail": {"message": "bad input"}}],
            [],
        )

    def test_error_keeps_the_error_response_on_every_item(self, run_inside):
        def _set_and_fail():
            set_response_detail([{"x": 1}, {"x": 2}])
            raise BadRequestError("bad input")

        records = run_inside(_set_and_fail, INSIDE_BATCH_PATH, events=2)

        assert (
            _responses(records)
            == [{"status": 400, "detail": {"message": "bad input"}}] * 2
        )

    def test_last_call_wins(self, run_inside):
        def _twice():
            set_response_detail({"x": 1})
            set_response_detail({"y": 2})

        assert _responses(run_inside(_twice)) == [{"status": 200, "detail": {"y": 2}}]

    def test_later_mutation_has_no_effect(self, run_inside):
        detail = {"x": 1}

        def _set_then_mutate():
            set_response_detail(detail)
            detail["x"] = 2

        assert _responses(run_inside(_set_then_mutate)) == [
            {"status": 200, "detail": {"x": 1}}
        ]

    @pytest.mark.parametrize(
        "detail, refused",
        [
            ({1: HANDLER_API_SECRET}, "a mapping with a int key, not str"),
            (HANDLER_API_SECRET, "str, not a mapping or a sequence of mappings"),
            ([HANDLER_API_SECRET], "a sequence holding str, not only mappings"),
        ],
        ids=["non-str-key", "str", "non-mapping-item"],
    )
    def test_invalid_detail_is_refused_with_one_warning(
        self, run_inside, handler_api_warnings, detail, refused
    ):
        records = run_inside(setting_response_detail(detail))

        (warning,) = handler_api_warnings(REST_CALL_LOGGER)
        assert (
            _responses(records),
            f"for operation 'get_inside' got {refused}" in warning,
            HANDLER_API_SECRET in warning,
        ) == ([{"status": 200}], True, False)

    def test_failure_is_logged_by_class_not_raised(
        self, run_inside, handler_api_warnings
    ):
        records = run_inside(
            setting_response_detail(RaisingMapping(HANDLER_API_SECRET))
        )

        assert (_responses(records), handler_api_warnings(REST_CALL_LOGGER)) == (
            [{"status": 200}],
            ["Could not set the access-log response detail: RuntimeError"],
        )

    def test_event_stream_ignores_it(self, run_inside, handler_api_warnings):
        records = run_inside(setting_response_detail({"x": 1}), INSIDE_FEED_PATH)

        assert (
            _responses(records[1:]),
            handler_api_warnings(REST_CALL_LOGGER),
        ) == ([{"final": True, "status": 200}], [])

    def test_event_stream_still_refuses_an_invalid_argument(
        self, run_inside, handler_api_warnings
    ):
        # Whether a REST response is a stream is known only when its records
        # are written, so the argument is validated first; gRPC knows earlier
        # and stays silent (the gRPC stream tests).
        run_inside(setting_response_detail({1: HANDLER_API_SECRET}), INSIDE_FEED_PATH)

        (warning,) = handler_api_warnings(REST_CALL_LOGGER)
        assert (
            "for operation 'get_inside_feed' got a mapping with a int key" in warning,
            HANDLER_API_SECRET in warning,
        ) == (True, False)

    def test_dropped_request_ignores_it_silently(
        self, run_inside, operation_filter, handler_api_warnings
    ):
        operation_filter(exclude=["get_inside"])

        assert (
            run_inside(setting_response_detail({1: HANDLER_API_SECRET})),
            handler_api_warnings(REST_CALL_LOGGER),
        ) == ([], [])

    def test_access_logs_off_ignore_it_silently(
        self, run_inside, handler_api_warnings, mocker
    ):
        mocker.patch.object(common_settings, "access_log_enabled", False)

        assert (
            run_inside(setting_response_detail({1: HANDLER_API_SECRET})),
            handler_api_warnings(REST_CALL_LOGGER),
        ) == ([], [])

    def test_outside_a_call_does_nothing(self, access_records, handler_api_warnings):
        set_response_detail({1: HANDLER_API_SECRET})

        assert (access_records.lines(), handler_api_warnings(REST_CALL_LOGGER)) == (
            [],
            [],
        )

    @pytest.mark.asyncio
    async def test_after_the_records_are_written_is_ignored_silently(
        self, inside_app, make_asgi, access_records, handler_api_warnings
    ):
        late = asyncio.Event()
        tasks = []

        async def _set_late():
            await late.wait()
            set_response_detail({1: HANDLER_API_SECRET})

        inside_app.inside.action = lambda: tasks.append(
            asyncio.ensure_future(_set_late())
        )
        await make_asgi(inside_app).start(INSIDE_PATH)

        late.set()
        await tasks[0]

        assert (
            _responses(access_records.records()),
            handler_api_warnings(REST_CALL_LOGGER),
        ) == (
            [{"status": 200}],
            [],
        )

    def test_from_a_task_the_handler_created(self, run_inside):
        async def _set_async():
            set_response_detail({"x": 1})

        records = run_inside(lambda: asyncio.ensure_future(_set_async()))

        assert _responses(records) == [{"status": 200, "detail": {"x": 1}}]


class TestRecordRequestMessage:
    def test_rest_request_warns_and_writes_no_record(
        self, run_inside, handler_api_warnings
    ):
        records = run_inside(
            lambda: record_request_message({"value": HANDLER_API_SECRET})
        )

        assert (len(records), handler_api_warnings(REST_CALL_LOGGER)) == (
            1,
            [
                "record_request_message for operation 'get_inside' was called in a "
                "call that is not a client- or bidirectional-streaming gRPC call; "
                "writing no record"
            ],
        )


class TestRecordErrorMessage:
    """
    The ``response.detail.message`` the error-handling middleware records,
    through ``record_error_message``, for a request whose handler raised.
    """

    def test_domain_error_records_its_client_message(self, run_inside):
        records = run_inside(_raising(BadRequestError("bad input")))

        assert _responses(records) == [
            {"status": 400, "detail": {"message": "bad input"}}
        ]

    def test_non_domain_value_error_records_its_class_not_its_text(
        self, run_inside, access_records
    ):
        records = run_inside(_raising(ValueError(HANDLER_API_SECRET)))

        assert (_responses(records), HANDLER_API_SECRET in access_records.text()) == (
            [{"status": 400, "detail": {"message": "ValueError"}}],
            False,
        )

    def test_non_domain_500_records_internal_server_error(
        self, run_inside, access_records
    ):
        records = run_inside(_raising(RuntimeError(HANDLER_API_SECRET)))

        assert (_responses(records), HANDLER_API_SECRET in access_records.text()) == (
            [{"status": 500, "detail": {"message": "Internal Server Error"}}],
            False,
        )

    def test_success_has_no_message(self, run_inside):
        assert _responses(run_inside(None)) == [{"status": 200}]

    def test_unknown_route_404_has_no_message(self, inside_app, access_records):
        TestClient(inside_app).get("/api/v1/nothing/here")

        assert _responses(access_records.records()) == [{"status": 404}]


class TestRecordHttpExceptionMessage:
    """
    The wrapper ``NotificationRestServer`` installs over FastAPI's default
    ``HTTPException`` handler, which records a ``str`` detail as the message.
    """

    @pytest.mark.parametrize(
        "path", [INSIDE_PATH, DEPENDENCY_PATH], ids=["handler", "dependency"]
    )
    def test_http_exception_str_detail_is_recorded(self, run_inside, path):
        records = run_inside(_raising(HTTPException(409, "conflict")), path)

        assert _responses(records) == [
            {"status": 409, "detail": {"message": "conflict"}}
        ]

    @pytest.mark.parametrize(
        "detail", [{"reason": HANDLER_API_SECRET}, ""], ids=["mapping", "empty"]
    )
    def test_http_exception_other_detail_is_not_recorded(self, run_inside, detail):
        records = run_inside(_raising(HTTPException(409, detail)))

        assert _responses(records) == [{"status": 409}]

    def test_http_exception_response_is_unchanged(self, inside_app):
        inside_app.inside.action = _raising(HTTPException(409, "conflict"))

        response = TestClient(inside_app).get(INSIDE_PATH)

        assert (response.status_code, response.json()) == (
            409,
            {"detail": "conflict"},
        )

    def test_service_http_exception_handler_is_kept(self, inside_app, access_records):
        async def _teapot(_request, _exc):
            return JSONResponse({"teapot": True}, status_code=TEAPOT)

        inside_app.add_exception_handler(StarletteHTTPException, _teapot)
        inside_app.inside.action = _raising(HTTPException(409, "conflict"))

        response = TestClient(inside_app).get(INSIDE_PATH)

        assert (response.json(), _responses(access_records.records())) == (
            {"teapot": True},
            [{"status": TEAPOT}],
        )


class TestAccessLogMiddleware:
    class TestCall:
        class TestCurrentCall:
            """What ``handler_api`` sees as the current call, in and after a request."""

            @pytest.fixture
            def from_stale_context(self, inside_app, make_asgi, mocker):
                """
                Return an async callable: one request, from a context that
                already holds a call.

                The stale call stands in for a value the request inherited. The
                request runs in the task that set it, as uvicorn runs it; the
                callable returns what the handler saw as the current call and
                what the task holds once the request has ended.
                """

                async def _request():
                    seen = []
                    inside_app.inside.action = lambda: seen.append(
                        handler_api._current_call.get()
                    )
                    harness = make_asgi(inside_app)

                    async def _run():
                        handler_api.set_current_call(mocker.sentinel.stale_call)
                        await harness.app(
                            harness.scope(INSIDE_PATH), harness.receive, harness.send
                        )

                    context = await in_fresh_context(_run())
                    return seen, context[handler_api._current_call]

                return _request

            def test_handler_sees_its_request_state(self, run_inside):
                seen = []

                run_inside(lambda: seen.append(handler_api._current_call.get()))

                (call,) = seen
                assert (type(call), call.operation) == (_RestCall, "get_inside")

            def test_sync_handler_sees_it_in_its_worker_thread(self, run_inside):
                seen = []

                run_inside(
                    lambda: seen.append(handler_api._current_call.get()),
                    INSIDE_SYNC_PATH,
                )

                assert type(seen[0]) is _RestCall

            @pytest.mark.asyncio
            async def test_dropped_request_sees_none(
                self, from_stale_context, operation_filter
            ):
                operation_filter(exclude=["get_inside"])

                seen, _ = await from_stale_context()

                assert seen == [None]

            @pytest.mark.asyncio
            @pytest.mark.parametrize(
                "lists", [{}, {"exclude": ["get_inside"]}], ids=["logged", "dropped"]
            )
            async def test_inherited_call_is_restored_when_the_request_ends(
                self, from_stale_context, operation_filter, mocker, lists
            ):
                operation_filter(**lists)

                _, after = await from_stale_context()

                assert after is mocker.sentinel.stale_call
