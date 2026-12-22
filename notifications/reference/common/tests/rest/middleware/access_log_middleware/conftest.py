# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import inspect
import json

import pytest
import pytest_asyncio
from fastapi import Depends
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field
from starlette.responses import PlainTextResponse, Response

from notification_common.access_log import AccessLogHooks
from notification_common.errors.errors import BadRequestError, UnprocessableError
from notification_common.rest.middleware import access_log_middleware
from notification_common.rest.notification_rest_server import NotificationRestServer
from tests.rest.conftest import (
    RESOURCE_PATH,
    SSE_MEDIA_TYPE,
)

ITEM_TEMPLATE = "/api/v1/items/{item_id}"
THING_TEMPLATE = "/api/v1/things/{tid}"
UNPROCESSABLE_PATH = "/api/v1/unprocessable"
FAILING_PATH = "/api/v1/failing"
FEED_PATH = "/api/v1/feed"
HANGING_FEED_PATH = "/api/v1/hanging-feed"
SLOW_PATH = "/api/v1/slow"
SUBSCRIBE_PATH = "/api/v1/subscribe"
PLAIN_PATH = "/plain"
CHANNEL_POOL_PATH = "/metrics/channel-pool"
BATCH_PATH = "/api/v1/batch"
REJECTED_BATCH_PATH = "/api/v1/batch/rejected"
FAILING_BATCH_PATH = "/api/v1/batch/failing"
UNCAPPED_BATCH_PATH = "/api/v1/batch/uncapped"
STREAMED_BATCH_PATH = "/api/v1/batch/streamed"
SLOW_BATCH_PATH = "/api/v1/batch/slow"
BATCH_FEED_PATH = "/api/v1/batch/feed"
# Routes whose handler runs the app's ``inside`` action (see ``_Inside``).
INSIDE_PATH = "/api/v1/inside"
INSIDE_SYNC_PATH = "/api/v1/inside/sync"
INSIDE_FEED_PATH = "/api/v1/inside/feed"
INSIDE_BATCH_PATH = "/api/v1/batch/inside"

#: The most events a capped batch route accepts, and the ``item_limits`` entry
#: of every ``BATCH_OPERATIONS`` entry and of ``get_feed``, whose event-stream
#: extractor returns a sequence but never unwinds.
BATCH_CAP = 3
#: The ``kind`` of each event of a test batch, in order.
KINDS = "abcde"
#: The headers of a test batch request, whose body is sent as raw bytes.
JSON_HEADERS = {"content-type": "application/json"}
#: The default operation names of the batch routes that ``batch_hooks`` unwinds.
#: ``batch_feed`` is left out on purpose: it is an event stream, which never
#: unwinds, and the test of its body handoff installs its own extractor.
BATCH_OPERATIONS = (
    "batch_publish",
    "batch_reject",
    "batch_fail",
    "batch_uncapped",
    "batch_stream",
    "batch_slow",
    "batch_inside",
)
#: The message a 413 layer records.
TOO_LARGE_MESSAGE = "request body too large"


class _Event(BaseModel):
    kind: str


class _Batch(BaseModel):
    """A batch request body, capped at ``BATCH_CAP`` events."""

    events: list[_Event] = Field(max_length=BATCH_CAP)


class _UncappedBatch(BaseModel):
    events: list[_Event]


def _batch_body(count):
    """Return the exact JSON body of a batch of ``count`` events."""
    return json.dumps({"events": [{"kind": kind} for kind in KINDS[:count]]}).encode()


def _event_items(params_input):
    """A batch extractor: one item per event, read from the REST body."""
    return [
        {"kind": event["kind"]} for event in json.loads(params_input.body)["events"]
    ]


def _filter_groups(filter_groups: str | None = None):
    """A sub-dependency that declares a query parameter, as consumer routes may."""
    return filter_groups


class _Inside:
    """
    What the ``INSIDE_*`` routes run inside their handler, set by a test.

    ``action`` is called with no argument in the handler (in its worker thread,
    for ``INSIDE_SYNC_PATH``); the async routes await an awaitable it returns.
    A ``Response`` it returns is the route's response; anything else answers
    ``{}``. Unset, the routes answer ``{}`` (or one event, for the feed).
    """

    def __init__(self):
        self.action = None

    def run(self):
        return None if self.action is None else self.action()

    async def run_async(self):
        result = self.run()
        if inspect.isawaitable(result):
            result = await result
        return result


def _response_or_empty(result):
    """Return ``result`` when it is a ``Response``, else an empty JSON body."""
    return result if isinstance(result, Response) else {}


