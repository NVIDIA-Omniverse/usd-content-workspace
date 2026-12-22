# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Middleware for handling exceptions and returning standardized errors."""

import logging

from fastapi import Request, HTTPException
from fastapi.responses import JSONResponse
from notification_common.errors.error_details import ErrorDetails
from notification_common.observability.safe_exceptions import (
    describe_exception,
    log_exception,
)
from notification_common.rest.middleware.access_log_middleware import (
    record_error_message,
)

logger = logging.getLogger(__name__)


async def error_handling_middleware(request: Request, call_next):
    """
    Catches exceptions, returning standardized JSON error responses.
    HTTPExceptions are re-raised to be handled by FastAPI's default
    exception handlers.

    A caught exception is logged at ERROR with the method, the path (never the
    query string), ``describe_exception`` of it and its safe traceback: every
    frame, never the exception's text unless its class is message-safe (see
    ``observability.safe_exceptions``). The response still carries the
    message ``ErrorDetails`` gives the client, while the request's access
    record gets ``ErrorDetails.telemetry_message`` as its
    ``response.detail.message`` (see ``record_error_message``), the same text
    a gRPC record of the same exception carries: it never quotes a non-domain
    exception's text.
    """
    try:
        return await call_next(request)
    except HTTPException as http_exc:
        # Let FastAPI handle its own HTTPExceptions
        raise http_exc
    except Exception as e:
        log_exception(
            logger,
            logging.ERROR,
            "Exception while handling the request %s %s: %s",
            request.method,
            request.url.path,
            describe_exception(e),
            exc=e,
        )

        exception_details = ErrorDetails(e)
        record_error_message(request.scope, exception_details.telemetry_message)

        return JSONResponse(
            status_code=exception_details.status_code,
            content={"detail": exception_details.message},
        )
