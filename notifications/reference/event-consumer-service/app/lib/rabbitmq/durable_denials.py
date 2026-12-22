# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The operator-visible signal for durable events that authorization refuses.

When permissions are enabled, every delivery on a durable queue is checked
against the consuming principal's grants. A refused event is acked, which
removes it from the queue for good; granting the permission later does not
bring it back. This module makes those refusals visible. It changes no
authorization decision, and nothing in it runs while permissions are off.

Two parts, both started per consume stream by ``DurableQueueConsumer``:

- :class:`DurableDenialReporter` counts every refused event in
  ``durable_queue.events_denied_total`` and writes a debounced log line per
  stream, event type and reason.
- :func:`check_storage_grants` runs in the background when the stream opens
  and warns when the principal lacks a storage permission the queue's filters
  need. It reads the queue's bindings through the RabbitMQ management API, so
  it runs only while the ``rabbitmq_management_enabled`` switch is on. A
  check that completes, or whose bindings read fails in a way asking again
  cannot change, is not repeated for the same queue and principal on the pod
  for ten minutes; one that fails otherwise or is cancelled first is run
  again by the next connect. It counts
  ``durable_queue.consume_grant_gaps_total`` once per missing action, so that
  counter counts completed checks, not streams. It never refuses or delays
  the stream.

