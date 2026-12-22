# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
What a service's handler adds to its own call's access records.

The two public functions, ``set_response_detail`` and
``record_request_message``, take no request or context argument: they find
the current call through a per-call ``ContextVar`` that the transport adapters
set. The value is the call's access-log state for a logged call, and ``None``
for a call that is excluded, dropped by the operation filter, or not under
access logging at all, so both functions do nothing there.

- **gRPC.** ``AccessLogInterceptor.intercept_service`` sets the variable
  before it resolves the handler and never resets it. gRPC runs each call in a
  task of its own, resolving the interceptor chain and then running the
  handler in that task (see ``HeaderForwardingInterceptor``), so the value
  lives exactly as long as the call's task context, on every exit path.
- **REST.** ``AccessLogMiddleware`` sets the variable before it runs the
  application and resets it when the request ends. The child task of each
  ``BaseHTTPMiddleware`` layer and the worker thread of a sync handler copy
  the context, so they see the same call.

Tasks a handler creates, with ``asyncio.ensure_future`` for example, copy the
context too, so a call made from one of them reaches the call that created it.

This module imports no gRPC or REST module.
"""

import logging
from collections.abc import Mapping, Sequence
from contextvars import ContextVar, Token
from typing import Any, Protocol

logger = logging.getLogger(__name__)

# Sequences that never carry per-item detail: they hold characters or bytes.
_NOT_ITEM_SEQUENCES = (str, bytes, bytearray, memoryview)

# What a refused argument leads to, by the public function that refused it.
_REFUSAL_OUTCOME = {
    "set_response_detail": "ignoring it",
    "record_request_message": "writing no record",
}


class _Call(Protocol):
    """The part of a transport adapter's call state these functions use."""

    operation: str | None

    def store_response_detail(self, detail: Any) -> None:
        """Validate, copy and keep the detail ``set_response_detail`` got."""

    def write_request_message(self, params: Any) -> None:
        """Write the message record ``record_request_message`` asked for."""


# The access-log state of the call being handled; None outside a logged call.
_current_call: ContextVar[_Call | None] = ContextVar(
    "notification_common_access_log_current_call", default=None
)


def set_current_call(call: _Call | None) -> Token:
    """
    Make ``call`` the current call, for a transport adapter.

    :param call: The call's access-log state, or None for a call whose records
        are not written
    :return: The token that ``reset_current_call`` takes
    """
    return _current_call.set(call)


def reset_current_call(token: Token) -> None:
    """Restore the current call that ``set_current_call`` replaced."""
    _current_call.reset(token)


