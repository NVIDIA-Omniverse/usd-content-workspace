# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The access-log hooks a service configures, and the rules that apply them.

A service configures the access log through one immutable ``AccessLogHooks``
object, returned from ``ServerBase.access_log_hooks()`` on both its gRPC
``NotificationServer`` subclass and its ``NotificationRestServer`` subclass.
This module also holds the rules both transports share: how a reported
operation name is derived, and how ``request.params`` passes through a
service's extractor and redaction list, including how a sequence an extractor
returns unwinds a request/response call into one record per item.
"""

import logging
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import islice
from types import MappingProxyType
from typing import Any

logger = logging.getLogger(__name__)

# Splits a CamelCase gRPC method name into snake_case words: before an upper
# case letter that follows a lower case letter or a digit, and before the last
# capital of an acronym that starts a new word (GetHTTPStatus -> get_http_status).
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


@dataclass(frozen=True)
class ParamsInput:
    """
    What a ``ParamsExtractor`` receives for one call.

    Fields may be added later, always with a default, so an extractor that
    reads the fields by name keeps working.

    :ivar transport: ``"REST"`` or ``"gRPC"``
    :ivar operation: The reported (renamed) operation name of the call
    :ivar default_params: What the library would record as ``request.params``
        without the extractor. For REST, the route's declared path and query
        parameters that the request carries; for gRPC, always empty
    :ivar message: For gRPC, the request message of a unary-request call, or
        the first request message of a client- or bidirectional-streaming call.
        ``None`` for REST
    :ivar body: For REST, the request body bytes as the application read them
        (``b""`` when it read none); ``None`` for gRPC. The library copies the
        body only while access logs are on and only for an operation that has
        an extractor, and it never writes the body itself: only what the
        extractor returns reaches a record
    """

    transport: str
    operation: str
    default_params: Mapping[str, Any]
    message: Any | None
    body: bytes | None = None


ParamsExtractor = Callable[
    [ParamsInput], Mapping[str, Any] | Sequence[Mapping[str, Any]]
]
"""
A per-operation function that returns a call's ``request.params``.

It is called synchronously, once per call whose records carry
``request.params``, with the values JSON-serializable (anything else is
written with ``str``). It returns either:

- a **mapping**: the call writes its one record with these params; or
- a **sequence of mappings** (a ``list`` or ``tuple``, never a ``str``,
  ``bytes``, ``bytearray`` or ``memoryview``): a request/response call (a gRPC
  unary-unary call, or a REST response that is not ``text/event-stream``)
  *unwinds*, writing one combined record per item, in the sequence's order.
  Each item record carries ``request.index`` (from 0, even for a single item)
  and that item's params, and repeats the call's ``operation``, ``endpoint``,
  header fields and ``response.status``; only ``response.detail`` can differ
  between the item records, when the handler reports each item's own outcome
  through ``set_response_detail``. At most the operation's
  ``AccessLogHooks.item_limits`` entry of item records are written, for the
  first items; the items after them are never read.
  An empty sequence writes one record with ``params: {}`` and no
  ``request.index``; return a mapping instead to record call-level params.

A sequence is refused, and the record carries ``params: {}``, when the
operation has no ``item_limits`` entry, when any item it reads (the first
``item_limits`` of them) is not a mapping, and for a stream's opening record:
streams never unwind. A call refused before its handler writes a call-level
record, so its extractor is never called.

