# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""FastAPI application for the Event Aggregation service."""

from fastapi.openapi.utils import get_openapi
from notification_common.access_log import AccessLogHooks
from notification_common.rest.notification_rest_server import NotificationRestServer

from app.config.app_metadata import api_path_prefix, api_version
from app.config.settings import settings
from app.lib.observability.access_log_hooks import ACCESS_LOG_HOOKS
from app.rest.middleware.body_size_limit import BodySizeLimitMiddleware
from app.rest.routes import router

# Custom ValidationError schema for API governance compliance
VALIDATION_ERROR_SCHEMA = {
    "ValidationError": {
        "properties": {
            "loc": {
                "items": {
                    "anyOf": [
                        {"type": "string", "maxLength": 256},
                        {
                            "type": "integer",
                            "format": "int32",
                            "minimum": 0,
                            "maximum": 2147483647,
                        },
                    ]
                },
                "type": "array",
                "maxItems": 100,
                "title": "Location",
            },
            "msg": {"type": "string", "maxLength": 1024, "title": "Message"},
            "type": {"type": "string", "maxLength": 256, "title": "Error Type"},
        },
        "type": "object",
        "required": ["loc", "msg", "type"],
        "title": "ValidationError",
    },
    "HTTPValidationError": {
        "properties": {
            "detail": {
                "items": {"$ref": "#/components/schemas/ValidationError"},
                "type": "array",
                "maxItems": 100,
                "title": "Detail",
            }
        },
        "type": "object",
        "title": "HTTPValidationError",
    },
}


class RestServer(NotificationRestServer):
    """REST server for the Event Aggregation service."""

    @classmethod
    def access_log_hooks(cls) -> AccessLogHooks:
        # The same object the gRPC server returns, so both transports name and
        # extract alike (see access_log_hooks).
        return ACCESS_LOG_HOOKS


# Create and configure the REST server
rest_server = RestServer.create_app(
    title="Event Publishing API",
    description="""
    REST API for publishing events to the notification service.

    Use this API to publish individual events or batch publish multiple events.
    Events are routed to consumers based on their filter subscriptions.
    """,
    # CORS admits only these explicit origins (OMNI_EVENTS_CORS_ALLOW_ORIGINS);
    # empty, the default, adds no CORS middleware, and "*" fails at startup.
    cors_allow_origins=settings.cors_allow_origins,
)

# Added last so it lands outermost of the user middleware: `add_middleware`
# inserts at index 0 of that list and the stack is built in reverse, so the
# body cap runs ahead of CORS, error handling, and auth. An oversize request is
# refused before it is authenticated or parsed. It still runs inside the layers
# that notification-common's `build_middleware_stack` wraps around the whole
# Starlette stack, outermost first: tracing, the access log, and header
# forwarding (only while OMNI_EVENTS_FORWARD_HEADERS lists a forwardable
# header). So a 413 gets a span while tracing is on, a request-duration point
# while metrics are on, and one call-level access record, carrying the 413's
# detail, while access records are on.
# noinspection PyTypeChecker
rest_server.add_middleware(
    BodySizeLimitMiddleware, max_bytes=settings.rest_max_request_bytes
)

rest_server.version = api_version()
# Published as the OpenAPI info.license.
rest_server.license_info = {
    "name": "Apache-2.0",
    "url": "https://www.apache.org/licenses/LICENSE-2.0",
}

# The Discovery advertisement in app/main.py names this same prefix, so the
# served and advertised paths move together on an api_version bump. The
# unauthenticated, untraced `/health` exemptions are notification-common's
# literal defaults (`/api/v1/health`, `/api/v1beta/health`) and do not follow
# this prefix.
rest_server.include_router(router, prefix=api_path_prefix())


def custom_openapi():
    """
    Customize the OpenAPI schema for NVIDIA API governance compliance.
    """
    if rest_server.openapi_schema:
        return rest_server.openapi_schema

    # noinspection PyUnresolvedReferences
    openapi_schema = get_openapi(
        title=rest_server.title,
        version=rest_server.version,
        description=rest_server.description,
        license_info=rest_server.license_info,
        routes=rest_server.routes,
    )

    # Add security schemes for API governance
    NotificationRestServer.add_security_schemes(openapi_schema)

    # Override FastAPI's ValidationError models with governance-compliant versions
    if "components" in openapi_schema and "schemas" in openapi_schema["components"]:
        openapi_schema["components"]["schemas"].update(VALIDATION_ERROR_SCHEMA)

    rest_server.openapi_schema = openapi_schema
    return rest_server.openapi_schema


rest_server.openapi = custom_openapi
