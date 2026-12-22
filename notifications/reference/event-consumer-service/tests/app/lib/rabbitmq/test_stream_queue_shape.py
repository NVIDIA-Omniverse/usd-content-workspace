# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from app.config import settings
from app.lib.rabbitmq.stream_queue_shape import stream_queue_arguments


class TestStreamQueueArguments:
    def test_a_non_durable_queue_is_an_explicitly_classic_queue_with_the_ttl(
        self, mocker
    ):
        """
        The exact match rejects a missing ``x-queue-type``: a quorum-default
        vhost would then make the queue a quorum queue, and the
        ``event-queue-limits`` policy would put max-length and drop-head on it.
        """
        mocker.patch.object(settings.settings, "non_durable_queue_ttl_seconds", 37)

        assert stream_queue_arguments(durable=False) == {
            "x-queue-type": "classic",
            "x-expires": 37000,
        }

    def test_a_durable_queue_is_a_quorum_queue_with_the_dead_letter_exchange(
        self, mocker
    ):
        mocker.patch.object(settings.settings, "dead_letter_exchange_name", "dlx-a")
        mocker.patch.object(settings.settings, "dead_letter_routing_key", "dlk-b")

        assert stream_queue_arguments(durable=True) == {
            "x-queue-type": "quorum",
            "x-dead-letter-exchange": "dlx-a",
            "x-dead-letter-routing-key": "dlk-b",
        }