An extractor that raises, or whose return is refused, makes the record carry
``params: {}`` and logs one WARNING that names the operation and, where there
is one, the exception's class or the refused type (the returned value's, or
the offending item's), never a value, so a failing extractor can never fail
the call or leak a value into the logs.
"""


@dataclass(frozen=True, kw_only=True)
class AccessLogHooks:
    """
    A service's access-log configuration, shared by both transports.

    Construct one at import and return it from ``access_log_hooks()`` on both
    the service's ``NotificationServer`` subclass and its
    ``NotificationRestServer`` subclass. Every field is optional; the defaults
    reproduce the library's own behavior. Each field is copied into an
    immutable container when the object is created, so changing the argument
    afterwards has no effect.

    :ivar operation_names: Renames a **default** operation name, on both
        transports. A key is the name the library derives (gRPC: the snake_case
        of the method name, for example ``publish_event``; REST: the route's
        ``operation_id``, then its ``name``), and the value is the name to
        report instead. This is how a REST route and a gRPC method that serve
        the same type of request report the same name. Keys are default names,
        never endpoints, so no API version appears in a key. An empty key or
        value raises ``ValueError``.
    :ivar params_extractors: Replaces the default ``request.params`` of an
        operation. Keyed by the **reported** (post-rename) operation name; see
        ``ParamsExtractor``.
    :ivar redacted_params: Top-level keys removed from every record's
        ``request.params``, on both transports, after any extractor ran.
    :ivar excluded_paths: Exact REST paths that produce no access record, in
        addition to ``ACCESS_LOG_EXCLUDED_PATHS`` (never instead of it).
        Matching is exact, never by prefix.
    :ivar excluded_methods: Full gRPC method paths (``/package.Service/Method``)
        that produce no access record, in addition to
        ``ACCESS_LOG_EXCLUDED_METHODS`` and ``ACCESS_LOG_EXCLUDED_METHOD_PREFIXES``.
        Matching is exact, never by prefix.
    :ivar item_limits: The most item records one call of an operation writes
        when its extractor returns a sequence: the operation's own item cap,
        such as the largest batch it accepts. Keyed by the **reported**
        operation name, like ``params_extractors``, and **required** for an
        operation whose extractor returns a sequence: without an entry, the
        call records ``params: {}`` and a WARNING. Only the first that many
        items are written.
    :ivar published_operations: The service's complete set of **reported**
        (post-rename) operation names, on both transports: the names an
        operator may list in ``OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS`` or
        ``OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS``.
        ``check_operation_filter``, which ``start_servers`` runs at startup
        while access logs are on, refuses to start when either list names an
        operation outside the union of this set across the service's servers.
        Infrastructure and discovery endpoints have no operation, so they never
        belong here. Each name must be non-empty, contain no comma (the lists
        are comma-separated) and have no leading or trailing whitespace. When
        the set is non-empty, every ``operation_names`` value and every
        ``params_extractors`` and ``item_limits`` key must be in it, which
        catches a misspelled name at import. Empty (the default) skips that
        check and publishes nothing, so a filter list then refuses to start;
        the library cannot enumerate the operations a server serves, so the
        service tests that this set is complete.
    :raises TypeError: If a mapping field is not a mapping, a collection field
        is a bare ``str`` (which would iterate as characters) or holds anything
        but strings, a name is not a ``str``, an extractor is not callable, or
        ``item_limits`` maps anything but ``str`` to ``int`` (a ``bool`` is not
        an ``int`` here)
    :raises ValueError: If ``operation_names`` holds an empty name, an
        ``item_limits`` value is below 1, an ``item_limits`` key names an
        operation that has no params extractor, a ``published_operations``
        name is empty, holds a comma or has surrounding whitespace, or a
        non-empty ``published_operations`` lacks a name that
        ``operation_names``, ``params_extractors`` or ``item_limits`` uses
    """

    operation_names: Mapping[str, str] = field(default_factory=dict)
    params_extractors: Mapping[str, ParamsExtractor] = field(default_factory=dict)
    redacted_params: Collection[str] = ()
    excluded_paths: Collection[str] = ()
    excluded_methods: Collection[str] = ()
    item_limits: Mapping[str, int] = field(default_factory=dict)
    published_operations: Collection[str] = ()

    def __post_init__(self) -> None:
        names = _frozen_mapping("operation_names", self.operation_names)
        for default, reported in names.items():
            if not isinstance(default, str) or not isinstance(reported, str):
                raise TypeError("operation_names must map str to str")
            if not default or not reported:
                raise ValueError("operation_names must not hold an empty name")

        extractors = _frozen_mapping("params_extractors", self.params_extractors)
        for operation, extractor in extractors.items():
            if not callable(extractor):
                raise TypeError(
                    f"params_extractors[{operation!r}] must be callable, not "
                    f"{type(extractor).__name__}"
                )

        limits = _frozen_mapping("item_limits", self.item_limits)
        for operation, limit in limits.items():
            if (
                not isinstance(operation, str)
                or not isinstance(limit, int)
                or isinstance(limit, bool)
            ):
                raise TypeError("item_limits must map str to int")
            if limit < 1:
                raise ValueError("item_limits must hold limits of at least 1")
            if operation not in extractors:
                raise ValueError(
                    f"item_limits[{operation!r}] names an operation with no "
                    "params extractor"
                )

        published = _frozen_collection(
            "published_operations", self.published_operations
        )
        _check_published_operations(published, names, extractors, limits)

        object.__setattr__(self, "operation_names", names)
        object.__setattr__(self, "params_extractors", extractors)
        object.__setattr__(self, "item_limits", limits)
        object.__setattr__(self, "published_operations", published)
        for name in ("redacted_params", "excluded_paths", "excluded_methods"):
            object.__setattr__(
                self, name, _frozen_collection(name, getattr(self, name))
            )


def _check_published_operations(
    published: frozenset[str],
    names: Mapping[str, str],
    extractors: Mapping[str, Any],
    limits: Mapping[str, int],
) -> None:
    """
    Refuse a malformed published name, and a used name the set does not list.

    The cross-check runs only when the set is non-empty. A stray name is
    reported by the first one in sorted order, with the field that uses it.
    """
    for name in sorted(published):
        if not name:
            raise ValueError("published_operations must not hold an empty name")
        if "," in name:
            raise ValueError(
                f"published_operations entry {name!r} contains a comma, which "
                "the comma-separated operation filter cannot express"
            )
        if name != name.strip():
            raise ValueError(
                f"published_operations entry {name!r} has leading or trailing "
                "whitespace"
            )
    if not published:
        return

    users: dict[str, str] = {}
    for field_name, used in (
        ("operation_names", names.values()),
        ("params_extractors", extractors.keys()),
        ("item_limits", limits.keys()),
    ):
        for name in used:
            if name not in published:
                users.setdefault(name, field_name)
    if users:
        stray = min(users)
        raise ValueError(
            f"{users[stray]} uses the operation name {stray!r}, which "
            "published_operations does not list"
        )


def _frozen_mapping(name: str, value: Any) -> Mapping[str, Any]:
    """Copy a mapping field into a read-only mapping."""
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} must be a mapping, not {type(value).__name__}")
    return MappingProxyType(dict(value))


def _frozen_collection(name: str, value: Any) -> frozenset[str]:
    """Copy a collection field into a frozenset, refusing a bare string."""
    if isinstance(value, (str, bytes)):
        raise TypeError(
            f"{name} must be a collection of strings, not a bare "
            f"{type(value).__name__}"
        )
    items = frozenset(value)
    if not all(isinstance(item, str) for item in items):
        raise TypeError(f"{name} must hold only strings")
    return items


_DEFAULT_HOOKS = AccessLogHooks()


def resolve_access_log_hooks(hooks: Any) -> AccessLogHooks:
    """
    Return the hooks a server uses, given what ``access_log_hooks()`` returned.

    ``None`` means the library defaults.

    :param hooks: The value ``access_log_hooks()`` returned
    :return: The hooks to use
    :raises TypeError: If the value is neither ``None`` nor an
        ``AccessLogHooks``
    """
    if hooks is None:
        return _DEFAULT_HOOKS
    if not isinstance(hooks, AccessLogHooks):
        raise TypeError(
            "access_log_hooks() must return an AccessLogHooks or None, not "
            f"{type(hooks).__name__}"
        )
    return hooks


def grpc_default_operation_name(method: str) -> str:
    """
    Return the default operation name of a gRPC method.

    It is the snake_case of the method segment after the last ``/``:
    ``/pkg.Service/BatchPublishEvents`` gives ``batch_publish_events``, and
    ``GetHTTPStatus`` gives ``get_http_status``.

    :param method: The full method path, ``/package.Service/Method``
    :return: The default operation name
    """
    name = method.rsplit("/", 1)[-1]
    return _CAMEL_BOUNDARY.sub("_", name).lower()


def rest_default_operation_name(route: Any) -> str | None:
    """
    Return the default operation name of a REST route, or None.

    It is the route's ``operation_id`` when that is non-empty, then its
    ``name`` when that is non-empty. FastAPI's generated ``unique_id`` is never
    used, because it carries the route's path, and so the API version, which an
    operation name must not.

    :param route: The matched route (see ``route_matching.MatchedRoute``)
    :return: The default operation name, or None when the route has neither
    """
    for attribute in ("operation_id", "name"):
        value = getattr(route, attribute, None)
        if isinstance(value, str) and value:
            return value
    return None


def reported_operation_name(default: str | None, hooks: AccessLogHooks) -> str | None:
    """Return the operation name a record reports, after any rename."""
    if default is None:
        return None
    return hooks.operation_names.get(default, default)


@dataclass(frozen=True)
class CallParams:
    """
    The ``request.params`` of a call's combined record or item records.

    :ivar items: One params mapping per record to write, in order; never empty
    :ivar indexed: True when the call unwound, so every record carries
        ``request.index`` (its position in ``items``); False for one record
        without an index
    """

    items: tuple[dict[str, Any], ...]
    indexed: bool


# What _run_extractor returns when the extractor raised.
_FAILED = object()

# Sequences that never unwind: they hold characters or bytes, not mappings.
_NOT_ITEM_SEQUENCES = (str, bytes, bytearray, memoryview)


def _run_extractor(
    extractor: ParamsExtractor,
    transport: str,
    operation: str,
    default_params: Mapping[str, Any],
    message: Any | None,
    body: bytes | None,
) -> Any:
    """Call an extractor; return what it returned, or _FAILED if it raised."""
    try:
        return extractor(
            ParamsInput(
                transport=transport,
                operation=operation,
                default_params=MappingProxyType(dict(default_params)),
                message=message,
                body=body,
            )
        )
    except Exception as exc:
        # Only the class: the message of an extractor's exception may quote
        # the very value the extractor exists to keep out.
        logger.warning(
            "The access-log params extractor for operation %r raised %s; "
            "recording empty params",
            operation,
            type(exc).__name__,
        )
        return _FAILED


def _redacted(params: Mapping[str, Any], hooks: AccessLogHooks) -> dict[str, Any]:
    """Return the params without the hooks' redacted keys."""
    return {
        key: value for key, value in params.items() if key not in hooks.redacted_params
    }