def _add_inside_routes(app, inside):
    """Add the ``INSIDE_*`` routes, which run ``inside.action``."""

    @app.get(INSIDE_PATH)
    async def get_inside():
        return _response_or_empty(await inside.run_async())

    @app.get(INSIDE_SYNC_PATH)
    def get_inside_sync():
        return _response_or_empty(inside.run())

    @app.get(INSIDE_FEED_PATH)
    async def get_inside_feed():
        await inside.run_async()
        return StreamingResponse(iter([b"data: one\n\n"]), media_type=SSE_MEDIA_TYPE)

    @app.post(INSIDE_BATCH_PATH)
    async def batch_inside(batch: _Batch):
        return _response_or_empty(await inside.run_async())


def _add_routes(app, hanging):
    """Add the routes these tests call to a ``create_app`` application."""

    @app.get(ITEM_TEMPLATE)
    def get_item(item_id: int, q: str | None = None):
        return {"item_id": item_id}

    @app.get(THING_TEMPLATE, operation_id="getThing")
    def get_thing(tid: str):
        return {"tid": tid}

    @app.get(UNPROCESSABLE_PATH)
    def get_unprocessable():
        raise UnprocessableError("cannot process")

    @app.get(FAILING_PATH)
    def get_failing():
        raise RuntimeError("handler failure")

    @app.get(FEED_PATH)
    def get_feed(topic: str):
        return StreamingResponse(iter([b"data: one\n\n"]), media_type=SSE_MEDIA_TYPE)

    @app.get(HANGING_FEED_PATH)
    def get_hanging_feed():
        return StreamingResponse(hanging.feed(), media_type=SSE_MEDIA_TYPE)

    @app.get(SLOW_PATH)
    async def get_slow():
        await hanging.wait()

    @app.get(SUBSCRIBE_PATH)
    def subscribe(
        reconnect_token: str | None = None,
        groups: str | None = Depends(_filter_groups),
    ):
        return {}

    @app.get(CHANNEL_POOL_PATH)
    def get_channel_pool():
        return {}

    @app.post(BATCH_PATH)
    def batch_publish(batch: _Batch):
        return {}

    @app.post(REJECTED_BATCH_PATH)
    def batch_reject(batch: _Batch):
        raise BadRequestError("bad batch")

    @app.post(FAILING_BATCH_PATH)
    def batch_fail(batch: _Batch):
        raise RuntimeError("handler failure")

    @app.post(UNCAPPED_BATCH_PATH)
    def batch_uncapped(batch: _UncappedBatch):
        return {}

    @app.post(STREAMED_BATCH_PATH)
    def batch_stream(batch: _Batch):
        return StreamingResponse(
            iter([b"one\n", b"two\n"]), media_type="application/x-ndjson"
        )

    @app.post(BATCH_FEED_PATH)
    def batch_feed(batch: _Batch):
        return StreamingResponse(iter([b"data: one\n\n"]), media_type=SSE_MEDIA_TYPE)

    @app.post(SLOW_BATCH_PATH)
    async def batch_slow(batch: _Batch):
        await hanging.wait()

    async def plain(request):
        return PlainTextResponse("plain")

    app.router.add_route(PLAIN_PATH, plain)


class _Hanging:
    """Handler bodies that never finish; ``entered`` is set once ``wait`` starts."""

    def __init__(self):
        self.entered = asyncio.Event()

    async def feed(self):
        yield b"data: one\n\n"
        await asyncio.Event().wait()

    async def wait(self):
        self.entered.set()
        await asyncio.Event().wait()


@pytest.fixture
def access_app(make_rest_app, access_log_enabled, mocker):
    """
    Build a ``create_app`` application with these tests' routes, access logs on.

    Returns a callable; ``hooks`` become what ``access_log_hooks()`` returns,
    and any other keyword goes to ``make_rest_app``. The returned app carries
    its ``_Hanging`` handlers as ``app.hanging``, and the ``_Inside`` its
    ``INSIDE_*`` routes run as ``app.inside``.
    """

    def _build(hooks=None, **kwargs):
        if hooks is not None:
            mocker.patch.object(
                NotificationRestServer, "access_log_hooks", return_value=hooks
            )
        app = make_rest_app(**kwargs)
        app.hanging = _Hanging()
        app.inside = _Inside()
        _add_routes(app, app.hanging)
        _add_inside_routes(app, app.inside)
        return app

    return _build


@pytest.fixture
def client(access_app):
    """A ``TestClient`` of an ``access_app`` with the default hooks."""
    return TestClient(access_app())


@pytest.fixture
def batch_extractor(mocker):
    """A spy on ``_event_items``, the extractor of every batch operation."""
    return mocker.Mock(side_effect=_event_items)


