# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Render exceptions into telemetry without their text.

**The rule.** A sink that renders an exception of unknown origin -- a log line,
a span's ``exception`` event or status description, an access record --
records the exception's class plus a description the code wrote, never
``str(e)``, and keeps the traceback's frames. An exception's text routinely
quotes what caused it: a request value (``int('<value>')``), a backend response
body, a URL, a name. Telemetry must never carry names, email addresses,
profile data, credentials or payloads, so a generic sink cannot render that
text. Customer-facing responses are not telemetry and do not change.

**The message-safe contract.** The text of a few classes is written by code
that keeps it telemetry-safe, so it is rendered:

- ``NotificationBaseException``: the raising code writes both the client and
  the internal message, and the class docstring forbids names, email
  addresses, profile data, credentials, payloads and paths that name a user in
  either;
- ``PermissionClientError``: nc raises it with fixed texts, or with validation
  locations and pydantic messages only;
- ``grpc.aio.AbortError``: grpc's fixed "Locally aborted.".

Every other exception is described by its class, plus what a code-authored
rule allows: a ``pydantic.ValidationError`` gives its locations and error
types, an ``aiohttp.ClientResponseError`` its HTTP status and an exception
group its sub-exception classes.

**The functions.** ``describe_exception`` decides what an exception may say,
and ``safe_traceback`` decides how a chain renders. Every sink routes through
them: ``log_exception`` for log records, ``record_exception`` for spans,
``log_before_retry`` for tenacity retry warnings, ``WithholdExceptionText`` for
third-party loggers whose calls nc cannot edit, and
``log_unhandled_loop_exception`` for the asyncio loop. None of them raises
because an exception renders badly.
"""

import logging
import traceback
from asyncio import AbstractEventLoop
from typing import Any, Callable

import aiohttp
import grpc
from opentelemetry import trace
from opentelemetry.semconv.attributes.exception_attributes import (
    EXCEPTION_MESSAGE,
    EXCEPTION_STACKTRACE,
    EXCEPTION_TYPE,
)
from pydantic import ValidationError

from notification_common.errors.errors import NotificationBaseException
from notification_common.permissions.models import PermissionClientError

logger = logging.getLogger(__name__)

# The closed set of classes whose text is rendered. See the module docstring
# for why each one's text is telemetry-safe.
_MESSAGE_SAFE = (NotificationBaseException, PermissionClientError, grpc.aio.AbortError)

# A validation failure lists at most this many locations.
_MAX_VALIDATION_ERRORS = 10

# An exception group names at most this many sub-exception classes.
_MAX_GROUP_MEMBERS = 15

# The separators traceback.format_exception writes between chained exceptions.
_CAUSE_SEPARATOR = (
    "\nThe above exception was the direct cause of the following exception:\n\n"
)
_CONTEXT_SEPARATOR = (
    "\nDuring handling of the above exception, another exception occurred:\n\n"
)
_TRACEBACK_HEADER = "Traceback (most recent call last):\n"


def describe_exception(exc: BaseException) -> str:
    """
    Return a one-line description of an exception that is safe for telemetry.

    - A ``NotificationBaseException`` gives ``str(exc)``, which is
      ``"<Class>: <client message>[ - <internal message>]"``.
    - A ``PermissionClientError`` or ``grpc.aio.AbortError`` gives
      ``"<Class>: <text>"``, or ``"<Class>"`` when its text is empty.
    - A ``pydantic.ValidationError`` gives
      ``"ValidationError (<loc>: <type>; ...)"``: each error's location, its
      parts joined by ``.``, and its error type, for at most 10 errors, then
      ``"; and <n> more"``. It never includes pydantic's ``msg``, which a
      custom validator can make quote the input, or the input itself.
    - An ``aiohttp.ClientResponseError`` gives ``"<Class> (HTTP <status>)"``,
      never its message, URL or headers.
    - An exception group gives ``"<Class> (<n> sub-exceptions: A, B, ...)"``,
      naming at most 15 sub-exception classes.
    - Every other exception gives its class name.

    It never raises: if rendering fails (a ``__str__`` that raises, say), the
    class name is returned.

    :param exc: The exception to describe
    :return: The description, on one line
    """
    try:
        return _describe(exc)
    except Exception:
        return type(exc).__name__


def _describe(exc: BaseException) -> str:
    name = type(exc).__name__
    if isinstance(exc, NotificationBaseException):
        # Its __str__ already names the class.
        return str(exc)
    if isinstance(exc, _MESSAGE_SAFE):
        text = str(exc)
        return f"{name}: {text}" if text else name
    if isinstance(exc, ValidationError):
        return _describe_validation_error(name, exc)
    if isinstance(exc, aiohttp.ClientResponseError):
        return f"{name} (HTTP {exc.status})"
    if isinstance(exc, BaseExceptionGroup):
        return _describe_group(name, exc)
    return name


def _describe_validation_error(name: str, exc: ValidationError) -> str:
    errors = exc.errors(include_input=False, include_url=False, include_context=False)
    if not errors:
        return name
    entries = []
    for error in errors[:_MAX_VALIDATION_ERRORS]:
        location = ".".join(str(part) for part in error["loc"])
        entries.append(f"{location}: {error['type']}" if location else error["type"])
    description = "; ".join(entries)
    remaining = len(errors) - _MAX_VALIDATION_ERRORS
    if remaining > 0:
        description += f"; and {remaining} more"
    return f"{name} ({description})"


def _describe_group(name: str, exc: BaseExceptionGroup) -> str:
    members = exc.exceptions
    classes = ", ".join(
        type(member).__name__ for member in members[:_MAX_GROUP_MEMBERS]
    )
    remaining = len(members) - _MAX_GROUP_MEMBERS
    if remaining > 0:
        classes += f", and {remaining} more"
    return f"{name} ({len(members)} sub-exceptions: {classes})"


def safe_traceback(exc: BaseException) -> str:
    """
    Return the exception's traceback with every exception's text withheld.

    The result is shaped like ``traceback.format_exception(exc)``, joined into
    one string without a trailing newline, as ``logging`` formats a traceback:
    the same ``Traceback (most recent call last):`` header, the same chain
    separators, and every frame (file, line, function and source line). Each
    exception's last line is ``describe_exception`` of it, never its text.

    The chain follows ``__cause__``, else ``__context__`` unless
    ``__suppress_context__`` is set, renders the oldest exception first, and
    stops at an exception it has already rendered, so a cycle terminates. It
    never renders ``__notes__``, frame locals, a ``SyntaxError``'s source text,
    or the frames of an exception group's sub-exceptions.

    It never raises: if rendering fails, ``describe_exception(exc)`` is
    returned.

    :param exc: The exception to render
    :return: The traceback, frames included, without exception text
    """
    try:
        return _render_chain(exc)
    except Exception:
        return describe_exception(exc)


def _render_chain(exc: BaseException) -> str:
    # Each link pairs an exception with the separator that is written between
    # it and the exception it caused (None for the newest).
    links: list[tuple[BaseException, str | None]] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    separator: str | None = None
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        links.append((current, separator))
        if current.__cause__ is not None:
            current, separator = current.__cause__, _CAUSE_SEPARATOR
        elif current.__context__ is not None and not current.__suppress_context__:
            current, separator = current.__context__, _CONTEXT_SEPARATOR
        else:
            current = None

    parts: list[str] = []
    for link, link_separator in reversed(links):
        if link.__traceback__ is not None:
            parts.append(_TRACEBACK_HEADER)
            parts.extend(traceback.format_tb(link.__traceback__))
        parts.append(describe_exception(link) + "\n")
        if link_separator is not None:
            parts.append(link_separator)
    return "".join(parts).removesuffix("\n")


def log_exception(
    logger: logging.Logger, level: int, msg: str, *args: Any, exc: BaseException
) -> None:
    """
    Log ``msg % args`` with ``safe_traceback(exc)`` as the record's traceback.

    The record's ``exc_info`` is unset and its ``exc_text`` is the safe
    traceback, so any ``logging.Formatter``-based handler, and both of nc's
    formats, put it where a traceback goes: the JSON ``exception`` key, or the
    lines after a text record. The record names the caller of this function in
    ``funcName``, ``pathname`` and ``lineno``, as a direct logger call would.
    Nothing is rendered when the logger is not enabled for ``level``.

    The message and its arguments are the caller's: pass
    ``describe_exception(exc)`` rather than the exception itself.

    :param logger: A real ``logging.Logger``
    :param level: The record's level, such as ``logging.ERROR``
    :param msg: The message format
    :param args: The message arguments
    :param exc: The exception whose traceback the record carries
    """
    if not logger.isEnabledFor(level):
        return
    fn, lno, func, _ = logger.findCaller(False, 2)
    record = logger.makeRecord(logger.name, level, fn, lno, msg, args, None, func)
    record.exc_text = safe_traceback(exc)
    logger.handle(record)


def record_exception(span: trace.Span, exc: BaseException) -> None:
    """
    Record an exception on a span without its text.

    The span gets one ``exception`` event whose ``exception.message`` is
    ``describe_exception(exc)`` and whose ``exception.stacktrace`` is
    ``safe_traceback(exc)``. ``exception.type`` stays the SDK's
    module-qualified class name. These attributes take precedence over the
    ones the SDK computes, as the OpenTelemetry specification says caller
    attributes do. Nothing is recorded on a span that is not recording.

    It never raises because an exception renders badly. The SDK's
    ``record_exception`` calls ``str(exc)`` before it applies these
    attributes, so an exception whose ``__str__`` raises would escape it; in
    that case the span gets an ``exception`` event with the class and the
    safe traceback only (``exception.type``, an ``exception.message`` equal to
    the class name, and ``exception.stacktrace``) instead.

    :param span: The span to record the exception on
    :param exc: The exception to record
    """
    if span is None or not span.is_recording():
        return
    try:
        span.record_exception(
            exc,
            attributes={
                EXCEPTION_MESSAGE: describe_exception(exc),
                EXCEPTION_STACKTRACE: safe_traceback(exc),
            },
        )
    except Exception:
        _record_class_only(span, exc)


def _record_class_only(span: trace.Span, exc: BaseException) -> None:
    """
    Add an ``exception`` event with the class and the safe traceback only.

    It never raises.
    """
    try:
        cls = type(exc)
        module = cls.__module__
        qualname = cls.__qualname__
        exception_type = (
            f"{module}.{qualname}" if module and module != "builtins" else qualname
        )
        span.add_event(
            "exception",
            attributes={
                EXCEPTION_TYPE: exception_type,
                EXCEPTION_MESSAGE: cls.__name__,
                EXCEPTION_STACKTRACE: safe_traceback(exc),
            },
        )
    except Exception:
        pass


def log_before_retry(logger: logging.Logger, level: int) -> Callable[[Any], None]:
    """
    Return a tenacity ``before_sleep`` callback that logs without exception text.

    Each retry logs ``"Retrying <function> in <sleep> seconds after
    <description>"``, with the function's ``__qualname__`` and
    ``describe_exception`` of the attempt's exception. A retried result is
    logged as "after a retried result", without the value. Use it in place of
    tenacity's ``before_sleep_log``, which renders the exception's text.

    :param logger: The logger to write to
    :param level: The level of each record, such as ``logging.WARNING``
    :return: The callback
    """

    def log_it(retry_state: Any) -> None:
        outcome = retry_state.outcome
        if outcome is not None and outcome.failed:
            reason = describe_exception(outcome.exception())
        else:
            reason = "a retried result"
        name = getattr(retry_state.fn, "__qualname__", "<unknown>")
        next_action = retry_state.next_action
        sleep = next_action.sleep if next_action is not None else 0.0
        logger.log(level, "Retrying %s in %.3g seconds after %s", name, sleep, reason)

    return log_it


class WithholdExceptionText(logging.Filter):
    """
    Replace a record's exception information with ``safe_traceback``.

    When a record carries an exception in ``exc_info``, the filter sets
    ``exc_text`` to its safe traceback and clears ``exc_info``, so formatters
    render the frames without the exception's text. It never drops a record.
    Attach it to a third-party logger whose calls nc cannot edit; a filter on a
    logger applies to the records logged on that logger itself, not to its
    children's.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        exc_info = record.exc_info
        if isinstance(exc_info, tuple) and isinstance(exc_info[1], BaseException):
            record.exc_text = safe_traceback(exc_info[1])
            record.exc_info = None
        return True


def log_unhandled_loop_exception(
    loop: AbstractEventLoop, context: dict[str, Any]
) -> None:
    """
    Log an exception no code handled, as an asyncio loop exception handler.

    With an exception in ``context``, it logs one ERROR record naming the
    exception's description, with its safe traceback. It never renders
    ``context["message"]`` or the ``future``, ``task`` or ``handle`` in the
    context: asyncio's own texts embed the task's ``repr()``, which holds the
    exception's ``repr()``, and the callback's arguments. A context without an
    exception is passed to ``loop.default_exception_handler``.

    ``start_servers`` installs it when the loop has no handler of its own.

    :param loop: The event loop
    :param context: The loop's exception context
    """
    exc = context.get("exception")
    if not isinstance(exc, BaseException):
        loop.default_exception_handler(context)
        return
    log_exception(
        logger,
        logging.ERROR,
        "An exception that no code handled reached the event loop: %s",
        describe_exception(exc),
        exc=exc,
    )
