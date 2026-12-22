# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Common test functions for Event Consumer Service gRPC smoke tests."""

import logging
import time

import grpc
from utils import generate_queue_id, smoke_tests_timeout, timeout_grpc_call

logger = logging.getLogger(__name__)

# Wall-clock budget shared by every retry helper below. A rolling upgrade
# can leave the proxy routing to a pod whose servers have already stopped,
# or whose address no longer answers at all, until that pod is deleted.
# The bound is wall-clock rather than attempt-count so that one
# persistently failing call costs about a minute whatever
# SMOKE_TESTS_TIMEOUT is set to.
_RETRY_SECONDS = 60
_RETRY_DELAY = 2

# Statuses a unary call is retried on. UNAVAILABLE is how a call the proxy
# could not deliver comes back. DEADLINE_EXCEEDED is how it comes back
# when the proxy's connect to a pod that has already gone is still pending
# at the per-call deadline: the proxy's connect timeout can be longer than
# that deadline, so the proxy never gets to retry the call elsewhere.
_UNARY_RETRY_CODES = (
    grpc.StatusCode.UNAVAILABLE,
    grpc.StatusCode.DEADLINE_EXCEEDED,
)

# Statuses a stream open is retried on: UNAVAILABLE and DEADLINE_EXCEEDED
# as above, and RESOURCE_EXHAUSTED, the capacity refusal the API contract
# tells clients to answer by reconnecting.
_STREAM_RETRY_CODES = (
    grpc.StatusCode.UNAVAILABLE,
    grpc.StatusCode.DEADLINE_EXCEEDED,
    grpc.StatusCode.RESOURCE_EXHAUSTED,
)

# How long a stream that has nothing to send yet must stay open to count
# as admitted. A refusal the service or the proxy decides at once -- a
# refused connection, a capacity refusal, an unknown queue -- ends the
# stream within milliseconds; see stays_open for what this cannot show.
_STREAM_SETTLE_SECONDS = 2


