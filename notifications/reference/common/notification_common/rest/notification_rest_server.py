# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Base REST server implementation for notification services."""

import asyncio
import logging
from contextlib import asynccontextmanager, contextmanager
from typing import Callable, Iterator, List, Optional, Dict, Any, Sequence

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.types import ASGIApp

from notification_common import header_forwarding
from notification_common.access_log.hooks import resolve_access_log_hooks
from notification_common.config.auth_settings import auth_settings
from notification_common.config.common_settings import (
    common_settings,
    validate_cors_origins,
)
from notification_common.config.metadata import version_number
from notification_common.rest.middleware.access_log_middleware import (
    AccessLogMiddleware,
    record_error_message,
    record_rejection,
)
from notification_common.rest.middleware.auth_token_middleware import (
    create_auth_token_middleware,
)
from notification_common.rest.middleware.error_handling_middleware import (
    error_handling_middleware,
)
from notification_common.rest.middleware.header_forwarding_middleware import (
    HeaderForwardingMiddleware,
)
from notification_common.rest.middleware.tracing_middleware import (
    TracingMiddleware,
)
from notification_common.servers.server_base import ServerBase

logger = logging.getLogger(__name__)


async def _record_validation_rejection(
    request: Request, exc: RequestValidationError
) -> Response:
    """
    Answer a request-validation failure exactly as FastAPI does, and record it.

    ``build_middleware_stack`` installs this handler in place of FastAPI's
    default ``RequestValidationError`` handler, and only while that default is
    still the one registered, so a handler that a service registered itself is
    never replaced. It marks the request as rejected before its handler, through
    ``record_rejection``, so the access-log layer writes a call-level record for
    the 422 rather than a combined one, and then returns the default handler's
    response unchanged. Validation runs after routing, so this is the only
    signal that tells a validation failure from a 422 that a handler raised.
    """
    record_rejection(request.scope, 422)
    return await request_validation_exception_handler(request, exc)


async def _record_http_exception_message(
    request: Request, exc: StarletteHTTPException
) -> Response:
    """
    Answer an ``HTTPException`` exactly as FastAPI does, and record its message.

    ``build_middleware_stack`` installs this handler in place of FastAPI's
    default ``HTTPException`` handler, and only while that default is still the
    one registered, so a handler that a service registered itself is never
    replaced. When the exception's ``detail`` is a non-empty ``str``, it is
    recorded through ``record_error_message``, so the request's combined
    access record carries it as ``response.detail.message`` when its status is
    400 or more; any other ``detail`` is not recorded. The default handler's
    response is then returned unchanged. An unknown route's 404 or 405 records
    nothing, because ``record_error_message`` ignores a request that matched
    no route.
    """
    if isinstance(exc.detail, str) and exc.detail:
        record_error_message(request.scope, exc.detail)
    return await http_exception_handler(request, exc)


class ErrorResponse(BaseModel):
    """Standard error response model for API governance."""

    detail: str = Field(max_length=1024, description="Error details")


def _require_uvicorn_capture_signals(server_cls: type = uvicorn.Server) -> None:
    """
    Fail at import if uvicorn no longer exposes the seam this module overrides.

    ``_NoSignalUvicornServer`` keeps uvicorn from installing its own SIGTERM
    and SIGINT handlers by overriding ``Server.capture_signals()``. That method
    is undocumented, and the library declares no direct uvicorn bound, so a
    future uvicorn that renames it or installs handlers elsewhere would import
    cleanly and silently restore the defect this override exists to fix: the
    REST listener closing on SIGTERM before the library's drain sequence has
    run. Raising here turns that silent regression into a loud one at process
    start. The repository's own tests additionally pin the observable
    behaviour (a delivered SIGTERM must not stop the server), which is the
    check this guard cannot perform.
    """
    if "capture_signals" not in vars(server_cls):
        raise ImportError(
            "uvicorn.Server does not define capture_signals(); "
            "notification_common overrides it to keep uvicorn from installing "
            "its own SIGTERM and SIGINT handlers, which would close the REST "
            "listener before the graceful-shutdown drain runs. This uvicorn "
            "version is not supported; install a uvicorn release whose Server "
            "class defines capture_signals() (verified with 0.42.0)."
        )


_require_uvicorn_capture_signals()