@pytest.fixture
def batch_hooks(batch_extractor):
    """Hooks that unwind every ``BATCH_OPERATIONS`` entry, capped at ``BATCH_CAP``."""
    return AccessLogHooks(
        params_extractors=dict.fromkeys(BATCH_OPERATIONS, batch_extractor),
        item_limits=dict.fromkeys(BATCH_OPERATIONS, BATCH_CAP),
    )


def _rest_record(endpoint, operation=None, request=None, response=None):
    """Return the expected ``access`` object of a REST record."""
    record = {"transport": "REST"}
    if operation is not None:
        record["operation"] = operation
    record["endpoint"] = endpoint
    if request is not None:
        record["request"] = request
    if response is not None:
        record["response"] = response
    return record


class _ReceiveProbe:
    """A pure-ASGI middleware that keeps the ``receive`` each request is given."""

    def __init__(self, app, seen):
        self.app = app
        self.seen = seen

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            self.seen.append(receive)
        await self.app(scope, receive, send)


class AsgiHarness:
    """
    Call an application's ASGI interface directly, as uvicorn would.

    ``receive`` returns the request body (``body``, empty unless a test sets
    it) in one message, or, when ``body`` is a list of chunks, one
    ``more_body`` message per chunk; after it, ``receive`` waits for ever, as
    it does while a client stays connected. ``sent`` keeps every message sent, and
    ``records_at_start`` the number of access records written when the
    response started. ``capturing_at_start`` is whether the access-log layer
    was still capturing the body of the last request ``start`` began when its
    response start reached ``send``, and stays None for a request without
    access-log state or one the operation filter dropped. ``fail_start_with``
    and ``fail_body_with`` make ``send`` raise on the response start and on a
    non-empty body chunk. ``start`` keeps each request's scope in ``scopes``
    and the exact ``receive`` callable it passed in ``server_receive``.
    """

    def __init__(self, app, access_records):
        self.app = app
        self._access_records = access_records
        self.sent = []
        self.records_at_start = None
        self.capturing_at_start = None
        self.body_sent = asyncio.Event()
        self.body = b""
        self.fail_start_with = None
        self.fail_body_with = None
        self.tasks = []
        self.scopes = []
        self.server_receive = None
        self._messages = None

    def scope(self, path, method="GET"):
        headers = [(b"host", b"testserver")]
        if self.body:
            headers.append((b"content-type", b"application/json"))
        return {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
        }

    async def receive(self):
        if self._messages is None:
            chunks = self.body if isinstance(self.body, list) else [self.body]
            self._messages = [
                {
                    "type": "http.request",
                    "body": chunk,
                    "more_body": position < len(chunks) - 1,
                }
                for position, chunk in enumerate(chunks)
            ]
        if self._messages:
            return self._messages.pop(0)
        await asyncio.Event().wait()

    async def send(self, message):
        if message["type"] == "http.response.start":
            self.records_at_start = len(self._access_records.lines())
            call = (
                self.scopes[-1].get(access_log_middleware._STATE_KEY)
                if self.scopes
                else None
            )
            if isinstance(call, access_log_middleware._RestCall):
                self.capturing_at_start = call.capturing
            if self.fail_start_with is not None:
                raise self.fail_start_with
        if message["type"] == "http.response.body" and message.get("body"):
            if self.fail_body_with is not None:
                raise self.fail_body_with
            self.body_sent.set()
        self.sent.append(message)

    def start(self, path, method="GET"):
        """Start the request as a task and return it."""
        scope = self.scope(path, method)
        self.scopes.append(scope)
        self.server_receive = self.receive
        task = asyncio.create_task(self.app(scope, self.server_receive, self.send))
        self.tasks.append(task)
        return task


@pytest_asyncio.fixture
async def make_asgi(access_records):
    """
    Return a callable that wraps an application in an ``AsgiHarness``.

    A request task still running when the test ends is cancelled and awaited.
    """
    harnesses = []

    def _make(app):
        harness = AsgiHarness(app, access_records)
        harnesses.append(harness)
        return harness

    yield _make

    tasks = [task for harness in harnesses for task in harness.tasks]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture
def asgi(access_app, make_asgi):
    """An ``AsgiHarness`` around an ``access_app`` with the default hooks."""
    return make_asgi(access_app())


def _http_scope(app, path=RESOURCE_PATH):
    """Return the scope of a GET request that no access-log layer has seen."""
    return {
        "type": "http",
        "method": "GET",
        "path": path,
        "root_path": "",
        "headers": [],
        "query_string": b"",
        "app": app,
    }
