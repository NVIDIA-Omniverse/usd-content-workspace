# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import contextlib
import contextvars
import json
import logging
import os
from collections.abc import Mapping
from types import MappingProxyType, SimpleNamespace

import aio_pika
import pytest
import pytest_asyncio
from opentelemetry import propagate, trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from pydantic import ValidationError

from notification_common.config.common_settings import CommonSettings, common_settings
from notification_common.config.metadata import project_name, version_number
from notification_common.permissions.models import Action
from notification_common.test_tools.mock_auth_settings import mock_auth_settings

mock_auth_settings()

#: ``logging.getLogger`` as the stdlib defines it, captured at import time --
#: before ``before_each`` patches the name for every test.
_REAL_GET_LOGGER = logging.getLogger

#: OTel's ``set_global_textmap``, captured before any test can patch it.
_REAL_SET_GLOBAL_TEXTMAP = propagate.set_global_textmap

os.environ["OMNI_EVENTS_PERMISSIONS_ENDPOINT"] = "test-permissions-endpoint"


# noinspection PyArgumentList
def validation_error():
    with pytest.raises(ValidationError) as e:
        Action()
    return e.value


@pytest.fixture(autouse=True)
def reset_environment():
    common_settings.permissions_endpoint = os.environ.get(
        "OMNI_EVENTS_PERMISSIONS_ENDPOINT", "test-permissions-endpoint"
    )
    common_settings.permissions_enabled = True
    yield
    common_settings.permissions_endpoint = os.environ.get(
        "OMNI_EVENTS_PERMISSIONS_ENDPOINT", "test-permissions-endpoint"
    )
    common_settings.permissions_enabled = True


@pytest.fixture
def real_get_logger(mocker):
    """
    Put the real ``logging.getLogger`` back so ``caplog`` captures anything.

    ``before_each`` replaces ``logging.getLogger`` with a MagicMock for every
    test, and pytest resolves the root logger through that name when it
    attaches -- and, through pytest 9.0, when it detaches -- the handler that
    backs ``caplog``. With the name mocked the handler goes onto a MagicMock
    instead of the real root, so nothing is captured and ``caplog.records``
    comes back empty. Up to pytest 9.0 the mismatched detach silently left the
    setup-phase handler on the real root, which is what these tests were
    reading; 9.1 removes it from the logger it was actually added to, and the
    reads come back empty.

    Request this alongside ``caplog`` in any test that asserts on log records.
    With it in place, ``caplog.set_level`` and ``caplog.at_level`` work too.
    """
    mocker.patch.object(logging, "getLogger", new=_REAL_GET_LOGGER)
    return _REAL_GET_LOGGER


@pytest.fixture
def mock_basic_config(mocker):
    """
    Mock ``logging.basicConfig`` so that configuring logging installs nothing.

    ``before_each`` mocks ``logging.getLogger``, so pytest's handlers do not sit
    on the real root logger, and a real ``basicConfig`` would leave its handler
    there for every later test. Read the handler that would have been installed
    from the mock's ``handlers`` keyword argument instead.
    """
    return mocker.patch.object(logging, "basicConfig")


@pytest.fixture
def make_record():
    """Build an INFO log record on the ``test`` logger through the current
    record factory."""

    def make(msg="message", exc_info=None):
        return logging.getLogRecordFactory()(
            "test", logging.INFO, __file__, 1, msg, None, exc_info
        )

    return make


@pytest.fixture
def test_token() -> str:
    return "test-auth-token"


@pytest.fixture
def setting_env(monkeypatch):
    """
    Return a callable that sets one setting through its environment variable.

    It takes a field name and the raw string value, and sets
    ``OMNI_EVENTS_<FIELD>``, which is how a deployment without a chart sets it;
    the variable is restored to its earlier state after the test. Construct the
    settings class afterwards to load the value.
    """

    def _set(field, value):
        monkeypatch.setenv(f"OMNI_EVENTS_{field.upper()}", value)

    return _set