def request_params(
    hooks: AccessLogHooks,
    transport: str,
    operation: str | None,
    default_params: Mapping[str, Any],
    message: Any | None,
    *,
    body: bytes | None = None,
) -> dict[str, Any]:
    """
    Return the ``request.params`` of a stream's opening record.

    The default params pass through the operation's extractor, when the service
    registered one, and then through the redaction list, which therefore also
    applies to whatever an extractor returns. Streams never unwind, so the
    extractor must return a mapping here: a sequence, like any other
    non-mapping, gives ``{}`` and a WARNING.

    :param hooks: The service's hooks
    :param transport: ``"REST"`` or ``"gRPC"``
    :param operation: The reported operation name, or None when unknown
    :param default_params: What the library records without an extractor
    :param message: The gRPC request message, or None
    :param body: The REST request body, or None
    :return: The params to record
    """
    params: Mapping[str, Any] = default_params
    extractor = None if operation is None else hooks.params_extractors.get(operation)
    if extractor is not None:
        result = _run_extractor(
            extractor, transport, operation, default_params, message, body
        )
        if result is _FAILED:
            result = {}
        elif not isinstance(result, Mapping):
            logger.warning(
                "The access-log params extractor for operation %r returned %s, "
                "not a mapping; recording empty params",
                operation,
                type(result).__name__,
            )
            result = {}
        params = result
    return _redacted(params, hooks)


