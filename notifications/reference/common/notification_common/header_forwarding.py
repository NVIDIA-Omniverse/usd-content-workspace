# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Header forwarding and W3C trace context for Omniverse-bound calls.

While nc serves a REST request or a gRPC call, the request headers that the
operator lists in ``common_settings.forward_headers`` (env
OMNI_EVENTS_FORWARD_HEADERS) are captured, before authentication runs, into
the serving task's context. ``omniverse_call_headers`` returns them, plus the
current span's W3C trace context when tracing is on, for a call to another
Omniverse service. nc's permission client and user-info-service decoder add
them to every request they send; a service adds them to its own
Omniverse-bound calls through the same function.

**Omniverse-bound calls only.** Add these headers only to calls to other
Omniverse services. Never add them to calls to an identity provider, the
Kubernetes API, the RabbitMQ management API or any third party, and never
install them session-wide on the shared aiohttp session, which serves all of
those calls too.

**Merge rule.** Pass the call's own headers to ``omniverse_call_headers``
rather than merging the result yourself::

    headers = header_forwarding.omniverse_call_headers(
        {"Authorization": f"Bearer {token}"}
    )

Names are compared case-insensitively, and a caller's header wins over a
forwarded or injected one of the same name in any case: it is sent once,
with the caller's value and spelling. The call's own ``Authorization`` is
therefore always applied last. A caller that passes ``traceparent`` or
``tracestate`` owns the pair, and neither is injected. Merging the result by
hand with ``{**...}`` loses this, because a forwarded ``x-request-id`` and a
caller's ``X-Request-Id`` would then both be sent.

**Never forwarded.** ``authorization``, ``proxy-authorization``, ``cookie``,
``set-cookie``, ``traceparent`` and ``tracestate`` are never captured, even
when listed (see ``NEVER_FORWARDED_HEADERS``). Trace context comes from the
current span, never from the inbound headers.

**Capture rules.** Header names match case-insensitively, and the captured
keys are the lower-cased configured names, in configuration order. Every
occurrence of a listed header is kept, joined in arrival order with ``", "``,
and a present but empty value is forwarded as ``""``. A REST value is decoded
as strict UTF-8; a header with any value that is not valid UTF-8 is left out,
because nc never forwards an altered value. A gRPC binary (``-bin``) value is
forwarded in its standard base64 wire form; other gRPC values are copied as
received.

**Inheritance.** The captured headers live in a ``contextvars.ContextVar``.
Code that runs in the serving task -- the handler, a streamed response or an
SSE body -- and tasks it creates with ``asyncio.create_task`` inherit them.
Work that runs in another task (for example a RabbitMQ consumer callback that
feeds a stream) or in a ``run_in_executor`` thread does not: take
``snapshot_forwarded_headers()`` in the serving task and re-apply it there
with ``use_forwarded_headers``.

**Observability.** nc never writes a forwarded value to a log, span, metric or
access record.

With an empty list, no capture layer is installed and nothing is captured;
W3C trace context still applies when tracing is on.
"""

import base64
import contextlib
import functools
import logging
from collections.abc import Iterable, Iterator, Mapping
from contextvars import ContextVar, Token
from types import MappingProxyType
from typing import Any, Final, TypeAlias

from opentelemetry.trace.propagation.tracecontext import (
    TraceContextTextMapPropagator,
)

from notification_common.config.common_settings import common_settings

__all__ = [
    "NEVER_FORWARDED_HEADERS",
    "ForwardedHeaders",
    "omniverse_call_headers",
    "snapshot_forwarded_headers",
    "use_forwarded_headers",
]

logger = logging.getLogger(__name__)

ForwardedHeaders: TypeAlias = Mapping[str, str]
"""
A read-only mapping of lower-cased header names to forwarded values.

``snapshot_forwarded_headers`` returns one, and ``use_forwarded_headers``
accepts any ``Mapping[str, str]``.
"""

NEVER_FORWARDED_HEADERS: Final = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "traceparent",
        "tracestate",
    }
)
"""
Header names never forwarded, even when listed (lower case).