Neither ever names a resource: refused events are reported by type only, so
no folder path reaches a log line or a label.
"""

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from notification_common.config.common_settings import common_settings
from notification_common.rabbitmq import routing
from notification_common.storage.event_types import STORAGE_EVENTS
from notification_common.observability import safe_exceptions

from app.config import settings
from app.lib.observability.durable_authorization_metrics import (
    durable_authorization_metrics,
)
from app.lib.permissions import permissions
from app.lib.permissions.permissions import DurableDenialReason
from app.lib.rabbitmq.management_api import (
    ManagementApiReadError,
    get_check_read_slots,
    read_queue_binding_keys,
)

logger = logging.getLogger(__name__)

# How often, at most, a stream writes a line per event type and reason.
_REPORT_WINDOW_SECONDS = 60.0

# The event type label and log value of an ``unclassified`` refusal. Its real
# type is not used, so it cannot grow the label set.
UNCLASSIFIED_EVENT_TYPE_LABEL = "other"

# Refusals that can be filtering the deployment intends, logged at INFO rather
# than WARNING: configured permissions are checked per resource, so a queue
# whose filters are broader than its principal's per-resource grants refuses
# some events by design.
_INFO_REASONS = frozenset({DurableDenialReason.CONFIGURED_PERMISSION_DENIED})

# The connect-time check runs at most once per (queue id, principal) per pod in
# this many seconds, and the record of checks already run holds at most this
# many pairs.
_GRANT_CHECK_TTL_SECONDS = 600.0
_GRANT_CHECK_MAX_ENTRIES = 4096


@dataclass
class _KeyState:
    """Debounce state of one (event type label, reason) key in one stream."""

    # The action the principal lacks, or None when no single action explains
    # the refusal. Fixed by the key, so it is stored once.
    action: str | None
    # The reporter clock's time of this key's last line; None before its first.
    last_emitted: float | None = None
    # Refusals recorded since the last line and not yet in any line.
    pending: int = 0


class DurableDenialReporter:
    """
    Report the durable events one consume stream's authorization refuses.

    ``record`` is the stream's ``on_denied`` callback: the consume loop calls
    it with the event type of each refused event, after the skip-ack that
    removed the event from the queue succeeded.

    Every call increments ``durable_queue.events_denied_total``; the counter is
    never debounced. The log line is, per (event type, reason) key:

    - The first refusal of a key, and the first one after its window has
      passed, is logged at once and carries every refusal not yet logged.
    - Refusals inside the window are held, and a timer logs them when the
      window ends, at most once every ``_REPORT_WINDOW_SECONDS``.
    - ``close()`` at stream end logs whatever is still held.

    So each refusal is in exactly one line's ``dropped_events``.
    ``period_seconds`` is the time since the key's previous line, and 0 on its
    first. ``configured_permission_denied`` lines are INFO; every other reason
    is WARNING.

    The event type reported, in the counter's label, the log line and the key,
    is the type the decision was made on, as
    ``permissions.authorization_event_type`` reads it: a refused event
    published as a spelling variant of a storage or configured event type
    (differing in case or in leading and trailing dots) is reported as that
    type. An event type refused as ``unclassified`` is reported as ``other``.

    The state is one entry per key, and only an event type that names a
    storage event type or a type with a configured permission can be refused,
    so it is bounded by the same figure as the counter's labels. It belongs to
    the stream and is freed with it; nothing is shared across streams. An
    abrupt process kill loses only the held count of each key's last window
    from the log; the counter has already counted it.

    Neither ``record`` nor ``close`` raises: a failure inside them is logged at
    DEBUG and dropped, so reporting can never end a stream.

    :param queue_id: The client-facing id of the queue being consumed.
    :param principal: The consuming principal, as resolved for the stream.
    :param clock: The monotonic clock the windows are measured with. Tests
        inject one; the timer itself runs on the event loop's clock.
    """

    def __init__(
        self,
        queue_id: str,
        principal: str,
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._queue_id = queue_id
        self._principal = principal
        self._clock = clock
        self._keys: dict[tuple[str, DurableDenialReason], _KeyState] = {}
        # At most one timer, set for the earliest window that ends with
        # refusals held.
        self._timer: asyncio.TimerHandle | None = None
        self._timer_due: float | None = None
        self._closed = False

    def record(self, event_type: str | None) -> None:
        """
        Report one refused event. Never raises.

        After ``close()`` a refusal is logged at once in its own line and no
        timer is set, so it is still counted and logged exactly once.

        :param event_type: The refused event's ``event_type``, as published.
            It is reported as the type the decision was made on.
        """
        try:
            self._record(event_type)
        except Exception as exc:
            safe_exceptions.log_exception(
                logger,
                logging.DEBUG,
                "Could not report a refused durable event for queue %s",
                self._queue_id,
                exc=exc,
            )

    def flush_due(self) -> None:
        """
        Log every key whose window has ended and that holds refusals, then set
        the timer for the earliest window still holding some.

        The timer calls this when it fires; tests call it directly.
        """
        now = self._clock()
        next_due: float | None = None
        for key, state in self._keys.items():
            if state.pending == 0 or state.last_emitted is None:
                continue
            due = state.last_emitted + _REPORT_WINDOW_SECONDS
            if now >= due:
                self._emit(key, state, now)
            elif next_due is None or due < next_due:
                next_due = due

        if next_due is not None and not self._closed:
            self._schedule(next_due)

    def close(self) -> None:
        """
        Cancel the timer and log every refusal still held. Idempotent; never
        raises.

        The durable consumer calls it in the stream's ``finally``, after the
        consume loop has closed, so it runs on every way a stream ends.
        """
        if self._closed:
            return
        self._closed = True
        try:
            self._cancel_timer()
            now = self._clock()
            for key, state in self._keys.items():
                if state.pending > 0:
                    self._emit(key, state, now)
        except Exception as exc:
            safe_exceptions.log_exception(
                logger,
                logging.DEBUG,
                "Could not flush refused durable events for queue %s",
                self._queue_id,
                exc=exc,
            )

    def _record(self, event_type: str | None) -> None:
        reason, action = permissions.durable_denial_cause(event_type)
        if reason is DurableDenialReason.UNCLASSIFIED or event_type is None:
            label = UNCLASSIFIED_EVENT_TYPE_LABEL
        else:
            # The type the decision was made on, not the published spelling:
            # every spelling routing treats as one storage or configured type
            # shares one label and one debounce key, which keeps the label set
            # bounded.
            label = permissions.authorization_event_type(event_type)
        durable_authorization_metrics.record_event_denied(label, reason.value)

        key = (label, reason)
        state = self._keys.get(key)
        if state is None:
            state = self._keys[key] = _KeyState(action=action)

        state.pending += 1
        now = self._clock()
        if (
            self._closed
            or state.last_emitted is None
            or now - state.last_emitted >= _REPORT_WINDOW_SECONDS
        ):
            self._emit(key, state, now)
        else:
            self._schedule(state.last_emitted + _REPORT_WINDOW_SECONDS)

    def _emit(
        self, key: tuple[str, DurableDenialReason], state: _KeyState, now: float
    ) -> None:
        """Log the refusals ``state`` holds and start its next window."""
        label, reason = key
        dropped = state.pending
        period = 0.0 if state.last_emitted is None else now - state.last_emitted
        # The state moves on before the line is written, so a refusal is never
        # carried into a second line.
        state.pending = 0
        state.last_emitted = now

        action = state.action or "none"
        period_seconds = round(period)
        logger.log(
            logging.INFO if reason in _INFO_REASONS else logging.WARNING,
            "Durable queue events dropped by authorization: queue_id=%s "
            "principal=%s event_type=%s reason=%s action=%s dropped_events=%d "
            "period_seconds=%d",
            self._queue_id,
            self._principal,
            label,
            reason.value,
            action,
            dropped,
            period_seconds,
            extra={
                "queue_id": self._queue_id,
                "principal": self._principal,
                "event_type": label,
                "reason": reason.value,
                "action": action,
                "dropped_events": dropped,
                "period_seconds": period_seconds,
            },
        )

    def _schedule(self, due: float) -> None:
        """
        Make sure a timer fires no later than ``due`` (reporter clock time).

        Without a running event loop no timer is set; ``close()`` still logs
        what is held.
        """
        if self._timer is not None and self._timer_due is not None:
            if self._timer_due <= due:
                return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._cancel_timer()
        self._timer_due = due
        delay = max(due - self._clock(), 0.0)
        self._timer = loop.call_later(delay, self._on_timer)

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = None
        self._timer_due = None

    def _on_timer(self) -> None:
        self._timer = None
        self._timer_due = None
        try:
            self.flush_due()
        except Exception as exc:
            safe_exceptions.log_exception(
                logger,
                logging.DEBUG,
                "Could not flush refused durable events for queue %s",
                self._queue_id,
                exc=exc,
            )


class GrantCheckDedup:
    """
    The (queue id, principal) pairs whose connect-time check is running or
    has completed on this pod, each kept for a TTL.

    A pair is claimed when its check starts and released if the check ends
    without settling (see ``check_storage_grants``), so the pairs held are
    the checks in flight and the checks that settled within the TTL.

    A plain bounded structure: an ``OrderedDict`` in claim order, with expired
    pairs pruned from the front on every claim and the oldest pair evicted
    when it is full. It holds no asyncio primitive, so it is not tied to any
    event loop.

    :param ttl_seconds: How long a claimed pair suppresses another check.
    :param max_entries: The most pairs held at once.
    :param clock: The monotonic clock the TTL is measured with.
    """

    def __init__(
        self,
        ttl_seconds: float = _GRANT_CHECK_TTL_SECONDS,
        max_entries: int = _GRANT_CHECK_MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._claimed: OrderedDict[tuple[str, str], float] = OrderedDict()

    def claim(self, queue_id: str, principal: str) -> bool:
        """
        Claim the pair for a check.

        :return: True when no unexpired claim holds the pair, which is then
            claimed now; False when the check should be skipped.
        """
        now = self._clock()
        self._prune(now)
        key = (queue_id, principal)
        if key in self._claimed:
            return False

        self._claimed[key] = now
        while len(self._claimed) > self._max_entries:
            self._claimed.popitem(last=False)
        return True

    def release(self, queue_id: str, principal: str) -> None:
        """
        Drop the pair's claim, so the next connect for it runs the check.
        Does nothing when the pair holds no claim.
        """
        self._claimed.pop((queue_id, principal), None)

    def clear(self) -> None:
        """Forget every claim."""
        self._claimed.clear()

    def __len__(self) -> int:
        return len(self._claimed)

    def _prune(self, now: float) -> None:
        # Claims are inserted in time order, and a pair is claimed again only
        # after its claim has expired or been released, when it is re-inserted
        # as the newest. So the expired claims are exactly a run at the front.
        while self._claimed:
            claimed_at = next(iter(self._claimed.values()))
            if now - claimed_at < self._ttl_seconds:
                return
            self._claimed.popitem(last=False)


# The pod's record of running and settled connect-time checks. Read at call
# time, so a test can replace it or call ``reset_grant_check_dedup``.
grant_check_dedup = GrantCheckDedup()


def reset_grant_check_dedup() -> None:
    """Forget every connect-time check this pod has running or settled."""
    grant_check_dedup.clear()


async def check_storage_grants(queue_id: str, queue_name: str, principal: str) -> None:
    """
    Warn when a durable consumer lacks a storage permission its queue's
    filters need. Warn only: it never refuses, delays or ends the stream.

    The durable consumer starts it as a background task when a stream opens
    and cancels it when the stream ends. It does nothing unless the
    ``rabbitmq_management_enabled`` switch is on and permissions are enabled,
    the same flag the per-event check reads. With the switch off it returns
    at once: before the dedup claim, before any permission-service query and
    before a read slot is taken, with no log line. Without the queue's
    bindings it cannot tell whether a missing grant matters to the queue, so
    it is skipped whole rather than warning on every missing grant.
    :class:`DurableDenialReporter` still reports every refused event.

    A check that settles runs at most once per (queue id, principal) per pod
    every ``_GRANT_CHECK_TTL_SECONDS``. The pair is claimed in
    :data:`grant_check_dedup` before the first await, so a reconnect skips the
    check entirely while another check for the pair is running, and for the
    rest of the TTL once one has settled. A check settles when it reaches a
    verdict -- every grant was held, or the bindings were read and compared,
    whether or not a WARNING followed -- or when the bindings read fails in a
    way asking again cannot change (a ``ManagementApiReadError`` whose
    ``transient`` is False: for example a 401, 403 or 404, a listing that is
    not a JSON array, or an unparseable AMQP URI). Repeating those would only
    repeat the reader's ERROR line and a pointless broker request on every
    connect. Any other ending -- a transient read failure after its retry, a
    permissions-service failure, any other exception, or the stream ending
    and cancelling the check first -- releases the claim, so the next connect
    for the pair runs it again and the warning is not lost for the TTL.

    The bindings read goes through the management API module's own small
    connection pool (``dedicated_pool=True``), so the checks hold up neither
    the authorization and token calls nor UpdateDurableQueue's reads, which
    use the service's shared HTTP session. Before the read starts, a check
    takes one of ``_MAX_CONNECTIONS`` slots (``get_check_read_slots``), so it
    always finds a free connection and the read's 3 s per-attempt bound
    covers only the broker exchange. However many checks start at once, the
    rest wait for a slot with no time limit; a check whose stream ends while
    it waits is cancelled there, releasing its claim.

    Grants come first. For each distinct durable storage action it asks
    ``permissions.can_consume_durable_storage_action(action)``, the helper the
    per-event check also goes through, so the two cannot ask different
    questions and share one cached answer. When every grant is held it
    stops there, with no broker read. Otherwise it reads the queue's bindings
    through the management API (``read_queue_binding_keys``). A storage event
    type is needed when a binding key equals its no-resource routing key or
    starts with that key and a ``.``, which covers no-resource, EQ,
    STARTS_WITH_GREEDY and STARTS_WITH_LAZY filters. For each missing action
    some needed type depends on, it logs one WARNING and counts one
    ``durable_queue.consume_grant_gaps_total``. A queue whose filters select no
    storage type logs nothing.

    A check that cannot finish -- the permissions service raised, the bindings
    could not be read (``ManagementApiReadError``), or anything else -- logs
    one DEBUG line naming the queue and the exception class and counts
    nothing; whether it keeps its claim is decided as above. The management
    API reader's own WARNING on a retry and ERROR on a 401, 403 or 404 still
    fire. ``asyncio.CancelledError`` releases the claim and propagates.

    Known false positive: routing keys hash each dot-separated part, so an
    event type that extends a storage type with more dot-separated parts has
    binding keys that look like that storage type's keys with a resource. Such
    a queue is read as needing the storage type, and a WARNING is logged only
    if that grant is also missing.

    :param queue_id: The client-facing id of the queue being consumed.
    :param queue_name: The queue's broker name, as the management API knows it.
    :param principal: The consuming principal, as resolved for the stream.
    """
    if not settings.settings.rabbitmq_management_enabled:
        return

    if not common_settings.permissions_enabled:
        return

    dedup = grant_check_dedup
    if not dedup.claim(queue_id, principal):
        return

    # Whether the claim stands: a verdict, or a read failure asking again
    # cannot change. Anything else lets the next connect try again.
    settled = False
    try:
        await _check_storage_grants(queue_id, queue_name, principal)
        settled = True
    except ManagementApiReadError as exc:
        settled = not exc.transient
        _log_unfinished_check(queue_id, exc)
    except Exception as exc:
        _log_unfinished_check(queue_id, exc)
    finally:
        if not settled:
            dedup.release(queue_id, principal)


def _log_unfinished_check(queue_id: str, exc: Exception) -> None:
    logger.debug(
        "Connect-time storage permission check for durable queue %s did not "
        "finish: %s",
        queue_id,
        type(exc).__name__,
    )


async def _check_storage_grants(queue_id: str, queue_name: str, principal: str):
    missing = [
        action
        for action in _durable_storage_actions()
        if not await permissions.can_consume_durable_storage_action(action)
    ]
    if not missing:
        return

    # Wait for a slot before the read starts, so its time bound covers only
    # the broker exchange; cancelling the stream cancels this wait too.
    async with get_check_read_slots():
        binding_keys = await read_queue_binding_keys(queue_name, dedicated_pool=True)
    needed = _storage_types_selected_by(binding_keys)

    for action in missing:
        event_types = [
            event_type
            for event_type in needed
            if permissions.durable_storage_action(event_type) == action
        ]
        if not event_types:
            continue

        joined = ",".join(event_types)
        logger.warning(
            "Durable queue consumer lacks a storage permission its filters "
            "need: queue_id=%s principal=%s action=%s event_types=%s",
            queue_id,
            principal,
            action,
            joined,
            extra={
                "queue_id": queue_id,
                "principal": principal,
                "action": action,
                "event_types": joined,
            },
        )
        durable_authorization_metrics.record_grant_gap(action)


def _durable_storage_actions() -> list[str]:
    """The distinct actions that authorize durable storage events, in order."""
    actions = (permissions.durable_storage_action(t) for t in STORAGE_EVENTS)
    return list(dict.fromkeys(action for action in actions if action is not None))


def _storage_types_selected_by(binding_keys: Iterable[str]) -> list[str]:
    """The storage event types some binding key routes to the queue."""
    keys = list(binding_keys)
    selected = []
    for event_type in STORAGE_EVENTS:
        prefix = routing.routing_key(event_type, "")
        if any(key == prefix or key.startswith(f"{prefix}.") for key in keys):
            selected.append(event_type)
    return selected
