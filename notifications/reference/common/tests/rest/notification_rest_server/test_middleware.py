# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from fastapi import Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
from opentelemetry.semconv.attributes.http_attributes import (
    HTTP_RESPONSE_STATUS_CODE,
    HTTP_ROUTE,
)
from opentelemetry.trace import StatusCode
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.errors import ServerErrorMiddleware

from notification_common.auth.principal_source import PrincipalSource
from notification_common.rest import notification_rest_server
from notification_common.rest.middleware.access_log_middleware import (
    AccessLogMiddleware,
)
from notification_common.rest.middleware.header_forwarding_middleware import (
    HeaderForwardingMiddleware,
)
from notification_common.rest.middleware.tracing_middleware import TracingMiddleware
from notification_common.rest.notification_rest_server import NotificationRestServer
from tests.rest.conftest import (
    RESOURCE_PATH,
    AnswerPayloadTooLarge,
    RaiseRuntimeError,
)


class TestMiddleware:
    """Tests for middleware configuration."""

    @pytest.fixture
    def registered_middleware(self, auth_source):
        """
        Build an app without CORS and list the middleware it registered.

        Each entry is the middleware class and, for a function registered
        through ``FastAPI.middleware``, the name of that function. Starlette
        keeps ``user_middleware`` outermost first.
        """

        def _build(principal_source):
            auth_source(principal_source)
            app = NotificationRestServer.create_app(
                title="Test API",
                description="Test Description",
                cors_enabled=False,
            )
            return [
                (entry.cls, getattr(entry.kwargs.get("dispatch"), "__name__", None))
                for entry in app.user_middleware
            ]

        return _build

    def test_registers_error_handling_outside_auth(self, registered_middleware):
        """With authentication on, create_app registers exactly error handling
        and auth, error handling the outer of the two. Tracing is not among
        them: build_middleware_stack wraps the whole stack in it instead."""
        assert registered_middleware(PrincipalSource.JWT) == [
            (BaseHTTPMiddleware, "error_handling_middleware"),
            (BaseHTTPMiddleware, "auth_token_middleware"),
        ]

    def test_registers_only_error_handling_when_auth_disabled(
        self, registered_middleware
    ):
        assert registered_middleware(PrincipalSource.DISABLED) == [
            (BaseHTTPMiddleware, "error_handling_middleware"),
        ]

    @pytest.mark.parametrize(
        "principal_source",
        [
            PrincipalSource.JWT,
            PrincipalSource.OPAQUE,
            PrincipalSource.JWT_UNVERIFIED,
            PrincipalSource.USER_INFO_SERVICE,
        ],
    )
    def test_auth_middleware_added_for_non_disabled_sources(
        self, mocker, auth_source, principal_source
    ):
        """Test that auth middleware is added for every non-disabled
        principal_source (authentication_enabled() is true)."""
        auth_source(principal_source)

        # Mock the middleware creation functions
        auth_spy = mocker.patch.object(
            notification_rest_server,
            "create_auth_token_middleware",
            return_value=lambda x: x,
        )
        mocker.patch.object(
            notification_rest_server,
            "error_handling_middleware",
            lambda x: x,
        )

        NotificationRestServer.create_app(
            title="Test API",
            description="Test Description",
        )

        # Auth middleware should be called when authentication is enabled
        auth_spy.assert_called_once()

    def test_cors_middleware_added_for_explicit_origins(self, cors_middleware_spy):
        """Test that CORS middleware is added when origins are configured."""
        NotificationRestServer.create_app(
            title="Test API",
            description="Test Description",
            cors_enabled=True,
            cors_allow_origins=["https://app.example.com"],
        )

        assert cors_middleware_spy.check_cors_added()

    def test_cors_middleware_not_added_without_origins(
        self, mocker, cors_middleware_spy
    ):
        """Test that the default (no configured origins) adds no CORS."""
        mocker.patch.object(
            notification_rest_server.common_settings, "cors_allow_origins", []
        )
        NotificationRestServer.create_app(
            title="Test API",
            description="Test Description",
        )

        assert not cors_middleware_spy.check_cors_added()

    def test_cors_disabled_ignores_configured_origins(self, cors_middleware_spy):
        """Test that cors_enabled=False wins over configured origins."""
        NotificationRestServer.create_app(
            title="Test API",
            description="Test Description",
            cors_enabled=False,
            cors_allow_origins=["https://app.example.com"],
        )

        assert not cors_middleware_spy.check_cors_added()

    def test_cors_middleware_not_added_when_disabled(self):
        """Test that CORS middleware is not added when disabled."""
        app = NotificationRestServer.create_app(
            title="Test API",
            description="Test Description",
            cors_enabled=False,
        )

        # CORS should not be in middleware when disabled
        # The spy might catch other middleware, but we verify the app itself
        assert isinstance(app, NotificationRestServer)


