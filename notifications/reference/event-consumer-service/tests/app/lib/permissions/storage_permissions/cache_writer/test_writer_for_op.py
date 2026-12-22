# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for how ``writer_for_op()`` counts and logs a write-through Op that
finds no writer.
"""

from __future__ import annotations

import logging

import pytest

from app.lib.permissions.storage_permissions import cache_writer as cache_writer_module
from app.lib.permissions.storage_permissions import cache_writer_registry
from app.lib.permissions.storage_permissions.cache_writer import CacheWriter
from app.lib.permissions.storage_permissions.cache_writer_registry import (
    writer_for_op,
    register_writer,
    reset_active_queue_id,
    set_active_queue_id,
)
from tests.fixtures.reconnect_token import RECONNECT_TOKEN
from tests.app.lib.permissions.storage_permissions.cache_writer.samples import (
    SCOPE,
    skip_records,
)

# Every test here starts with both one-time WARNINGs unspent -- the unbound
# skip's and the abandoned-Ops stop's -- and restores the flags afterwards.
# Across this package, tests reach an unbound skip and stop writers whose
# drain times out with Ops still held, and both flags are process-global. A
# module-level ``pytestmark`` marks only its own module, so every module in
# the package repeats it.
pytestmark = pytest.mark.usefixtures("unwarned", "abandoned_unwarned")


# The ``unbound`` / ``bound_unregistered`` binding fixtures, the indirect
# ``binding`` selector, ``isolated_registry``, ``unwarned`` and the
# ``redis_enabled`` / ``redis_disabled`` switches live in the parent directory's
# conftest.py (``storage_permissions/``). ``CACHE_SCOPE`` there is ``SCOPE`` here.


@pytest.fixture
def bound_registered(mock_redis_client, isolated_registry):
    """Bind ``SCOPE`` and register a real writer for it; yields that writer."""
    w = CacheWriter(SCOPE)
    register_writer(w)
    token = set_active_queue_id(SCOPE)
    try:
        yield w
    finally:
        reset_active_queue_id(token)


class TestWriterForOpSkipCounting:
    """
    With Redis enabled, every ``None`` from ``writer_for_op()`` is one Op
    that never reached a writer, and it is counted in ``cache_writer.skips``
    with a reason an operator can alert on: ``unbound`` is always a defect,
    ``unregistered`` is usually a benign cleanup race.
    """

    pytestmark = pytest.mark.asyncio

    async def test_unbound_records_one_unbound_skip(
        self, redis_enabled, metrics, isolated_registry, unbound
    ):
        writer_for_op()

        metrics.record_skip.assert_called_once_with("unbound", None)

    async def test_unregistered_records_one_unregistered_skip_naming_the_queue_ref(
        self, redis_enabled, metrics, bound_unregistered
    ):
        writer_for_op()

        metrics.record_skip.assert_called_once_with("unregistered", SCOPE.queue_ref)

    async def test_unregistered_skip_reference_is_not_the_scope_key(
        self, redis_enabled, metrics, bound_unregistered
    ):
        writer_for_op()

        assert metrics.record_skip.call_args.args[1] != SCOPE.key

    async def test_unregistered_skip_reference_does_not_embed_the_token(
        self, redis_enabled, metrics, bound_unregistered
    ):
        writer_for_op()

        assert RECONNECT_TOKEN not in str(metrics.record_skip.call_args)

    async def test_registered_writer_records_no_skip(
        self, redis_enabled, metrics, bound_registered
    ):
        writer_for_op()

        metrics.record_skip.assert_not_called()

    @pytest.mark.parametrize(
        "binding", ["unbound", "bound_unregistered"], indirect=True
    )
    async def test_each_call_records_its_own_skip(
        self, redis_enabled, metrics, isolated_registry, binding
    ):
        # One call per Op is the contract the call sites rely on, so two
        # skipped Ops must count as two -- and for `unbound`, the one-time
        # WARNING demotes only the log line, never the count.
        writer_for_op()
        writer_for_op()

        assert metrics.record_skip.call_count == 2

    @pytest.mark.parametrize(
        "binding", ["unbound", "bound_unregistered", "bound_registered"], indirect=True
    )
    async def test_redis_disabled_records_nothing_under_any_binding(
        self, redis_disabled, metrics, isolated_registry, binding
    ):
        writer_for_op()

        metrics.record_skip.assert_not_called()

    @pytest.mark.parametrize(
        "binding", ["unbound", "bound_unregistered"], indirect=True
    )
    async def test_redis_disabled_returns_none_under_any_binding(
        self, redis_disabled, metrics, isolated_registry, binding
    ):
        # The registered-and-bound case is
        # TestCacheWriterContextPlumbing's redis-disabled test.
        assert writer_for_op() is None


class TestWriterForOpSkipLog:
    """
    Each skip also logs exactly one line from the cache_writer logger. It
    names the stream by the scope's redacted ``queue_ref`` and never by the
    scope key, which embeds the reconnect token. The first ``unbound`` skip
    in the process logs at WARNING, because it is always a defect; every
    other skip logs at DEBUG.
    """

    pytestmark = pytest.mark.asyncio

    @pytest.fixture(autouse=True)
    def debug_logs(self, caplog):
        caplog.set_level(logging.DEBUG, logger=cache_writer_module.__name__)

    @pytest.mark.parametrize(
        "binding", ["unbound", "bound_unregistered"], indirect=True
    )
    async def test_one_record_per_skip(
        self, redis_enabled, metrics, isolated_registry, caplog, binding
    ):
        writer_for_op()

        assert len(skip_records(caplog)) == 1

    async def test_registered_writer_logs_nothing(
        self, redis_enabled, metrics, bound_registered, caplog
    ):
        writer_for_op()

        assert skip_records(caplog) == []

    async def test_redis_disabled_logs_nothing(
        self, redis_disabled, metrics, bound_unregistered, caplog
    ):
        writer_for_op()

        assert skip_records(caplog) == []

    async def test_unregistered_record_carries_the_scope_queue_ref(
        self, redis_enabled, metrics, bound_unregistered, caplog
    ):
        writer_for_op()

        (record,) = skip_records(caplog)
        assert record.queue_ref == SCOPE.queue_ref

    async def test_unregistered_record_carries_the_reason(
        self, redis_enabled, metrics, bound_unregistered, caplog
    ):
        writer_for_op()

        (record,) = skip_records(caplog)
        assert record.reason == "unregistered"

    async def test_unbound_record_has_no_queue_ref_field(
        self, redis_enabled, metrics, isolated_registry, unbound, caplog
    ):
        writer_for_op()

        (record,) = skip_records(caplog)
        assert not hasattr(record, "queue_ref")

    async def test_unbound_record_carries_the_reason(
        self, redis_enabled, metrics, isolated_registry, unbound, caplog
    ):
        writer_for_op()

        (record,) = skip_records(caplog)
        assert record.reason == "unbound"

    async def test_unregistered_message_carries_the_reason_and_queue_ref(
        self, redis_enabled, metrics, bound_unregistered, caplog
    ):
        # The log formatters write no record extras, so the values have to
        # be in the message to reach a log sink.
        writer_for_op()

        (record,) = skip_records(caplog)
        assert record.getMessage().endswith(
            f"(reason=unregistered, queue_ref={SCOPE.queue_ref})"
        )

    async def test_unbound_message_carries_the_reason(
        self, redis_enabled, metrics, isolated_registry, unbound, caplog
    ):
        writer_for_op()

        (record,) = skip_records(caplog)
        assert record.getMessage().endswith("(reason=unbound)")

    @pytest.mark.parametrize("secret", [RECONNECT_TOKEN, SCOPE.key])
    async def test_unregistered_record_never_names_the_token_or_scope_key(
        self, redis_enabled, metrics, bound_unregistered, caplog, secret
    ):
        # `__dict__` covers the formatted message's inputs and every
        # `extra` field the record carries.
        writer_for_op()

        (record,) = skip_records(caplog)
        assert secret not in f"{record.getMessage()} {record.__dict__}"

    async def test_unregistered_skip_logs_at_debug(
        self, redis_enabled, metrics, bound_unregistered, caplog
    ):
        # Only an `unbound` skip earns the one-time WARNING; even the first
        # `unregistered` skip in the process is DEBUG.
        writer_for_op()

        (record,) = skip_records(caplog)
        assert record.levelno == logging.DEBUG

    async def test_first_unbound_skip_logs_at_warning(
        self, redis_enabled, metrics, isolated_registry, unbound, caplog
    ):
        writer_for_op()

        (record,) = skip_records(caplog)
        assert record.levelno == logging.WARNING

    async def test_only_one_warning_across_two_unbound_skips(
        self, redis_enabled, metrics, isolated_registry, unbound, caplog
    ):
        writer_for_op()
        writer_for_op()

        levels = [r.levelno for r in skip_records(caplog)]
        assert levels == [logging.WARNING, logging.DEBUG]

    async def test_unregistered_skip_does_not_spend_the_unbound_warning(
        self, redis_enabled, metrics, isolated_registry, caplog
    ):
        token = set_active_queue_id(SCOPE)
        try:
            writer_for_op()
        finally:
            reset_active_queue_id(token)
        unbound_token = cache_writer_registry._active_queue_id_var.set(None)
        try:
            writer_for_op()
        finally:
            cache_writer_registry._active_queue_id_var.reset(unbound_token)

        levels = [r.levelno for r in skip_records(caplog)]
        assert levels == [logging.DEBUG, logging.WARNING]
