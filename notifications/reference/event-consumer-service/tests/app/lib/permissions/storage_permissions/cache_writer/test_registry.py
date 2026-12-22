# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for the CacheWriter registry and the cache-scope ContextVar:
registering, replacing and removing writers, and binding a scope per context.
"""

from __future__ import annotations

import asyncio
import inspect
import logging

import pytest
import pytest_asyncio

from app.config import settings as _settings_module
from app.lib.queue_names import NON_DURABLE_SUFFIX, QUEUE_NAME_PREFIX
from app.lib.permissions.storage_permissions import cache_writer as cache_writer_module
from app.lib.permissions.storage_permissions import cache_writer_registry
from app.lib.permissions.storage_permissions.cache_scope import CacheScope
from app.lib.permissions.storage_permissions.cache_writer import CacheWriter
from app.lib.permissions.storage_permissions.cache_writer_registry import (
    writer_for_op,
    get_writer_for_queue,
    register_writer,
    reset_active_queue_id,
    set_active_queue_id,
    unregister_writer,
)
from tests.fixtures.cache_scope import TEST_PRINCIPAL_REF
from tests.fixtures.reconnect_token import RECONNECT_TOKEN
from tests.app.lib.permissions.storage_permissions.cache_writer.samples import (
    OTHER_SCOPE,
    QUEUE_REF,
    SCOPE,
    SCOPE_KEY,
)

# Every test here starts with both one-time WARNINGs unspent -- the unbound
# skip's and the abandoned-Ops stop's -- and restores the flags afterwards.
# Across this package, tests reach an unbound skip and stop writers whose
# drain times out with Ops still held, and both flags are process-global. A
# module-level ``pytestmark`` marks only its own module, so every module in
# the package repeats it.
pytestmark = pytest.mark.usefixtures("unwarned", "abandoned_unwarned")


def scope_for(queue_id: str) -> CacheScope:
    """
    A scope on its own distinct non-durable queue, for the registry and
    ContextVar tests that only need several unrelated scopes.

    Built as a real non-durable broker name rather than a bare label so
    ``queue_ref`` renders the way production's does; the principal half is
    held constant, because varying the QUEUE is what these tests are about.
    """
    return CacheScope(
        f"{QUEUE_NAME_PREFIX}:{queue_id}{NON_DURABLE_SUFFIX}", TEST_PRINCIPAL_REF
    )


class TestRegisterWriterSecretHygiene:
    """
    Token hygiene: the reconnect token embedded in that name is the queue's
    identifier, kept out of telemetry as defense in depth.

    The registry is keyed on the raw scope key, which carries the
    non-durable broker name -- lookups have to match the key of the scope
    mutators bind to the ContextVar -- so the two things ``register_writer``
    itself writes down are the ones that matter: the replace-drain task's
    name, which surfaces in any ``asyncio`` task dump, and the warning it
    logs when there is no loop to schedule that drain on. Both name the
    writer by its redacted reference.
    """

    @pytest.fixture
    def replacement(self, isolated_registry):
        """
        Register one writer for the scope and hand back a second, distinct
        writer for the SAME scope -- the replace path's precondition. Only a
        re-attach by the same principal can reach it now.
        """
        register_writer(CacheWriter(SCOPE))
        return CacheWriter(SCOPE)

    @pytest_asyncio.fixture
    async def replace_drain_task(self, replacement):
        """
        Drive the replace path and hand back the drain task it scheduled.

        Taken as a set difference because ``_pending_drain_tasks`` is a
        module-level anchor set, and awaited on teardown so the task's own
        done-callback gets to remove itself from it.
        """
        before = set(cache_writer_registry._pending_drain_tasks)

        register_writer(replacement)

        (task,) = set(cache_writer_registry._pending_drain_tasks) - before
        yield task
        await task

    @pytest.mark.asyncio
    async def test_the_replace_drain_task_is_named_by_the_reference(
        self, replace_drain_task
    ):
        expected = f"cache-writer-replace-drain:{QUEUE_REF}"

        assert replace_drain_task.get_name() == expected

    @pytest.mark.asyncio
    async def test_the_replace_drain_task_name_does_not_carry_the_token(
        self, replace_drain_task
    ):
        assert RECONNECT_TOKEN not in replace_drain_task.get_name()

    def test_the_no_event_loop_warning_names_the_reference(self, replacement, caplog):
        # Deliberately a SYNC test: with no running loop the replace path's
        # `asyncio.create_task` raises and the warning below is what runs
        # instead. It is the one line here that is only ever emitted when
        # something has already gone wrong, which is exactly when a leaked
        # token would go unnoticed.
        with caplog.at_level(logging.WARNING, logger=cache_writer_module.__name__):
            register_writer(replacement)

        assert QUEUE_REF in caplog.text

    def test_the_no_event_loop_warning_does_not_carry_the_token(
        self, replacement, caplog
    ):
        with caplog.at_level(logging.WARNING, logger=cache_writer_module.__name__):
            register_writer(replacement)

        assert RECONNECT_TOKEN not in caplog.text


class TestRegisterWriterDisposesAnUnschedulableDrain:
    """
    The drain coroutine that no loop will ever run is closed, not dropped.

    ``register_writer`` binds ``existing.drain_and_stop(timeout=1.0)``
    BEFORE ``create_task``, because the coroutine object exists as soon as
    the argument is evaluated. When there is no running loop and
    ``create_task`` raises, that coroutine has been created and will never
    be awaited -- so the interpreter emits a "coroutine ... was never
    awaited" RuntimeWarning at GC time, from wherever the collection
    happens to run. That is noise attached to an already-degraded path,
    and under ``-W error`` it is an unrelated test's failure.
    """

    @pytest.fixture
    def drain_coroutine(self, mocker, isolated_registry):
        """
        Drive the no-loop replace path and hand back the coroutine it
        created for the writer it could not drain.

        The prior writer's ``drain_and_stop`` is replaced with a plain
        async function (via ``new=``, not ``side_effect=``, so the call
        returns a real coroutine rather than an AsyncMock's) and every
        coroutine it hands out is captured.
        """
        created = []

        async def _drain(timeout=None):
            return None

        def _make_drain(*args, **kwargs):
            coro = _drain(*args, **kwargs)
            created.append(coro)
            return coro

        existing = CacheWriter(SCOPE)
        mocker.patch.object(existing, "drain_and_stop", new=_make_drain)
        register_writer(existing)

        # Deliberately a SYNC context: with no running loop the replace
        # path's ``asyncio.create_task`` raises, which is the branch under
        # test.
        register_writer(CacheWriter(SCOPE))

        (coro,) = created
        return coro

    def test_the_unschedulable_coroutine_is_closed(self, drain_coroutine):
        assert inspect.getcoroutinestate(drain_coroutine) == inspect.CORO_CLOSED

    def test_the_replacement_still_takes_over_the_registry(self, drain_coroutine):
        # The prior writer is orphaned, but the new one must supersede it
        # regardless -- closing the coroutine is cleanup, not a bail-out.
        assert get_writer_for_queue(SCOPE_KEY) is not None


class TestUnregisterWriterIdentityGuard:
    """
    ``unregister_writer`` takes the WRITER, and removes the entry only if
    that writer still owns it.

    The entry belongs to a writer, not to the key. A same-scope re-attach
    replaces the entry and the replaced writer's own cleanup path runs
    afterwards; popping by key there would remove the LIVE successor,
    after which ``writer_for_op()`` returns ``None`` in the successor's
    context and its write-through is silently lost.
    """

    pytestmark = pytest.mark.asyncio

    @pytest.fixture
    def first_writer(self, mock_redis_client, isolated_registry):
        return CacheWriter(SCOPE)

    @pytest.fixture
    def successor(self, mock_redis_client, isolated_registry):
        return CacheWriter(SCOPE)

    async def test_unregistering_the_replaced_writer_leaves_the_successor(
        self, first_writer, successor
    ):
        register_writer(first_writer)
        register_writer(successor)

        unregister_writer(first_writer)

        assert get_writer_for_queue(SCOPE_KEY) is successor

    async def test_unregistering_the_successor_removes_the_entry(
        self, first_writer, successor
    ):
        register_writer(first_writer)
        register_writer(successor)

        unregister_writer(successor)

        assert get_writer_for_queue(SCOPE_KEY) is None

    async def test_unregistering_a_never_registered_writer_is_a_no_op(
        self, first_writer, successor
    ):
        register_writer(first_writer)

        unregister_writer(successor)

        assert get_writer_for_queue(SCOPE_KEY) is first_writer

    async def test_unregistering_with_an_empty_registry_does_not_raise(
        self, first_writer
    ):
        unregister_writer(first_writer)

        assert get_writer_for_queue(SCOPE_KEY) is None

    async def test_unregistering_one_principals_writer_leaves_the_others(
        self, mock_redis_client, isolated_registry
    ):
        # The two writers of one queue's two principals live under
        # different keys, so one stream's cleanup must not disturb the
        # other's.
        mine = CacheWriter(SCOPE)
        theirs = CacheWriter(OTHER_SCOPE)
        register_writer(mine)
        register_writer(theirs)

        unregister_writer(mine)

        assert get_writer_for_queue(OTHER_SCOPE.key) is theirs


class TestCacheWriterContextPlumbing:
    """
    Direct unit coverage for the registry + ContextVar helpers. These
    are exercised transitively by the consumer-lifecycle tests, but the
    defensive ``register_writer`` replace path and ``writer_for_op``
    short-circuits need lockdown tests so a future refactor cannot
    silently regress them.

    The registry is keyed on a scope key -- the queue name plus the
    presenting principal's reference -- and the ContextVar holds the scope
    itself, so each writer and each binding below is built from a real scope
    rather than a bare label.
    """

    pytestmark = pytest.mark.asyncio

    @pytest.fixture(autouse=True)
    def redis_enabled(self, mocker):
        # ``writer_for_op()`` short-circuits to None when redis is
        # disabled. Most of these tests need it enabled.
        mocker.patch.object(_settings_module.settings, "redis_enabled", True)

    @pytest.fixture
    def scope_q1(self):
        return scope_for("q1")

    @pytest.fixture
    def scope_qa(self):
        return scope_for("q-a")

    @pytest.fixture
    def scope_qb(self):
        return scope_for("q-b")

    async def test_register_then_get_returns_same_writer(
        self, mock_redis_client, isolated_registry, scope_q1
    ):
        w = CacheWriter(scope_q1)

        register_writer(w)

        assert get_writer_for_queue(scope_q1.key) is w

    async def test_register_writer_keys_the_entry_on_the_writers_scope_key(
        self, mock_redis_client, isolated_registry, scope_q1
    ):
        # The key is the writer's to supply: passing one alongside it
        # would make a key/writer mismatch representable, and a mismatched
        # pair registers a writer where no lookup can reach it.
        w = CacheWriter(scope_q1)

        register_writer(w)

        assert isolated_registry == {w.scope_key: w}

    async def test_get_writer_for_queue_returns_none_when_unregistered(
        self, isolated_registry
    ):
        assert get_writer_for_queue("never-registered") is None

    async def test_unregister_removes_writer(
        self, mock_redis_client, isolated_registry, scope_q1
    ):
        w = CacheWriter(scope_q1)
        register_writer(w)

        unregister_writer(w)

        assert get_writer_for_queue(scope_q1.key) is None

    async def test_register_writer_replaces_and_drains_prior(
        self, mock_redis_client, isolated_registry, mocker, scope_q1
    ):
        """
        Lockdown for the most subtle invariant: re-registering for the
        same SCOPE must drain-and-stop the prior writer so its drainer
        task does not leak. Only a re-attach by the same principal can
        reach this path -- a different principal has a different scope
        key and registers alongside.
        """
        w1 = CacheWriter(scope_q1)
        # Spy on drain_and_stop instead of the bound coroutine; the
        # registry schedules an asyncio.create_task on the result, so
        # the spy must return an awaitable.
        drain_spy = mocker.AsyncMock(name="w1.drain_and_stop")
        w1.drain_and_stop = drain_spy

        w2 = CacheWriter(scope_q1)

        register_writer(w1)
        register_writer(w2)

        # The new writer is now installed.
        assert get_writer_for_queue(scope_q1.key) is w2

        # The drain task fires on the next loop iteration.
        for _ in range(5):
            await asyncio.sleep(0)

        drain_spy.assert_awaited_once()
        # The bounded shutdown timeout must be passed (SDD value).
        assert drain_spy.await_args.kwargs.get("timeout") == 1.0

    async def test_register_same_writer_twice_does_not_drain_itself(
        self, mock_redis_client, isolated_registry, mocker, scope_q1
    ):
        """
        Re-registering the SAME writer (identity-equal) must not drain
        it — the registry only drains when replacing with a different
        writer instance.
        """
        w = CacheWriter(scope_q1)
        drain_spy = mocker.AsyncMock(name="w.drain_and_stop")
        w.drain_and_stop = drain_spy

        register_writer(w)
        register_writer(w)

        for _ in range(5):
            await asyncio.sleep(0)

        drain_spy.assert_not_awaited()

    async def test_set_active_queue_id_returns_token(self, isolated_registry):
        token = set_active_queue_id(scope_for("q-active"))
        try:
            # Token is opaque; just assert non-None and use-shape.
            assert token is not None
        finally:
            reset_active_queue_id(token)

    async def test_set_active_queue_id_binds_the_scope_itself(self, scope_q1):
        # The scope, not its key: `writer_for_op()` names an unregistered
        # skip's stream by the bound scope's `queue_ref`, which the key
        # alone cannot recover without writing the key down.
        token = set_active_queue_id(scope_q1)
        try:
            assert cache_writer_registry._active_queue_id_var.get() is scope_q1
        finally:
            reset_active_queue_id(token)

    async def test_reset_active_queue_id_restores_prior_value(
        self, mock_redis_client, isolated_registry, scope_qa, scope_qb
    ):
        # Establish a baseline value, then assert reset takes us back.
        outer_token = set_active_queue_id(scope_qa)
        try:
            inner_token = set_active_queue_id(scope_qb)

            # Use writer_for_op as the observable: register a writer for
            # the inner scope and confirm it is selected.
            w_inner = CacheWriter(scope_qb)
            register_writer(w_inner)
            assert writer_for_op() is w_inner

            reset_active_queue_id(inner_token)

            # After reset, writer_for_op should look up against the
            # outer scope, which has no registered writer.
            assert writer_for_op() is None
        finally:
            reset_active_queue_id(outer_token)

    async def test_writer_for_op_returns_none_when_redis_disabled(
        self, isolated_registry, mocker, scope_q1
    ):
        mocker.patch.object(_settings_module.settings, "redis_enabled", False)
        # Even with a registered writer + bound scope, redis-disabled
        # short-circuits to None.
        w = CacheWriter(scope_q1)
        register_writer(w)
        token = set_active_queue_id(scope_q1)
        try:
            assert writer_for_op() is None
        finally:
            reset_active_queue_id(token)

    async def test_writer_for_op_returns_none_when_context_var_unset(
        self, mock_redis_client, isolated_registry, scope_q1
    ):
        # Registering a writer is not enough — the ContextVar must be
        # bound for the auth-check path to find it.
        w = CacheWriter(scope_q1)
        register_writer(w)

        # No set_active_queue_id call → ContextVar default is None.
        assert writer_for_op() is None

    async def test_writer_for_op_returns_none_when_bound_scope_unregistered(
        self, mock_redis_client, isolated_registry
    ):
        # ContextVar bound but no writer in the registry for that scope.
        token = set_active_queue_id(scope_for("not-in-registry"))
        try:
            assert writer_for_op() is None
        finally:
            reset_active_queue_id(token)

    async def test_writer_for_op_does_not_raise_under_any_short_circuit(
        self, isolated_registry, mocker
    ):
        # Belt-and-suspenders: per the docstring contract, writer_for_op
        # NEVER raises. Drive each short-circuit in turn.
        mocker.patch.object(_settings_module.settings, "redis_enabled", False)
        writer_for_op()  # redis disabled

        mocker.patch.object(_settings_module.settings, "redis_enabled", True)
        writer_for_op()  # ContextVar unset

        token = set_active_queue_id(scope_for("missing"))
        try:
            writer_for_op()  # registry miss
        finally:
            reset_active_queue_id(token)

    async def test_writer_for_op_finds_registered_writer_for_bound_scope(
        self, mock_redis_client, isolated_registry, scope_q1
    ):
        w = CacheWriter(scope_q1)
        register_writer(w)
        token = set_active_queue_id(scope_q1)
        try:
            assert writer_for_op() is w
        finally:
            reset_active_queue_id(token)

    async def test_writer_for_op_selects_by_principal_on_one_queue(
        self, mock_redis_client, isolated_registry
    ):
        # The isolation the scope exists for, at the lookup layer: two
        # principals on ONE queue must each reach their own writer.
        mine = CacheWriter(SCOPE)
        theirs = CacheWriter(OTHER_SCOPE)
        register_writer(mine)
        register_writer(theirs)

        token = set_active_queue_id(OTHER_SCOPE)
        try:
            assert writer_for_op() is theirs
        finally:
            reset_active_queue_id(token)

    async def test_context_var_isolation_across_concurrent_tasks(
        self, mock_redis_client, isolated_registry, scope_qa, scope_qb
    ):
        """
        Two concurrent asyncio tasks each binding a different scope must
        not see each other's binding via writer_for_op(). Lockdown
        for the ContextVar contract: per-context, not global.
        """
        w_a = CacheWriter(scope_qa)
        w_b = CacheWriter(scope_qb)
        register_writer(w_a)
        register_writer(w_b)

        observed: dict[str, CacheWriter | None] = {}
        ready = asyncio.Event()
        proceed = asyncio.Event()

        async def task_a():
            token = set_active_queue_id(scope_qa)
            try:
                ready.set()
                await proceed.wait()
                observed["a"] = writer_for_op()
            finally:
                reset_active_queue_id(token)

        async def task_b():
            token = set_active_queue_id(scope_qb)
            try:
                await ready.wait()
                proceed.set()
                observed["b"] = writer_for_op()
            finally:
                reset_active_queue_id(token)

        await asyncio.gather(task_a(), task_b())

        assert observed["a"] is w_a
        assert observed["b"] is w_b
