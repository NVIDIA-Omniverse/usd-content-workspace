# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Modules that took log lines over from another module keep that module's logger.

Operators and the docs filter the logs on a logger's name, so a log line that
moves to a new module keeps the name it was emitted under. The receiving module
binds its logger to the origin's logger name, not to ``__name__``. That name is
whatever the origin binds, which need not be the origin's dotted module name.
This module pins each such binding: a module that receives log lines moved out
of another module, and binds that module's logger name, adds a row here. The
origin module itself gets no row.
"""

import pytest

from app.grpc import dead_lettered_events_rpc, non_durable_events_rpc
from app.lib.permissions.storage_permissions import cache_writer_registry, storage_api
from app.lib.rabbitmq import (
    consumer_lifecycle,
    consumer_liveness,
    dead_letter_actions,
    delayed_ack_loop,
    delivery_authorization,
    durable_consume,
    durable_update,
)
from public_scripts import queue_policy_competitors, queue_policy_target

#: Each module that binds a borrowed logger, with the origin's logger name.
BORROWED_LOGGER_NAMES = [
    (non_durable_events_rpc, "app.grpc.event_consumer_servicer"),
    (dead_lettered_events_rpc, "app.grpc.event_consumer_servicer"),
    (queue_policy_target, "apply_queue_policy"),
    (queue_policy_competitors, "apply_queue_policy"),
    (durable_consume, "app.lib.rabbitmq.durable_queue_consumer"),
    (durable_update, "app.lib.rabbitmq.durable_queue_consumer"),
    (consumer_liveness, "app.lib.rabbitmq.rabbitmq_base"),
    (consumer_lifecycle, "app.lib.rabbitmq.rabbitmq_base"),
    (delivery_authorization, "app.lib.rabbitmq.rabbitmq_base"),
    (delayed_ack_loop, "app.lib.rabbitmq.rabbitmq_base"),
    (dead_letter_actions, "app.lib.rabbitmq.dead_letter_consumer"),
    (cache_writer_registry, "app.lib.permissions.storage_permissions.cache_writer"),
    (storage_api, "app.lib.permissions.storage_permissions.storage_permissions_cache"),
]


class TestBorrowedLoggerName:
    """
    A module that took over another module's log lines binds that module's
    logger name.
    """

    @pytest.mark.parametrize(
        ("module", "origin_name"),
        BORROWED_LOGGER_NAMES,
        ids=[module.__name__ for module, _ in BORROWED_LOGGER_NAMES],
    )
    def test_the_logger_keeps_the_origin_name(self, module, origin_name):
        assert module.logger.name == origin_name