def refused_fields(settings_class):
    """
    Construct ``settings_class``, which must fail, and return the refused fields.

    The construction must raise a ``ValidationError``, so a test fails if the
    settings load; the names returned are those of the fields it refused.
    """
    with pytest.raises(ValidationError) as error:
        settings_class()
    return [entry["loc"][0] for entry in error.value.errors()]


@pytest_asyncio.fixture(autouse=True)
async def before_each(mocker):
    """
    Some things that need to be done before each test
    """
    # This is async just so that aio-pika code doesn't raise warning
    # about no existing event loop.
    mocker.patch.object(aio_pika, "connect_robust", autospec=True)

    mocker.patch.object(logging, "getLogger")

    # Clear our function caches
    version_number.cache_clear()
    project_name.cache_clear()
    # The access_log modules are imported inside fixtures, never at the top of
    # this file: the access_log package imports the REST server, which loads
    # auth_settings, and that must wait until the module-level
    # mock_auth_settings() call has set the environment.
    from notification_common.access_log import headers

    headers.effective_header_map.cache_clear()
    # The header names already reported for an over-length value, so that each
    # test sees its own first WARNING whatever ran before it.
    headers._omitted_for_length.clear()
    # The effective forwarded-header list is cached the same way; its import
    # sits here too, so that every cache clear stays in one place.
    from notification_common.header_forwarding import forward_header_names

    forward_header_names.cache_clear()


@pytest.fixture(autouse=True)
def restore_global_textmap():
    """
    Put OTel's process-wide propagator back after every test.

    ``observability_config._setup_tracing`` replaces it, and nothing else in a
    test would undo that, so a later test would see whatever the last one set.
    The real ``set_global_textmap``, captured at import, does the restore, so a
    test that patches that name cannot turn the restore into a no-op.
    """
    saved = propagate.get_global_textmap()
    yield
    _REAL_SET_GLOBAL_TEXTMAP(saved)


#: Upper bound for a test to wait for access records that the server under test
#: writes asynchronously (a cancelled or shut-down stream's closing record).
ACCESS_RECORD_TIMEOUT_SECONDS = 5


class AccessRecordStream:
    """
    A stand-in for ``sys.stdout`` that keeps what access records write to it.

    ``write`` calls are kept verbatim, so a test can check the raw line (for a
    leaked value, say) as well as the parsed records.
    """

    def __init__(self):
        self.writes = []
        self._written = asyncio.Event()

    def write(self, text):
        self.writes.append(text)
        self._written.set()
        return len(text)

    def flush(self):
        pass

    def text(self):
        """Return everything written, as one string."""
        return "".join(self.writes)

    def lines(self):
        """Return every line written."""
        return self.text().splitlines()

    def records(self):
        """Return the ``access`` object of every record written, in order."""
        return [json.loads(line)["access"] for line in self.lines()]

    def record(self):
        """Return the one record written, failing unless there is exactly one."""
        (record,) = self.records()
        return record

    async def wait_for(self, count):
        """Wait, on the running event loop, until ``count`` records exist."""
        async with asyncio.timeout(ACCESS_RECORD_TIMEOUT_SECONDS):
            while len(self.lines()) < count:
                self._written.clear()
                await self._written.wait()
        return self.records()


@pytest.fixture
def access_records(mocker):
    """
    Capture the access records written to stdout during the test.

    The writer looks ``sys.stdout`` up on every write, through the ``sys`` name
    of ``access_log.records``; that name is replaced, for the test only, with a
    namespace whose ``stdout`` is an ``AccessRecordStream``. Replacing
    ``sys.stdout`` itself from a fixture would not hold: pytest installs its
    own capture stream again when the test's call phase starts.
    """
    from notification_common.access_log import records

    stream = AccessRecordStream()
    mocker.patch.object(records, "sys", SimpleNamespace(stdout=stream))
    return stream