The credentials are never copied onto another call. The W3C trace-context
headers come from the current span instead (see ``omniverse_call_headers``).
This set is deliberately separate from ``access_log.headers.CREDENTIAL_HEADERS``,
because the access log may copy the trace-context headers into its records.
"""

_BINARY_METADATA_SUFFIX: Final = "-bin"
_JOIN: Final = ", "

_NOTHING: Final[ForwardedHeaders] = MappingProxyType({})

# The headers captured from the request being served. The gRPC interceptor
# sets it without a reset (the RPC task's context ends with the call), the REST
# middleware sets it and resets it when the request ends, and
# use_forwarded_headers sets it and restores the previous value on exit.
_forwarded_headers: ContextVar[ForwardedHeaders] = ContextVar(
    "notification_common_forwarded_headers", default=_NOTHING
)

# Only the W3C trace-context headers are injected, never OTel's global
# propagator, whose default also sends baggage and which OTEL_PROPAGATORS can
# change: baggage a caller sent must not reach other Omniverse services unless
# the operator lists it.
_TRACE_CONTEXT: Final = TraceContextTextMapPropagator()


@functools.cache
def forward_header_names() -> tuple[str, ...]:
    """
    Return the header names in effect, read once from the settings.

    The result is ``common_settings.forward_headers`` without the
    ``NEVER_FORWARDED_HEADERS``. It is cached, so the settings are read, and a
    WARNING naming each dropped header (never a value) is logged, only on the
    first call. The capture layers call it when they are built, so the
    warnings appear at startup, through the configured logging.

    :return: Lower-cased header names, in configuration order
    """
    names = []
    for name in common_settings.forward_headers:
        if name in NEVER_FORWARDED_HEADERS:
            logger.warning(
                "Dropping %r from OMNI_EVENTS_FORWARD_HEADERS: that header is "
                "never forwarded",
                name,
            )
            continue
        names.append(name)
    return tuple(names)


def _in_configured_order(values: Mapping[str, list[str]]) -> ForwardedHeaders:
    """Join each header's values and order the headers as configured."""
    return MappingProxyType(
        {
            name: _JOIN.join(values[name])
            for name in forward_header_names()
            if name in values
        }
    )


def capture_rest_headers(headers: Iterable[tuple[bytes, bytes]]) -> ForwardedHeaders:
    """
    Return the forwarded headers of a REST request (see the capture rules).

    :param headers: The raw ``scope["headers"]`` of the request
    :return: The captured headers; empty when none is listed and present
    """
    listed = frozenset(forward_header_names())
    values: dict[str, list[str]] = {}
    undecodable: set[str] = set()
    for raw_name, raw_value in headers:
        name = raw_name.decode("latin-1").lower()
        if name not in listed or name in undecodable:
            continue
        try:
            value = raw_value.decode("utf-8")
        except UnicodeDecodeError:
            # Leaving out only this occurrence would forward an altered
            # value, so the whole header is left out.
            undecodable.add(name)
            values.pop(name, None)
            continue
        values.setdefault(name, []).append(value)
    return _in_configured_order(values)


def capture_grpc_metadata(metadata: Iterable[Any] | None) -> ForwardedHeaders:
    """
    Return the forwarded headers of a gRPC call (see the capture rules).

    The runtime has already decoded a binary (``-bin``) value's base64 into
    bytes, so such a value is re-encoded as standard base64, its wire form.

    :param metadata: The call's ``invocation_metadata``, ``(key, value)`` pairs
    :return: The captured headers; empty when none is listed and present
    """
    if not metadata:
        return _NOTHING
    listed = frozenset(forward_header_names())
    values: dict[str, list[str]] = {}
    undecodable: set[str] = set()
    for key, value in metadata:
        name = str(key).lower()
        if name not in listed or name in undecodable:
            continue
        if isinstance(value, (bytes, bytearray, memoryview)):
            if name.endswith(_BINARY_METADATA_SUFFIX):
                value = base64.b64encode(bytes(value)).decode("ascii")
            else:
                try:
                    value = bytes(value).decode("utf-8")
                except UnicodeDecodeError:
                    undecodable.add(name)
                    values.pop(name, None)
                    continue
        values.setdefault(name, []).append(str(value))
    return _in_configured_order(values)


def set_captured_headers(headers: ForwardedHeaders) -> Token[ForwardedHeaders]:
    """
    Make ``headers`` the current context's forwarded headers.

    For the capture layers only: ``headers`` must come from a capture function,
    which has already applied the effective list.

    :return: The token that ``reset_captured_headers`` takes to undo it
    """
    return _forwarded_headers.set(headers)