def _wait_out_retry_budget(deadline, last_error, operation):
    """Sleep before the next attempt, or raise once the budget is spent."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AssertionError(
            f"Consumer gRPC {operation} still failing after the "
            f"{_RETRY_SECONDS}s retry budget. Last failure: {last_error}"
        ) from last_error
    logger.info(
        "Consumer gRPC %s failed with %s. Retrying, %.0fs of the %ss budget left...",
        operation,
        last_error.code().name,
        remaining,
        _RETRY_SECONDS,
    )
    time.sleep(min(_RETRY_DELAY, remaining))


def retry_unary_grpc(grpc_func, *args, not_found_after_retry_ok=False, **kwargs):
    """Call a unary gRPC method, retrying transient failures, and return its result.

    Retries only the statuses in ``_UNARY_RETRY_CODES``: UNAVAILABLE, and
    DEADLINE_EXCEEDED. Any other RpcError -- INVALID_ARGUMENT or NOT_FOUND,
    say -- is raised at once rather than being retried for a minute and
    then reported as a timeout.

    Retrying is safe here because every caller tolerates a replay, not
    because the request is known to be undelivered. A terminating pod can
    accept an RPC, process it, and then tear the connection down mid-drain
    before the response is read, which the client sees as UNAVAILABLE
    exactly as it sees a call that never arrived; and a DEADLINE_EXCEEDED
    says only that no response came in time, not that no work was done.
    The callers tolerate that: create supplies its own queue_id and is
    therefore ensure-exists, and update resolves to RabbitMQ bind / unbind
    calls that are idempotent. Delete is the outlier -- a replayed delete
    whose first attempt actually succeeded comes back NOT_FOUND -- so it
    opts in to ``not_found_after_retry_ok``. Do not route a call that
    tolerates neither through this helper.

    ``not_found_after_retry_ok`` takes effect ONLY once at least one retry
    has happened, and then treats NOT_FOUND as success by returning None.
    A NOT_FOUND on the first attempt is still raised, so a genuinely wrong
    queue_id stays a real failure.

    The budget is wall-clock (``_RETRY_SECONDS``); exhausting it raises an
    AssertionError naming the budget and the last failure.
    """
    deadline = time.monotonic() + _RETRY_SECONDS
    retried = False
    while True:
        try:
            return grpc_func(*args, **kwargs)
        except grpc.RpcError as e:
            if (
                retried
                and not_found_after_retry_ok
                and e.code() == grpc.StatusCode.NOT_FOUND
            ):
                logger.info(
                    "Consumer gRPC call returned NOT_FOUND after a retry. "
                    "Treating an earlier attempt as having succeeded."
                )
                return None
            if e.code() not in _UNARY_RETRY_CODES:
                raise
            _wait_out_retry_budget(deadline, e, "call")
        retried = True


def open_stream_grpc(open_stream, confirm):
    """Open a streaming call, confirm it, and return ``(stream, confirmation)``.

    A streaming call returns at once and its status surfaces only when the
    stream is read, so the retry has to cover the read as well as the call:
    ``open_stream`` makes the call, ``confirm`` reads from the stream it
    returns, and both run inside the retry. A status in
    ``_STREAM_RETRY_CODES`` cancels the stream and opens a new one; any
    other RpcError is raised at once. Replaying is safe because opening a
    consume stream has no effect beyond the stream itself.

    The budget is wall-clock (``_RETRY_SECONDS``); exhausting it raises an
    AssertionError naming the budget and the last failure.
    """
    deadline = time.monotonic() + _RETRY_SECONDS
    while True:
        stream = open_stream()
        try:
            return stream, confirm(stream)
        except grpc.RpcError as e:
            stream.cancel()
            if e.code() not in _STREAM_RETRY_CODES:
                raise
            _wait_out_retry_budget(deadline, e, "stream open")


def first_response(stream):
    """Confirm a stream by reading its first message; return it, or None."""
    return next(stream, None)


def stays_open(stream):
    """Confirm a stream that sends nothing until an event arrives.

    Waits for the stream to end, for ``_STREAM_SETTLE_SECONDS`` capped at
    half the per-call timeout so the call's own deadline cannot end it
    first. One that ended with a status raises that status; one that ended
    cleanly fails, since a consume stream does not end on its own.

    A stream still open by then is taken as admitted, which shows only
    that no refusal arrived within the window. A stream the proxy is still
    connecting upstream, or one whose admission takes longer than the
    window, also passes.
    """
    settle_seconds = min(_STREAM_SETTLE_SECONDS, smoke_tests_timeout() / 2)
    try:
        error = stream.exception(timeout=settle_seconds)
    except grpc.FutureTimeoutError:
        return None
    if error is not None:
        raise error
    raise AssertionError("The consume stream ended before any event arrived")


def hold_request_stream_open(first_request, release):
    """Yield ``first_request``, then keep the request side open until released.

    A real consumer keeps its side of a bidirectional stream open to send
    acks; a generator that simply returned would half-close the call.
    ``release`` is a ``threading.Event`` the caller sets when it is done,
    so the thread gRPC reads the requests on is not left blocked.
    """
    yield first_request
    release.wait()


def _storage_created_group(resource_base_url, filter_type_name):
    """One omni.storage.created filter group on ``resource_base_url``.

    ``filter_type_name`` names a ``ResourceFilter.FilterType`` value, such as
    ``FILTER_TYPE_STARTS_WITH_LAZY``.
    """
    from nvidia.omniverse.notifications.consumer.v1beta import event_consumer_pb2

    fg = event_consumer_pb2.FilterGroup(event_type="omni.storage.created")
    fg.filters.append(
        event_consumer_pb2.ResourceFilter(
            filter_type=event_consumer_pb2.ResourceFilter.FilterType.Value(
                filter_type_name
            ),
            resource_id=resource_base_url,
        )
    )
    return fg


def add_filters(request, resource_base_url):
    """Add filter_groups for omni.storage.created to the request."""
    request.filter_groups.append(
        _storage_created_group(resource_base_url, "FILTER_TYPE_STARTS_WITH_LAZY")
    )


def create_durable_queue_grpc(stub, grpc_metadata, resource_base_url):
    """Create a durable queue via gRPC and return its queue_id.

    Retries an UNAVAILABLE or DEADLINE_EXCEEDED within the shared retry
    budget, which is what a call routed to a pod that is shutting down
    during a rolling upgrade comes back as. The call supplies its own
    queue_id so the retry is ensure-exists rather than a second queue: a
    repeat with an id already in use returns that existing queue with
    created=false.
    """
    from nvidia.omniverse.notifications.consumer.v1beta import event_consumer_pb2

    queue_id = generate_queue_id()
    req = event_consumer_pb2.CreateDurableQueueRequest(queue_id=queue_id)
    add_filters(req, resource_base_url)
    response = retry_unary_grpc(
        timeout_grpc_call, stub.CreateDurableQueue, req, metadata=grpc_metadata
    )
    return response.queue_id


def delete_durable_queue_grpc(grpc_metadata, stub, queue_id):
    """Delete a durable queue via gRPC.

    Retries an UNAVAILABLE or DEADLINE_EXCEEDED within the shared retry
    budget, as create does.
    Delete is the one caller a replay is not naturally idempotent for: if
    the first attempt reached the application and only its response was
    lost, the replay finds the queue already gone, so a NOT_FOUND after a
    retry is accepted as success.
    """
    from nvidia.omniverse.notifications.consumer.v1beta import event_consumer_pb2

    req = event_consumer_pb2.DeleteDurableQueueRequest(queue_id=queue_id)
    # NOT_FOUND only counts as success after a retry; on the first attempt
    # it still raises, so a wrong queue_id remains a real failure.
    retry_unary_grpc(
        timeout_grpc_call,
        stub.DeleteDurableQueue,
        req,
        metadata=grpc_metadata,
        not_found_after_retry_ok=True,
    )


def update_durable_queue_grpc(stub, grpc_metadata, queue_id, resource_base_url):
    """Change a durable queue's filters (lazy -> greedy) via gRPC.

    Sends the queue's current filters, the lazy filter ``add_filters`` gave
    create, as ``current_filter_groups``, and the greedy filter as the new set,
    so the call passes in either mode of the service's RabbitMQ management API
    switch. With the switch off the service diffs the two; with it on it reads
    the queue's current bindings from the broker's management API, which this
    call then exercises end to end, and ignores ``current_filter_groups``.

    Retries an UNAVAILABLE or DEADLINE_EXCEEDED within the shared retry
    budget, as create and delete do.
    """
    from nvidia.omniverse.notifications.consumer.v1beta import event_consumer_pb2

    req = event_consumer_pb2.UpdateDurableQueueRequest(
        queue_id=queue_id,
        current_filter_groups=[
            _storage_created_group(resource_base_url, "FILTER_TYPE_STARTS_WITH_LAZY")
        ],
        new_filter_groups=[
            _storage_created_group(resource_base_url, "FILTER_TYPE_STARTS_WITH_GREEDY")
        ],
    )
    retry_unary_grpc(
        timeout_grpc_call, stub.UpdateDurableQueue, req, metadata=grpc_metadata
    )