class RaisingMapping(Mapping):
    """
    A mapping whose iteration raises ``RuntimeError`` quoting ``text``.

    Copying it fails part-way, so a caller that must never raise has to catch
    the error, and one that must never log a value has to leave ``text`` out.
    """

    def __init__(self, text):
        self.text = text

    def __getitem__(self, key):
        raise KeyError(key)

    def __iter__(self):
        raise RuntimeError(self.text)

    def __len__(self):
        return 1


@pytest.fixture
def access_log_enabled(mocker):
    """Turn access logs on for the test."""
    mocker.patch.object(common_settings, "access_log_enabled", True)


@pytest.fixture
def operation_filter(mocker):
    """
    Set the access-log operation filter for the test.

    Returns a callable taking the ``include`` and ``exclude`` lists, each empty
    by default. Both are patched on ``common_settings``, which the filter reads
    on every call, so the patch also takes effect between two calls.
    """

    def _configure(include=(), exclude=()):
        mocker.patch.object(
            common_settings, "access_log_include_operations", list(include)
        )
        mocker.patch.object(
            common_settings, "access_log_exclude_operations", list(exclude)
        )

    return _configure


@pytest.fixture
def access_log_headers(mocker):
    """
    Configure the access-log header map for the test.

    Returns a callable taking the field-to-header mapping. The map is read once
    and cached, so the cache is cleared after the settings change.
    """
    from notification_common.access_log.headers import effective_header_map

    def _configure(mapping):
        mocker.patch.object(common_settings, "access_log_headers", dict(mapping))
        effective_header_map.cache_clear()

    return _configure


@pytest.fixture
def logger_warnings(caplog, real_get_logger):
    """
    Return a callable that lists the WARNING messages one logger logged.

    It takes the logger's name and returns, in order, the messages of the
    records that logger emitted during the test. ``caplog`` is set to WARNING
    here, so those are the WARNING and higher records.
    """
    caplog.set_level(logging.WARNING)

    def _messages(logger_name):
        return [
            record.getMessage()
            for record in caplog.records
            if record.name == logger_name
        ]

    return _messages


@pytest.fixture
def extractor_warnings(logger_warnings):
    """
    Return a callable that lists the WARNING messages the access-log hooks logged.

    Those are the messages of ``notification_common.access_log.hooks``, where a
    params extractor that raises, or whose result is refused, is reported.
    """
    return lambda: logger_warnings("notification_common.access_log.hooks")


#: A value a handler passes to the handler-side functions, which no WARNING
#: and no record may quote.
HANDLER_API_SECRET = "sentinel-detail-value"
#: The logger of ``access_log.handler_api``, which reports a refused argument.
HANDLER_API_LOGGER = "notification_common.access_log.handler_api"
#: The logger of ``access_log.headers``, which reports a dropped header-map
#: entry and a header value omitted for its length.
HEADERS_LOGGER = "notification_common.access_log.headers"


def setting_response_detail(detail):
    """
    Return a handler action that calls ``set_response_detail(detail)``.

    The action takes any arguments, so the gRPC harnesses (which pass the
    request and the context) and the REST ones (which pass none) can run it.
    """
    from notification_common.access_log import set_response_detail

    return lambda *_args: set_response_detail(detail)


@pytest.fixture
def handler_api_warnings(logger_warnings):
    """
    Return a callable listing the WARNINGs of the handler-side functions.

    It takes the names of further loggers, such as a transport adapter's call
    module, and returns the messages of ``HANDLER_API_LOGGER`` followed by
    theirs, each logger's in order.
    """

    def _messages(*extra_loggers):
        return [
            message
            for name in (HANDLER_API_LOGGER, *extra_loggers)
            for message in logger_warnings(name)
        ]

    return _messages


#: The header that the shared header-forwarding fixtures list, and its value.
FORWARDED_HEADER = "x-request-id"
FORWARDED_VALUE = "abc"


def traceparent_of(span):
    """Return the ``traceparent`` that W3C propagation writes for ``span``."""
    span_context = span.get_span_context()
    return (
        f"00-{span_context.trace_id:032x}-{span_context.span_id:016x}-"
        f"{span_context.trace_flags:02x}"
    )