def combined_params(
    hooks: AccessLogHooks,
    transport: str,
    operation: str | None,
    default_params: Mapping[str, Any],
    message: Any | None,
    *,
    body: bytes | None = None,
) -> CallParams:
    """
    Return the ``request.params`` of a request/response call's records.

    In order:

    1. With no extractor for the operation (or no operation), one record with
       the redacted default params.
    2. When the extractor raises, one record with ``{}`` and a WARNING.
    3. A mapping gives one record with the redacted mapping.
    4. A sequence that is not a ``str``, ``bytes``, ``bytearray`` or
       ``memoryview``:

       - with no ``item_limits`` entry for the operation, one record with
         ``{}`` and a WARNING;
       - otherwise its first ``item_limits[operation]`` items are read (no
         further), and if any of them is not a mapping, one record with ``{}``
         and a WARNING naming that item's type;
       - an empty sequence gives one record with ``{}`` and no index (the
         library never records a parameter the extractor did not return);
       - otherwise one indexed record per item, each redacted.

    5. Anything else gives one record with ``{}`` and a WARNING.

    Every WARNING names the operation and, where there is one, a type or class
    name, never a value.

    :param hooks: The service's hooks
    :param transport: ``"REST"`` or ``"gRPC"``
    :param operation: The reported operation name, or None when unknown
    :param default_params: What the library records without an extractor
    :param message: The gRPC request message, or None
    :param body: The REST request body, or None
    :return: The params of each record to write
    """
    empty = CallParams(({},), indexed=False)
    extractor = None if operation is None else hooks.params_extractors.get(operation)
    if extractor is None:
        return CallParams((_redacted(default_params, hooks),), indexed=False)

    result = _run_extractor(
        extractor, transport, operation, default_params, message, body
    )
    if result is _FAILED:
        return empty
    if isinstance(result, Mapping):
        return CallParams((_redacted(result, hooks),), indexed=False)
    if isinstance(result, Sequence) and not isinstance(result, _NOT_ITEM_SEQUENCES):
        limit = hooks.item_limits.get(operation)
        if limit is None:
            logger.warning(
                "The access-log params extractor for operation %r returned a "
                "sequence, but item_limits has no entry for it; recording "
                "empty params",
                operation,
            )
            return empty
        items = list(islice(result, limit))
        for item in items:
            if not isinstance(item, Mapping):
                logger.warning(
                    "The access-log params extractor for operation %r returned "
                    "a sequence holding %s, not only mappings; recording empty "
                    "params",
                    operation,
                    type(item).__name__,
                )
                return empty
        if not items:
            return empty
        return CallParams(tuple(_redacted(item, hooks) for item in items), indexed=True)

    logger.warning(
        "The access-log params extractor for operation %r returned %s, not a "
        "mapping or a sequence of mappings; recording empty params",
        operation,
        type(result).__name__,
    )
    return empty