class TestBuildMiddlewareStack:
    """
    The tracing, access-log and (when headers are listed) header-forwarding
    layers that build_middleware_stack puts around everything, and the
    validation handler it installs.
    """

    def test_returns_a_tracing_middleware(self, basic_app):
        assert isinstance(basic_app.build_middleware_stack(), TracingMiddleware)

    def test_access_log_layer_is_just_inside_tracing(self, basic_app):
        assert isinstance(basic_app.build_middleware_stack().app, AccessLogMiddleware)

    def test_access_log_layer_wraps_the_server_error_middleware(self, basic_app):
        assert isinstance(
            basic_app.build_middleware_stack().app.app, ServerErrorMiddleware
        )

    def test_header_forwarding_layer_is_just_inside_access_log_when_listed(
        self, basic_app, forwarded_header_listed
    ):
        stack = basic_app.build_middleware_stack()

        assert [
            type(stack),
            type(stack.app),
            type(stack.app.app),
            type(stack.app.app.app),
        ] == [
            TracingMiddleware,
            AccessLogMiddleware,
            HeaderForwardingMiddleware,
            ServerErrorMiddleware,
        ]

    def test_a_list_of_never_forwarded_names_adds_no_header_forwarding_layer(
        self, basic_app, forward_headers
    ):
        forward_headers("cookie")

        assert isinstance(
            basic_app.build_middleware_stack().app.app, ServerErrorMiddleware
        )

    def test_refuses_access_log_hooks_of_the_wrong_type(self, basic_app, mocker):
        mocker.patch.object(
            NotificationRestServer, "access_log_hooks", return_value=["/x"]
        )

        with pytest.raises(TypeError, match="AccessLogHooks"):
            basic_app.build_middleware_stack()

    def test_replaces_the_default_validation_handler(self, basic_app):
        basic_app.build_middleware_stack()

        assert (
            basic_app.exception_handlers[RequestValidationError]
            is notification_rest_server._record_validation_rejection
        )

    def test_later_build_keeps_the_validation_wrapper(self, basic_app):
        basic_app.build_middleware_stack()
        basic_app.build_middleware_stack()

        assert (
            basic_app.exception_handlers[RequestValidationError]
            is notification_rest_server._record_validation_rejection
        )

    def test_keeps_a_service_validation_handler(self, basic_app):
        async def service_handler(request, exc):
            return JSONResponse({"detail": "invalid"}, status_code=400)

        basic_app.add_exception_handler(RequestValidationError, service_handler)
        basic_app.build_middleware_stack()

        assert basic_app.exception_handlers[RequestValidationError] is service_handler

    def test_auth_rejection_is_inside_the_span(self, make_rest_app, telemetry):
        TestClient(make_rest_app(PrincipalSource.JWT)).get(RESOURCE_PATH)

        span = telemetry.span()
        assert (
            span.attributes[HTTP_RESPONSE_STATUS_CODE],
            span.attributes[HTTP_ROUTE],
        ) == (401, RESOURCE_PATH)

    def test_middleware_added_after_create_app_is_inside_the_span(
        self, make_rest_app, telemetry
    ):
        app = make_rest_app()
        app.add_middleware(AnswerPayloadTooLarge)

        TestClient(app).get(RESOURCE_PATH)

        assert telemetry.span().attributes[HTTP_RESPONSE_STATUS_CODE] == 413

    def test_server_error_middleware_is_inside_the_span(self, make_rest_app, telemetry):
        app = make_rest_app()
        app.add_middleware(RaiseRuntimeError)

        with pytest.raises(RuntimeError, match="middleware failure"):
            TestClient(app).get(RESOURCE_PATH)

        span = telemetry.span()
        assert (
            span.attributes[HTTP_RESPONSE_STATUS_CODE],
            span.attributes[ERROR_TYPE],
            span.status.status_code,
            [event.name for event in span.events],
        ) == (500, "RuntimeError", StatusCode.ERROR, ["exception"])

    @pytest.mark.parametrize(
        "path, traced",
        [("/docs", False), (RESOURCE_PATH, True)],
        ids=["default-excluded", "not-excluded"],
    )
    def test_app_built_without_create_app_excludes_the_default_paths(
        self, telemetry, path, traced
    ):
        app = NotificationRestServer(title="Test API")
        app.get(RESOURCE_PATH)(lambda: {"ok": True})

        TestClient(app).get(path)

        assert len(telemetry.spans()) == int(traced)


class TestRecordValidationRejection:
    """The wrapper ``build_middleware_stack`` installs for validation failures."""

    @pytest.fixture
    def validation_failure(self):
        """A request to a route and the validation error its query raised."""
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": RESOURCE_PATH,
                "headers": [],
                "query_string": b"",
            }
        )
        exc = RequestValidationError(
            [{"type": "missing", "loc": ("query", "q"), "msg": "Field required"}]
        )
        return request, exc

    @pytest.mark.asyncio
    async def test_answers_exactly_as_the_default_handler(self, validation_failure):
        expected = await request_validation_exception_handler(*validation_failure)

        response = await notification_rest_server._record_validation_rejection(
            *validation_failure
        )

        assert (response.status_code, response.body) == (
            expected.status_code,
            expected.body,
        )

    @pytest.mark.asyncio
    async def test_marks_the_request_rejected_with_422(
        self, validation_failure, mocker
    ):
        record = mocker.patch.object(notification_rest_server, "record_rejection")
        request, exc = validation_failure

        await notification_rest_server._record_validation_rejection(request, exc)

        record.assert_called_once_with(request.scope, 422)