#: Captured headers holding an ``authorization``, which a capture never stores:
#: a test applies them to show that a call's own ``Authorization`` still wins.
CAPTURED_AUTHORIZATION = MappingProxyType({"authorization": "Bearer inbound"})


async def in_fresh_context(coroutine):
    """
    Run ``coroutine`` in a task with an empty context, and return that context.

    Whatever the coroutine sets in a context variable stays in the returned
    context, never in the caller's.
    """
    fresh = contextvars.Context()
    await asyncio.create_task(coroutine, context=fresh)
    return fresh


async def serve_with_captured_authorization(call):
    """
    Await ``call()`` in a fresh context whose captured headers are
    ``CAPTURED_AUTHORIZATION``, as a serving task would see them.
    """
    from notification_common import header_forwarding

    async def _serving():
        header_forwarding.set_captured_headers(CAPTURED_AUTHORIZATION)
        await call()

    await in_fresh_context(_serving())


def trace_id_sent(headers):
    """Return the trace id of the ``traceparent`` in ``headers``, or None."""
    traceparent = headers.get("traceparent")
    return None if traceparent is None else traceparent.split("-")[1]


@pytest.fixture
def forward_headers(mocker):
    """
    Configure the forwarded-header list for the test.

    Returns a callable taking what OMNI_EVENTS_FORWARD_HEADERS would hold, a
    comma-separated string or a list of names, which the real settings
    validators normalize. The effective list is read once and cached, so the
    cache is cleared after the settings change.
    """
    from notification_common import header_forwarding

    def _configure(value):
        names = CommonSettings(forward_headers=value).forward_headers
        mocker.patch.object(header_forwarding.common_settings, "forward_headers", names)
        header_forwarding.forward_header_names.cache_clear()

    return _configure


@pytest.fixture
def forwarded_header_listed(forward_headers):
    """List ``FORWARDED_HEADER``, and only it, for the test."""
    forward_headers(FORWARDED_HEADER)


@pytest.fixture
def tracing(mocker):
    """
    Pin ``common_settings.tracing_enabled`` for the test.

    Returns a callable taking a bool; ``omniverse_call_headers`` reads the
    setting on every call.
    """

    from notification_common import header_forwarding

    def _pin(enabled):
        mocker.patch.object(
            header_forwarding.common_settings, "tracing_enabled", enabled
        )

    return _pin


@pytest.fixture
def sdk_tracer():
    """A tracer from a real SDK provider, whose spans carry a valid context."""
    provider = TracerProvider()
    yield provider.get_tracer(__name__)
    provider.shutdown()


@pytest.fixture
def sdk_spans(mocker):
    """
    Turn tracing on and route ``trace.get_tracer`` to a real SDK provider.

    Returns the in-memory exporter that holds every span finished during the
    test. The global tracer provider is never replaced.
    """
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    mocker.patch.object(trace, "get_tracer", side_effect=provider.get_tracer)
    mocker.patch.object(common_settings, "tracing_enabled", True)
    yield exporter
    provider.shutdown()


def span_strings(spans):
    """
    Return every text a list of finished spans carries.

    That is each span's attribute values, each event's attribute values and
    each status description, as strings, so a test can check that a value
    reached no span.
    """
    texts = []
    for span in spans:
        texts.extend(str(value) for value in span.attributes.values())
        for event in span.events:
            texts.extend(str(value) for value in event.attributes.values())
        if span.status.description:
            texts.append(span.status.description)
    return texts


@pytest.fixture
def debug_logs(caplog, real_get_logger):
    """Capture every record at DEBUG and above, and return ``caplog``."""
    caplog.set_level(logging.DEBUG)
    return caplog