def set_response_detail(
    detail: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> None:
    """
    Add the service's own ``response.detail`` keys to the current call's records.

    Call it inside the handler of a request/response call, a gRPC unary-unary
    call or a REST response that is not ``text/event-stream``, or in a task or
    dependency the handler starts. No context argument is needed: the call is
    found through the context (see the module docstring).

    - A **mapping** is added to ``response.detail`` of every combined record of
      the call: its one record, or each item record of a call that unwound.
    - A **sequence** of mappings (a ``list`` or ``tuple``, never a ``str``,
      ``bytes``, ``bytearray`` or ``memoryview``) gives each item of an
      unwound call its own detail: element *i* is added to item record *i*.
      Item records past the end of the sequence get nothing from it, and
      elements past the last item record are never used; neither logs a
      WARNING. An empty sequence is no detail and never logs a WARNING, so an
      empty batch, which writes one record without an index, needs no special
      case. A non-empty sequence on a call that did not unwind is ignored,
      with one WARNING when the records are written, because for REST
      unwinding is decided only then. A call that failed logs no such
      WARNING, because its detail is never considered.

    The detail applies **only when the call succeeded**: gRPC status OK, or a
    REST status below 400. On any other status every record carries the call's
    error ``response`` unchanged. The library's own keys come first and win on
    a clash (on gRPC, ``code``), and the service's keys follow in their own
    order; REST records of a successful call carry no library keys.

    The argument is validated and shallow-copied when this is called, so
    changing it afterwards has no effect, and a later call replaces an earlier
    one. Top-level keys must be ``str``. A value that is not a mapping or a
    sequence of mappings, or a key that is not a ``str``, is refused with one
    WARNING that names the operation and the refused type, never a value.

    It does nothing, silently, while access logs are off, for an excluded call
    or one the operation filter drops, on any stream, outside a call, and once
    the call's records are written. On REST, whether a response is a stream
    is known only when its records are written, so an invalid argument from
    an SSE handler is still refused with its WARNING. It never raises.

    :param detail: The detail of every record, or of each item record in order
    """
    try:
        call = _current_call.get()
        if call is not None:
            call.store_response_detail(detail)
    except Exception as exc:
        logger.warning(
            "Could not set the access-log response detail: %s", type(exc).__name__
        )


def record_request_message(params: Mapping[str, Any]) -> None:
    """
    Write a request-message record for the message the handler last received.

    Call it inside a gRPC client-streaming or bidirectional-streaming servicer
    method, or in a task the method starts, after a request message was
    received from the request iterator and before the next one is pulled, for
    each message the service wants recorded. No context argument is needed:
    the call is found through the context (see the module docstring).

    The record is written at once, in one write, before the stream's closing
    record. It carries ``transport``, the header fields, ``operation`` and
    ``endpoint``, and ``request: {"index": N, "params": ...}`` with ``params``
    minus the hooks' ``redacted_params``, and no ``response``. ``N`` is the
    0-based position, in the inbound stream, of the message the handler most
    recently received, so the messages that are not recorded show as gaps.
    One record per message: put everything about a message into one call.

    It does nothing, silently, for message 0, which the stream's opening
    record already describes (with the params from the operation's
    ``params_extractors`` entry, which gets that message as
    ``ParamsInput.message``); before any message was received; once the
    closing record is written; while access logs are off; for an excluded call
    or one the operation filter drops, which therefore writes no record at
    all; and when the handler reads with ``context.read()`` rather than the
    request iterator.

    It writes no record and logs one WARNING, naming the operation, never a
    value: in a call that is not a client- or bidirectional-streaming gRPC call
    (a unary request, a server stream, or any REST request); on a second call
    for the same message; and when ``params`` is not a mapping with ``str``
    keys. It never raises.

    :param params: The message's ``request.params``
    """
    try:
        call = _current_call.get()
        if call is not None:
            call.write_request_message(params)
    except Exception as exc:
        logger.warning(
            "Could not record an access-log request message: %s", type(exc).__name__
        )


# The helpers below are the adapters' shared rules for the two functions.


def copied_detail(operation: str | None, detail: Any) -> Any:
    """
    Return a validated shallow copy of what ``set_response_detail`` got.

    :param operation: The call's reported operation name, for the WARNING
    :param detail: The argument
    :return: A ``dict``, or a ``tuple`` of ``dict``; None when it is refused,
        after one WARNING that names the operation and the refused type
    """
    if isinstance(detail, Mapping):
        return _copied_mapping("set_response_detail", operation, detail)
    if not isinstance(detail, Sequence) or isinstance(detail, _NOT_ITEM_SEQUENCES):
        logger.warning(
            "set_response_detail for operation %r got %s, not a mapping or a "
            "sequence of mappings; ignoring it",
            operation,
            type(detail).__name__,
        )
        return None
    items = []
    for item in detail:
        if not isinstance(item, Mapping):
            logger.warning(
                "set_response_detail for operation %r got a sequence holding %s, "
                "not only mappings; ignoring it",
                operation,
                type(item).__name__,
            )
            return None
        copied = _copied_mapping("set_response_detail", operation, item)
        if copied is None:
            return None
        items.append(copied)
    return tuple(items)


def copied_params(operation: str | None, params: Any) -> dict[str, Any] | None:
    """
    Return a validated shallow copy of what ``record_request_message`` got.

    :param operation: The call's reported operation name, for the WARNING
    :param params: The argument
    :return: A ``dict``; None when it is refused, after one WARNING that names
        the operation and the refused type
    """
    if not isinstance(params, Mapping):
        logger.warning(
            "record_request_message for operation %r got %s, not a mapping; "
            "writing no record",
            operation,
            type(params).__name__,
        )
        return None
    return _copied_mapping("record_request_message", operation, params)


def _copied_mapping(
    function: str, operation: str | None, value: Mapping[Any, Any]
) -> dict[str, Any] | None:
    """Copy a mapping whose keys are all ``str``; None, after a WARNING, if not."""
    copied = dict(value)
    for key in copied:
        if not isinstance(key, str):
            logger.warning(
                "%s for operation %r got a mapping with a %s key, not str; %s",
                function,
                operation,
                type(key).__name__,
                _REFUSAL_OUTCOME[function],
            )
            return None
    return copied


def details_per_record(
    operation: str | None, detail: Any, count: int, *, indexed: bool
) -> list[Mapping[str, Any]]:
    """
    Return the service's detail for each of a successful call's combined records.

    :param operation: The call's reported operation name, for the WARNING
    :param detail: What ``copied_detail`` returned, or None when the handler
        set none
    :param count: The number of records
    :param indexed: True when the call unwound into item records
    :return: One mapping per record, empty where the service adds nothing
    """
    if detail is None:
        return [{}] * count
    if isinstance(detail, Mapping):
        return [detail] * count
    if not detail:
        # An empty sequence is no detail: an empty batch, which never unwinds.
        return [{}] * count
    if not indexed:
        logger.warning(
            "set_response_detail for operation %r got a sequence, but the call "
            "did not unwind into item records; ignoring it",
            operation,
        )
        return [{}] * count
    return [detail[index] if index < len(detail) else {} for index in range(count)]


def merged_detail(
    library: Mapping[str, Any], service: Mapping[str, Any]
) -> dict[str, Any]:
    """Return the library's detail keys, then the service's keys it lacks."""
    merged = dict(library)
    for key, value in service.items():
        merged.setdefault(key, value)
    return merged