def reset_captured_headers(token: Token[ForwardedHeaders]) -> None:
    """Restore the forwarded headers that ``set_captured_headers`` replaced."""
    _forwarded_headers.reset(token)


def omniverse_call_headers(
    headers: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """
    Return the headers to send on an Omniverse-bound call made now.

    Use it only for calls to other Omniverse services (see the module
    docstring). Pass the call's own headers in, and send the result as the
    call's headers::

        omniverse_call_headers({"Authorization": f"Bearer {token}"})

    The result holds, in this order:

    - the forwarded headers of the request being served, or the ones applied
      with ``use_forwarded_headers``, under lower-case names; none of them is
      ever one of ``NEVER_FORWARDED_HEADERS``;
    - when ``common_settings.tracing_enabled`` is on (read on every call) and
      the caller passes neither W3C header, the ``traceparent`` of the
      current span, and ``tracestate`` when it has one. This does not depend
      on serving a request: a background task with its own active span gets
      that span's context. Only W3C trace context is added, never
      ``baggage``, whatever ``OTEL_PROPAGATORS`` says;
    - the caller's ``headers``, last and under the caller's own spelling.

    **Merge rule.** Names are compared case-insensitively. A caller's header
    replaces a forwarded or injected header of the same name in any case, so
    it is sent once, with the caller's value and spelling; the call's own
    ``Authorization`` therefore always wins. A caller that passes
    ``traceparent`` or ``tracestate`` (in any case) owns the pair: neither is
    injected, and the caller's W3C headers are sent as given.

    The result is ``{}`` when ``headers`` is empty or None, no headers were
    captured or applied in this context, and either tracing is off or no
    valid span is current, which is the case for every call nc makes outside
    a request.

    :param headers: The call's own headers, which win over every other
        header of the same name; None means none. It takes one value per
        name, so pass a plain dict: a multi-valued mapping such as aiohttp's
        ``CIMultiDict`` contributes only its first value for each name, under
        that value's spelling, and its later values are dropped.
    :return: A new dict on every call, which the caller may modify
    """
    own = {name.lower() for name in headers} if headers else set()
    merged = dict(_forwarded_headers.get())
    # The caller owns the W3C pair: tracestate belongs to the traceparent it
    # travels with, so injecting one beside a caller's other would mix two
    # trace contexts.
    if common_settings.tracing_enabled and own.isdisjoint(_TRACE_CONTEXT.fields):
        _TRACE_CONTEXT.inject(merged)
    if not headers:
        return merged
    merged = {name: value for name, value in merged.items() if name.lower() not in own}
    merged.update(headers)
    return merged


def snapshot_forwarded_headers() -> ForwardedHeaders:
    """
    Return the current context's forwarded headers, to re-apply elsewhere.

    Take it in the serving task and pass it to ``use_forwarded_headers`` in a
    task or thread that does not inherit the serving context. It holds the
    forwarded headers only, never trace context: a call made where it is
    re-applied carries the trace context of the span current there.

    :return: A read-only mapping, empty outside a serving context
    """
    return _forwarded_headers.get()


@contextlib.contextmanager
def use_forwarded_headers(headers: Mapping[str, str]) -> Iterator[None]:
    """
    Apply forwarded headers, such as a snapshot, for the ``with`` block.

    Inside the block, ``omniverse_call_headers`` returns these headers in
    place of the current ones. Only the names in effect from
    ``OMNI_EVENTS_FORWARD_HEADERS`` are applied, matched case-insensitively
    and stored lower-cased; every other key, including ``authorization`` and
    the rest of ``NEVER_FORWARDED_HEADERS``, is dropped, so re-applying a
    mapping can never inject a credential. When two keys differ only in case,
    the later one wins. The previous headers are restored when the block
    exits, on every exit path.

    :param headers: Header names mapped to values, as
        ``snapshot_forwarded_headers`` returns them
    :raises TypeError: If a key or a value is not a ``str``
    """
    values: dict[str, list[str]] = {}
    for key, value in headers.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise TypeError(
                "use_forwarded_headers takes str keys and values, not "
                f"{type(key).__name__} -> {type(value).__name__}"
            )
        values[key.lower()] = [value]
    token = _forwarded_headers.set(_in_configured_order(values))
    try:
        yield
    finally:
        _forwarded_headers.reset(token)
