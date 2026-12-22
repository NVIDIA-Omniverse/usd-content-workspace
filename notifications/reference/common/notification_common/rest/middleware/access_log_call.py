# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The access-log state of one REST request, and the records it builds.

``rest.middleware.access_log_middleware`` creates one ``_RestCall`` per logged
request, keeps it on the ASGI scope, and writes the records this module builds.
A ``_RestCall`` is also the current call that the handler-side functions in
``access_log.handler_api`` reach (``set_response_detail``, and
``record_request_message``, which REST refuses).
"""

import logging
from functools import cached_property
from typing import Any, Final

from fastapi.dependencies.utils import get_flat_dependant
from starlette.datastructures import QueryParams
from starlette.types import Message, Scope

from notification_common.access_log import handler_api
from notification_common.access_log import headers as access_headers
from notification_common.access_log import records
from notification_common.access_log.hooks import (
    AccessLogHooks,
    CallParams,
    combined_params,
    request_params,
    reported_operation_name,
    rest_default_operation_name,
)
from notification_common.rest import route_matching

logger = logging.getLogger(__name__)

_TRANSPORT: Final = "REST"


class _RestCall:
    """The access-log state of one REST request."""

    def __init__(self, scope: Scope, hooks: AccessLogHooks) -> None:
        self.hooks = hooks
        self.match = route_matching.matched_route(scope)
        method = scope["method"]
        if self.match is None:
            self.endpoint = f"{method} {scope['path']}"
            self.operation = None
        else:
            self.endpoint = f"{method} {self.match.template}"
            self.operation = reported_operation_name(
                rest_default_operation_name(self.match.route), hooks
            )
        # The request's raw headers as they arrived, for header_fields. Copied
        # now, so a layer that changes scope["headers"] later changes no record.
        self._raw_headers = tuple(scope["headers"])
        self.rejected = False
        # The message of a call-level record, or of a combined record whose
        # status is 400 or more: from record_rejection, or from
        # record_error_message for a matched route.
        self.message: str | None = None
        self.status: int | None = None
        # What set_response_detail stored: a dict, a tuple of dicts, or None.
        self.response_detail: Any = None
        # True once the request's final records are built.
        self.finished = False
        # The request body chunks the application read, captured only for a
        # matched operation that has a params extractor, which receives them as
        # ParamsInput.body. None means no capture. The body is released (set to
        # None), which also stops the capture, once the extractor has taken it,
        # when reject() marks the request as answered before its handler ran,
        # when a response starts before the handler was reached, and when the
        # request ends, on every exit path; it never enters a record itself.
        self._body: list[bytes] | None = (
            []
            if self.match is not None and self.operation in hooks.params_extractors
            else None
        )

    @cached_property
    def header_fields(self) -> list[tuple[str, str]]:
        """
        Return the header-map fields of the request's records.

        They are computed on the first read, when a record is built, so a
        request the operation filter drops never measures its headers and
        never logs the header map's length WARNING.
        """
        return access_headers.rest_header_fields(self._raw_headers)

    @property
    def capturing(self) -> bool:
        """Whether the request body is being captured for the extractor."""
        return self._body is not None

    def capture(self, message: Message) -> None:
        """Keep the body chunk of an ``http.request`` message, while capturing."""
        if self._body is not None and message["type"] == "http.request":
            self._body.append(message.get("body", b""))

    def release_body(self) -> None:
        """
        Drop any captured body and stop capturing, so a scope retained past the
        request never pins the body.

        ``capture`` does nothing once the body is released, so no chunk read
        afterwards is kept.
        """
        self._body = None

    def _take_body(self) -> bytes | None:
        """Return the captured body once, and release it."""
        if self._body is None:
            return None
        body = b"".join(self._body)
        self._body = None
        return body

    def reject(self, status: int, message: str | None) -> None:
        """
        Mark the request as answered before its handler ran.

        It also releases the captured body and stops the capture: the
        extractor of a refused request never runs, so the copy has no reader.
        """
        self.rejected = True
        self.status = status
        if message is not None:
            self.message = message
        self.release_body()

    def store_response_detail(self, detail: Any) -> None:
        """
        Keep the detail ``set_response_detail`` got, for the combined records.

        Whether the response is a stream, which ignores it, is known only when
        the records are written. Once they are, it is ignored silently.
        """
        if self.finished:
            return
        copied = handler_api.copied_detail(self.operation, detail)
        if copied is not None:
            self.response_detail = copied

    def write_request_message(self, params: Any) -> None:
        """Refuse ``record_request_message``: REST has no request-message form."""
        logger.warning(
            "record_request_message for operation %r was called in a call that "
            "is not a client- or bidirectional-streaming gRPC call; writing no "
            "record",
            self.operation,
        )

    def handler_reached(self, scope: Scope) -> bool:
        """
        Return whether the request reached its route's handler.

        Starlette sets ``scope["endpoint"]`` when it dispatches to a route, so
        an unset endpoint means a layer in front of routing (authentication or
        any middleware) answered. A marked rejection covers the rest: a
        request-validation failure, which is answered after routing, and a
        service layer that called ``record_rejection``.
        """
        return (
            self.match is not None
            and scope.get("endpoint") is not None
            and not self.rejected
        )

    def params(self, scope: Scope) -> dict[str, Any]:
        """Return the ``request.params`` of a stream's opening record."""
        return request_params(
            self.hooks,
            _TRANSPORT,
            self.operation,
            _declared_params(scope, self.match),
            None,
            body=self._take_body(),
        )

    def call_params(self, scope: Scope) -> CallParams:
        """Return the params of the combined record, or of each item record."""
        return combined_params(
            self.hooks,
            _TRANSPORT,
            self.operation,
            _declared_params(scope, self.match),
            None,
            body=self._take_body(),
        )

    def call_level_record(self, status: int) -> dict[str, Any]:
        """Return a call-level record: response only, no request."""
        detail = {"message": self.message} if self.message else None
        return self._record(response=records.response_object(status, detail))

    def opening_record(self, scope: Scope) -> dict[str, Any]:
        """Return a stream's opening record."""
        return self._record(request=records.opening_request(self.params(scope)))

    def closing_record(self, status: int) -> dict[str, Any]:
        """Return a stream's closing record."""
        return self._record(response=records.response_object(status, final=True))

    def combined_records(self, scope: Scope, status: int) -> list[dict[str, Any]]:
        """
        Return the combined record, or one per item when the params unwound.

        Every record carries the same ``response.status``. Below 400, each
        record's ``detail`` is what the handler set for it through
        ``set_response_detail``, if anything; from 400, every record carries
        the same ``detail``, ``{"message": ...}`` when a message was recorded.
        """
        params = self.call_params(scope)
        requests = records.combined_requests(params.items, indexed=params.indexed)
        if status < 400:
            details = handler_api.details_per_record(
                self.operation,
                self.response_detail,
                len(requests),
                indexed=params.indexed,
            )
        else:
            message = {"message": self.message} if self.message else {}
            details = [message] * len(requests)
        return [
            self._record(
                request=request, response=records.response_object(status, detail)
            )
            for request, detail in zip(requests, details)
        ]

    def _record(self, **parts: Any) -> dict[str, Any]:
        return records.access_record(
            _TRANSPORT,
            self.endpoint,
            header_fields=self.header_fields,
            operation=self.operation,
            **parts,
        )


def _declared_params(
    scope: Scope, match: route_matching.MatchedRoute | None
) -> dict[str, Any]:
    """
    Return the route's declared path and query parameters that the request has.

    The declared names come from the route's flattened FastAPI dependant, so a
    parameter declared in a sub-dependency counts, and each is keyed by its
    alias, the name it has on the wire. A query key the route does not declare
    is never copied. A query parameter present once gives a string, and one
    repeated gives a list. A route without a dependant (a plain Starlette route
    or mount) has none.
    """
    if match is None:
        return {}
    dependant = getattr(match.route, "dependant", None)
    if dependant is None:
        return {}
    flat = get_flat_dependant(dependant, skip_repeats=True)

    params: dict[str, Any] = {}
    for field in flat.path_params:
        if field.alias in match.path_params:
            params[field.alias] = match.path_params[field.alias]

    query = QueryParams(scope.get("query_string", b""))
    for field in flat.query_params:
        values = query.getlist(field.alias)
        if values:
            params[field.alias] = values[0] if len(values) == 1 else values
    return params