@pytest.fixture
def omniverse_call_context(forwarded_header_listed, tracing, sdk_tracer):
    """
    Return a context manager under which an Omniverse-bound call carries extras.

    Inside it, ``FORWARDED_HEADER`` is listed and applied with
    ``FORWARDED_VALUE``, tracing is on, and a real SDK span is current, which
    it yields. ``omniverse_call_headers()`` therefore returns the forwarded
    header and a ``traceparent`` there, so a client that sends neither shows
    that it does not use it.
    """
    from notification_common import header_forwarding

    tracing(True)

    @contextlib.contextmanager
    def _enter():
        with header_forwarding.use_forwarded_headers(
            {FORWARDED_HEADER: FORWARDED_VALUE}
        ):
            with sdk_tracer.start_as_current_span("serving") as span:
                yield span

    return _enter


#: The principal that ``OmniverseServices``'s user-info service answers with.
SERVICES_PRINCIPAL = "user-from-user-info"
#: The caller's token, which a user-info request carries as its own.
CALLER_TOKEN = "caller-token"
#: The token that a test's own permission checks carry as theirs.
SERVICE_TOKEN = "service-token"


class _Answer:
    """
    One response of ``OmniverseServices``, usable as an ``async with`` target.

    It offers what the user-info decoder and the permission client read: a
    ``raise_for_status`` that passes, a body streamed by ``iter_chunked`` with
    no ``content_length``, and ``json()``.
    """

    def __init__(self, body):
        self._body = body
        self.content_length = None
        self.content = SimpleNamespace(iter_chunked=self._iter_chunked)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        return None

    def raise_for_status(self):
        return None

    async def _iter_chunked(self, _size):
        yield json.dumps(self._body).encode()

    async def json(self):
        return self._body


class OmniverseServices:
    """
    A stand-in for the shared aiohttp session, answering two Omniverse services.

    A ``get`` is the user-info service's ``/users/me`` and answers
    ``SERVICES_PRINCIPAL``; a ``request`` is a permission check and answers
    allow. The headers of every request are kept, in order, per service.
    """

    def __init__(self):
        self.user_info_headers = []
        self.permission_headers = []

    def get(self, _url, headers=None, **_kwargs):
        self.user_info_headers.append(dict(headers or {}))
        return _Answer({"id": SERVICES_PRINCIPAL})

    def request(self, _method, _url, headers=None, **_kwargs):
        self.permission_headers.append(dict(headers or {}))
        return _Answer({"decision": "allow"})


@pytest.fixture
def omniverse_services(mocker):
    """
    Authenticate through the user-info service, answered by an in-memory stub.

    The ``auth_settings`` that authentication reads is switched to the
    ``userInfoService`` principal source, so ``get_interceptors`` installs the
    authentication interceptor and every token resolves through
    ``user_info_service_decoder``; the shared session is an
    ``OmniverseServices``, which this returns.

    The settings are patched on the instances those modules hold, not looked
    up again here: ``tests/config`` reloads the settings module, after which a
    fresh import would return a different instance.
    """
    from notification_common.auth import principal_id
    from notification_common.auth.auth_tokens import (
        token_decoder,
        user_info_service_decoder,
    )
    from notification_common.auth.principal_source import PrincipalSource
    from notification_common.http_client.http_client import http_client
    from notification_common.interceptors import interceptors

    held = {
        id(module.auth_settings): module.auth_settings
        for module in (
            principal_id,
            token_decoder,
            user_info_service_decoder,
            interceptors,
        )
    }
    for settings in held.values():
        mocker.patch.object(
            settings, "principal_source", PrincipalSource.USER_INFO_SERVICE
        )
        mocker.patch.object(
            settings, "user_info_service_uri", "https://user-info.example.com"
        )
    services = OmniverseServices()
    mocker.patch.object(http_client, "session", new=services)
    return services


async def check_permission(token):
    """Make one permission check through nc's client, with ``token``."""
    from notification_common.permissions.models import (
        AuthorizationRequest,
        Principal,
        Resource,
    )
    from notification_common.permissions.permissions_http_client import authorize

    await authorize(
        AuthorizationRequest(
            principal=Principal(sub=SERVICES_PRINCIPAL, info=None),
            action=Action(service="tags", name="get"),
            resource=Resource(id="Astronaut.usd", type="File"),
            token=token,
        )
    )