class _NoSignalUvicornServer(uvicorn.Server):
    """
    A uvicorn server that installs no process signal handlers.

    Stock ``uvicorn.Server.serve()`` wraps ``_serve()`` in
    ``capture_signals()``, which calls ``signal.signal(SIGTERM,
    self.handle_exit)`` on the main thread (verified against uvicorn 0.42.0,
    ``uvicorn/server.py:322-339``). That handler runs alongside the asyncio
    handler that ``start_servers`` registers, so uvicorn used to close its
    listening socket the moment SIGTERM arrived, while the library's drain
    sequence was only just beginning. REST calls routed to the pod then failed
    for the whole drain window, even though the gRPC server kept serving.

    ``start_servers`` owns SIGINT and SIGTERM for the whole process, so this
    subclass neuters the one method that installs the handlers and inherits
    everything else -- ``serve()``, ``_serve()``, ``main_loop()`` and
    ``shutdown()`` are all unchanged. The server therefore still stops the way
    it always did, by way of ``should_exit``, but now only when the library's
    drain sequence sets the shutdown event.

    Note that this also gives up uvicorn's repeated-SIGINT force-quit escape,
    because nothing sets ``force_exit`` any more.
    """

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        """Install no signal handlers; start_servers owns the signals."""
        yield


class NotificationRestServer(ServerBase, FastAPI):
    """
    Base REST server for notification services.

    This class provides a common implementation for REST servers across
    the notification service ecosystem. It handles:
    - Uvicorn server lifecycle
    - Standard middleware setup (auth, error handling), registered by
      ``create_app``
    - CORS configuration (explicit origins only; off unless configured)
    - REST tracing and request-duration metrics, through ``TracingMiddleware``,
      which ``build_middleware_stack`` installs around the whole middleware
      stack, outside ``ServerErrorMiddleware`` and any middleware a service
      adds after ``create_app``
    - API access records, through ``AccessLogMiddleware``, which
      ``build_middleware_stack`` installs just inside ``TracingMiddleware``,
      with the hooks that the class's ``access_log_hooks()`` returns
    - Header forwarding, through ``HeaderForwardingMiddleware``, which
      ``build_middleware_stack`` installs just inside ``AccessLogMiddleware``
      when ``OMNI_EVENTS_FORWARD_HEADERS`` lists a header that may be
      forwarded (see ``notification_common.header_forwarding``)
    - Graceful shutdown
    """

    _app_instance: Optional["NotificationRestServer"] = None
    # The exact paths TracingMiddleware leaves out of REST tracing and metrics.
    # None means its defaults; create_app sets it per application.
    _tracing_excluded_paths: Optional[Sequence[str]] = None

    @classmethod
    def create_app(
        cls,
        title: str,
        description: str,
        lifespan_handler: Optional[Callable] = None,
        cors_enabled: bool = True,
        auth_excluded_paths: Optional[List[str]] = None,
        tracing_excluded_paths: Optional[List[str]] = None,
        cors_allow_origins: Optional[Sequence[str]] = None,
    ) -> "NotificationRestServer":
        """
        Create a REST server application instance.

        :param title: The API title
        :param description: The API description
        :param lifespan_handler: Optional custom lifespan context manager
        :param cors_enabled: Whether CORS may be enabled (default True). CORS
            middleware is added only when this is true AND at least one origin
            is configured.
        :param auth_excluded_paths: Custom paths to exclude from auth
        :param tracing_excluded_paths: Exact paths left out of REST tracing and
            of both REST duration histograms (http.server.request.duration
            and http.server.stream.duration). A list replaces the defaults
            (the health, docs, /openapi.json and /redoc paths); None keeps
            them. Paths are matched exactly, not by prefix.
        :param cors_allow_origins: Browser origins admitted by CORS, each
            answered with Access-Control-Allow-Credentials: true. None (the
            default) uses ``common_settings.cors_allow_origins``
            (OMNI_EVENTS_CORS_ALLOW_ORIGINS); an empty list adds no CORS
            middleware.
        :raises ServerError: if an origin is "*" or "null", which credentialed
            CORS must never admit, or is not a bare scheme://host[:port]
            origin (see validate_cors_origins).
        :return: Configured REST server instance
        """
        origins = cls._cors_origins(cors_enabled, cors_allow_origins)

        lifespan = lifespan_handler or cls._default_lifespan()

        app = cls(
            title=title,
            description=description,
            version=version_number(),
            lifespan=lifespan,
        )

        # Read by build_middleware_stack, which wraps the whole stack in
        # TracingMiddleware when Starlette builds it, on the application's
        # first ASGI call.
        app._tracing_excluded_paths = tracing_excluded_paths

        # Add middleware in the correct order. Starlette runs the last one
        # registered as the outermost, so a request passes through CORS, then
        # error handling, then auth, then the route -- all of it inside the
        # tracing, access-log and (when headers are listed) header-forwarding
        # layers that build_middleware_stack adds.

        # Only add auth middleware if authentication is enabled
        if auth_settings.authentication_enabled():
            app.middleware("http")(create_auth_token_middleware(auth_excluded_paths))

        app.middleware("http")(error_handling_middleware)

        # Add CORS middleware only for an explicit set of origins
        if origins:
            # noinspection PyTypeChecker
            app.add_middleware(
                CORSMiddleware,
                allow_origins=origins,
                allow_credentials=True,
                allow_methods=["*"],
                allow_headers=["*"],
            )

        cls._app_instance = app
        return app

    def build_middleware_stack(self) -> ASGIApp:
        """
        Build Starlette's middleware stack and wrap it in the outer layers.

        Starlette calls this once, lazily, on the application's first ASGI
        call: the lifespan startup when a server such as uvicorn (or
        ``with TestClient(app)``) runs the lifespan, or otherwise the first
        request. Once the stack is built, ``add_middleware`` raises, so every
        middleware registered by ``create_app`` or added by a service
        afterwards is already in place, and the layers added here wrap
        ``ServerErrorMiddleware``, all of that middleware, and the router.

        This is the place to add any layer that must run **outside** the rest
        of the stack. The layers, listed outermost first, are:

        - ``TracingMiddleware``, which traces every REST request and records
          its duration, with the excluded paths that ``create_app`` stored.
        - ``AccessLogMiddleware``, which writes the access records of every
          REST request, inside its span, with the hooks that the class's
          ``access_log_hooks()`` returns. It sits outside
          ``ServerErrorMiddleware``, so a request that ends in a 500 is
          recorded too.
        - ``HeaderForwardingMiddleware``, only when
          ``OMNI_EVENTS_FORWARD_HEADERS`` lists a header that may be
          forwarded, which captures each request's forwarded headers before
          the authentication middleware runs (see
          ``notification_common.header_forwarding``). Without it,
          ``AccessLogMiddleware`` wraps ``ServerErrorMiddleware`` directly.

        A new outer layer is added to this list at its position: one that must
        see each request inside its span goes inside tracing, between it and
        the Starlette stack.

        Before the Starlette stack is built, FastAPI's default
        ``RequestValidationError`` handler, when it is still the one
        registered, is replaced by a wrapper that returns the same response and
        marks the request as rejected for the access log (see
        ``_record_validation_rejection``), and FastAPI's default
        ``HTTPException`` handler, when it is still the one registered, by a
        wrapper that returns the same response and records a ``str`` detail as
        the access record's message (see ``_record_http_exception_message``).
        A handler that a service registered itself is kept.

        :return: The ASGI application that serves each request
        :raises TypeError: If ``access_log_hooks()`` returns anything other
            than an ``AccessLogHooks`` or ``None``
        """
        hooks = resolve_access_log_hooks(type(self).access_log_hooks())
        if (
            self.exception_handlers.get(RequestValidationError)
            is request_validation_exception_handler
        ):
            self.exception_handlers[RequestValidationError] = (
                _record_validation_rejection
            )
        if (
            self.exception_handlers.get(StarletteHTTPException)
            is http_exception_handler
        ):
            self.exception_handlers[StarletteHTTPException] = (
                _record_http_exception_message
            )
        stack = super().build_middleware_stack()
        if header_forwarding.forward_header_names():
            stack = HeaderForwardingMiddleware(stack)
        return TracingMiddleware(
            AccessLogMiddleware(stack, hooks=hooks),
            excluded_paths=self._tracing_excluded_paths,
        )

    @staticmethod
    def _cors_origins(
        cors_enabled: bool, cors_allow_origins: Optional[Sequence[str]]
    ) -> List[str]:
        """
        Return the origins CORS admits, or an empty list for no CORS at all.

        Credentials are always allowed, so a "*" or "null" origin would let
        pages the operator does not control make credentialed requests on a
        signed-in user's behalf; validate_cors_origins refuses them here, at
        startup, rather than serving them. The argument is checked as well as
        the setting, because it does not pass through the settings validator.
        """
        if not cors_enabled:
            return []
        if cors_allow_origins is None:
            cors_allow_origins = common_settings.cors_allow_origins
        return validate_cors_origins(cors_allow_origins)

    @classmethod
    def _default_lifespan(cls):
        """Default lifespan context manager."""

        @asynccontextmanager
        async def lifespan(_app: FastAPI):
            # Startup
            logger.info("REST server starting up...")
            yield
            # Shutdown
            logger.info("REST server shutting down with 5 second grace...")
            await asyncio.sleep(5)
            logger.info("REST server shutdown complete")

        return lifespan

    @classmethod
    def add_security_schemes(cls, openapi_schema: Dict[str, Any]) -> None:
        """
        Add the Bearer authentication security scheme to the OpenAPI schema.

        This method should be called from custom_openapi() implementations
        to add security definitions for API governance compliance.

        :param openapi_schema: The OpenAPI schema dictionary to modify
        """
        if "components" not in openapi_schema:
            openapi_schema["components"] = {}
        if "securitySchemes" not in openapi_schema["components"]:
            openapi_schema["components"]["securitySchemes"] = {}

        openapi_schema["components"]["securitySchemes"]["BearerAuth"] = {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "JWT",
            "description": (
                "Bearer token authentication using JWT. "
                "Implements security best practices from RFC8725."
            ),
        }

    @classmethod
    def get_standard_error_responses(cls) -> Dict[int, Dict[str, Any]]:
        """
        Get standard error response definitions for OpenAPI spec.

        Returns a dict of HTTP status codes to response definitions
        that include proper content schemas for API governance compliance.

        :return: Dictionary of standard error responses
        """
        return {
            401: {
                "description": (
                    "Unauthorized - The request requires valid authentication "
                    "credentials. This typically indicates a missing, invalid, "
                    "or expired authentication token."
                ),
                "content": {
                    "application/json": {"schema": ErrorResponse.model_json_schema()}
                },
            },
            403: {
                "description": (
                    "Forbidden - The authenticated user does not have permission "
                    "to access this resource or perform this operation."
                ),
                "content": {
                    "application/json": {"schema": ErrorResponse.model_json_schema()}
                },
            },
            500: {
                "description": "Server error",
                "content": {
                    "application/json": {"schema": ErrorResponse.model_json_schema()}
                },
            },
            429: {
                "description": "Too Many Requests - Rate limit exceeded",
                "content": {
                    "application/json": {"schema": ErrorResponse.model_json_schema()}
                },
            },
        }

    @classmethod
    async def start_server(cls, shutdown_event: asyncio.Event):
        """
        Start the REST server with uvicorn.

        This method is called by the start_servers infrastructure.

        The server runs until shutdown_event is set, which the graceful-shutdown
        sequence in start_servers does at the end of the drain -- not when
        SIGTERM arrives. uvicorn installs no signal handlers of its own here
        (see _NoSignalUvicornServer), so the whole shutdown ordering for both
        the gRPC and the REST server belongs to start_servers.

        :param shutdown_event: Event to signal shutdown
        """
        if not cls._app_instance:
            raise RuntimeError(
                "App instance not created. " "Call create_app() before starting server."
            )

        # Import settings here to avoid circular imports
        from notification_common.config.common_settings import common_settings

        config = uvicorn.Config(
            app=cls._app_instance,
            host="0.0.0.0",
            port=common_settings.rest_port,
            log_level=common_settings.log_level.lower(),
            log_config=None,
            # With access logs on, AccessLogMiddleware writes the access
            # records, so uvicorn's own text access line is turned off. With
            # them off, uvicorn's line stays exactly as it was.
            access_log=not common_settings.access_log_enabled,
            loop="asyncio",
        )
        server = _NoSignalUvicornServer(config)
        server_task = asyncio.create_task(server.serve())

        # Wait until the shutdown is triggered
        await shutdown_event.wait()

        server.should_exit = True
        await server_task
