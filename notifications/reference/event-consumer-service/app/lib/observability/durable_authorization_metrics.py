# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from opentelemetry import metrics
from opentelemetry.metrics import Counter

from notification_common.config.common_settings import common_settings
from notification_common.config.metadata import project_name


class DurableAuthorizationMetrics:
    """
    Telemetry for durable events that per-event authorization refuses.

    A refused durable event is acked, so it leaves the queue for good; these
    counters are how an operator sees that it happened. Two counters:

    - ``durable_queue.events_denied_total`` counts every refused durable event
      whose skip-ack succeeded, labelled by ``event_type`` and ``reason`` (a
      ``DurableDenialReason`` value). It is not debounced: the log line that
      reports the same refusals is, and this counter is the exact figure.
    - ``durable_queue.consume_grant_gaps_total`` counts connect-time checks
      that found the consuming principal lacks a storage action the queue's
      filters need, once per missing action, labelled by ``action``. Only a
      check that completes is counted, and a completed check is not repeated
      for the same queue and principal on a pod for ten minutes, so this is
      not a count of streams: a reconnect inside that time adds nothing, and
      one check can add one per storage action.

    The label sets are bounded. Only an event type that names a storage event
    type or a type with a configured permission can be refused (every other
    type is allowed). The reporter writes the type it names rather than the
    published spelling, so every spelling that routing treats as one type
    shares one label, and it writes ``other`` as the event type of an
    ``unclassified`` refusal. So ``event_type`` takes at most
    ``len(STORAGE_EVENTS)`` plus the number of configured event permissions
    plus one values. ``action`` takes
    one value per distinct durable storage action. No principal, queue or
    resource is ever a label.
    """

    def __init__(self):
        if not common_settings.metrics_enabled:
            return

        self.meter = metrics.get_meter_provider().get_meter(project_name())

        self._events_denied: Counter = self.meter.create_counter(
            "durable_queue.events_denied_total",
            unit="{event}",
            description=(
                "Durable queue events refused by per-event authorization and "
                "acked, which removes them from the queue"
            ),
        )
        self._grant_gaps: Counter = self.meter.create_counter(
            "durable_queue.consume_grant_gaps_total",
            unit="{check}",
            description=(
                "Durable consume connect-time checks (at most one per queue and "
                "principal per pod every ten minutes) that found the principal "
                "lacks a storage permission the queue's filters need, counted "
                "once per missing action"
            ),
        )

    def record_event_denied(self, event_type: str, reason: str) -> None:
        """
        Count one refused durable event.

        :param event_type: The event type label: the storage or configured
            event type the refused event's type names, or ``other`` for an
            ``unclassified`` refusal.
        :param reason: The ``DurableDenialReason`` value.
        """
        if not common_settings.metrics_enabled:
            return

        self._events_denied.add(1, {"event_type": event_type, "reason": reason})

    def record_grant_gap(self, action: str) -> None:
        """
        Count one storage action that a connect-time check found the
        consuming principal lacks while the queue's filters need it. A check
        that finds several missing actions calls this once for each.

        :param action: The storage action the principal does not hold.
        """
        if not common_settings.metrics_enabled:
            return

        self._grant_gaps.add(1, {"action": action})


durable_authorization_metrics = DurableAuthorizationMetrics()
