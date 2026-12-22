# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for the connect-time storage grant check in
``app.lib.rabbitmq.durable_denials``: its once-per-TTL dedup, what a check
asks, reads, logs and counts, and the checks that cannot finish. The check
runs only while the RabbitMQ management API switch is on, which every class
that runs the check, but the switch-off one, turns on.

The dedup is driven with an injected clock, so its TTL passes instantly.
"""

import asyncio
import logging

import pytest
from notification_common.config.common_settings import common_settings
from notification_common.storage.event_types import (
    STORAGE_DELETED,
    STORAGE_DIR_CREATED,
    STORAGE_DIR_DELETED,
)

from app.lib.models.filter_type import FilterType
from app.lib.rabbitmq import durable_denials, management_api
from app.lib.rabbitmq.durable_denials import GrantCheckDedup, reset_grant_check_dedup
from app.lib.rabbitmq.management_api import (
    ManagementApiReadError,
    _TransientReadError,
)
from tests.app.lib.rabbitmq.durable_denials.samples import (
    CREATE_ACTION,
    DEFAULT_MAX_PAIRS,
    DELETE_ACTION,
    NON_STORAGE_KEYS,
    OTHER_PRINCIPAL,
    PRINCIPAL,
    QUEUE_ID,
    QUEUE_NAME,
    TTL_SECONDS,
    check,
    derived_keys,
)


class TestGrantCheckDedup:
    @pytest.fixture
    def dedup(self, clock):
        return GrantCheckDedup(ttl_seconds=TTL_SECONDS, max_entries=2, clock=clock)

    def test_the_first_claim_of_a_pair_succeeds(self, dedup):
        assert dedup.claim(QUEUE_ID, PRINCIPAL) is True

    def test_a_repeat_claim_inside_the_ttl_fails(self, dedup, clock):
        dedup.claim(QUEUE_ID, PRINCIPAL)
        clock.advance(TTL_SECONDS - 1)

        assert dedup.claim(QUEUE_ID, PRINCIPAL) is False

    def test_a_repeat_claim_after_the_ttl_succeeds(self, dedup, clock):
        dedup.claim(QUEUE_ID, PRINCIPAL)
        clock.advance(TTL_SECONDS)

        assert dedup.claim(QUEUE_ID, PRINCIPAL) is True

    def test_another_principal_on_the_same_queue_is_its_own_pair(self, dedup):
        dedup.claim(QUEUE_ID, PRINCIPAL)

        assert dedup.claim(QUEUE_ID, OTHER_PRINCIPAL) is True

    def test_at_the_bound_the_oldest_pair_is_evicted(self, dedup):
        dedup.claim("q1", PRINCIPAL)
        dedup.claim("q2", PRINCIPAL)
        dedup.claim("q3", PRINCIPAL)

        assert dedup.claim("q1", PRINCIPAL) is True

    def test_at_the_bound_a_newer_pair_is_kept(self, dedup):
        dedup.claim("q1", PRINCIPAL)
        dedup.claim("q2", PRINCIPAL)
        dedup.claim("q3", PRINCIPAL)

        assert dedup.claim("q3", PRINCIPAL) is False

    def test_never_holds_more_than_the_bound(self, dedup):
        for index in range(5):
            dedup.claim(f"q{index}", PRINCIPAL)

        assert len(dedup) == 2

    def test_clear_forgets_every_claim(self, dedup):
        dedup.claim(QUEUE_ID, PRINCIPAL)

        dedup.clear()

        assert dedup.claim(QUEUE_ID, PRINCIPAL) is True

    def test_release_lets_the_pair_be_claimed_again(self, dedup):
        dedup.claim(QUEUE_ID, PRINCIPAL)

        dedup.release(QUEUE_ID, PRINCIPAL)

        assert dedup.claim(QUEUE_ID, PRINCIPAL) is True

    def test_release_leaves_other_pairs_claimed(self, dedup):
        dedup.claim(QUEUE_ID, PRINCIPAL)
        dedup.claim(QUEUE_ID, OTHER_PRINCIPAL)

        dedup.release(QUEUE_ID, PRINCIPAL)

        assert dedup.claim(QUEUE_ID, OTHER_PRINCIPAL) is False

    def test_release_of_an_unclaimed_pair_does_nothing(self, dedup):
        dedup.release(QUEUE_ID, PRINCIPAL)  # must not raise

        assert len(dedup) == 0

    def test_holds_at_most_4096_pairs_by_default(self, clock):
        dedup = GrantCheckDedup(clock=clock)

        for index in range(DEFAULT_MAX_PAIRS + 1):
            dedup.claim(f"q{index}", PRINCIPAL)

        assert len(dedup) == DEFAULT_MAX_PAIRS


class TestResetGrantCheckDedup:
    def test_forgets_the_pods_claims(self, mocker, clock):
        mocker.patch.object(
            durable_denials, "grant_check_dedup", GrantCheckDedup(clock=clock)
        )
        durable_denials.grant_check_dedup.claim(QUEUE_ID, PRINCIPAL)

        reset_grant_check_dedup()

        assert durable_denials.grant_check_dedup.claim(QUEUE_ID, PRINCIPAL) is True


# A queue whose filters select only delete-authorized storage types, one case
# per binding key shape.
_DELETE_SELECTING_KEYS = [
    pytest.param(derived_keys(STORAGE_DIR_DELETED), id="no_resource"),
    pytest.param(
        derived_keys(STORAGE_DIR_DELETED, FilterType.STARTS_WITH_LAZY), id="lazy"
    ),
    pytest.param(
        derived_keys(STORAGE_DELETED, FilterType.STARTS_WITH_GREEDY), id="greedy"
    ),
    pytest.param(derived_keys(STORAGE_DELETED, FilterType.EQ), id="eq"),
]


@pytest.fixture
def permissions_off(mocker):
    mocker.patch.object(common_settings, "permissions_enabled", False)


@pytest.mark.asyncio
@pytest.mark.usefixtures("permissions_on")
class TestCheckStorageGrantsWhenTheManagementApiIsOff:
    """
    With the RabbitMQ management API switch off, the product default, the
    check cannot read the queue's bindings, so it is skipped whole: it claims
    nothing, asks for no grant, reads nothing and logs nothing, even for a
    principal that lacks a grant the queue's filters need.
    """

    @pytest.fixture(autouse=True)
    def lacks_a_grant(self, lacking):
        lacking(DELETE_ACTION)

    @pytest.fixture
    def gap(self, bindings):
        """The queue's filters need the missing grant, so a check would warn."""
        bindings.return_value = derived_keys(STORAGE_DIR_DELETED)
        return bindings

    async def test_claims_nothing(self, dedup, gap, metrics):
        await check()

        assert len(dedup) == 0

    async def test_asks_for_no_grant(self, dedup, gap, can, metrics):
        await check()

        can.assert_not_called()

    async def test_reads_no_bindings(self, dedup, gap, metrics):
        await check()

        gap.assert_not_called()

    async def test_takes_no_read_slot(self, mocker, dedup, gap, metrics):
        slots = mocker.patch.object(durable_denials, "get_check_read_slots")

        await check()

        slots.assert_not_called()

    async def test_opens_no_management_api_session(self, mocker, dedup, metrics):
        # The real bindings reader stays in place here, so only the switch
        # keeps the check from reaching it and opening the session.
        get_session = mocker.patch.object(management_api, "get_session")

        await check()

        get_session.assert_not_called()

    async def test_logs_nothing(self, dedup, gap, metrics, logs):
        await check()

        assert [r for r in logs.records if r.name == durable_denials.logger.name] == []

    async def test_counts_nothing(self, dedup, gap, metrics):
        await check()

        metrics.record_grant_gap.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on", "permissions_off")
class TestCheckStorageGrantsWhenPermissionsAreOff:
    async def test_asks_for_no_grant(self, dedup, can, bindings, metrics):
        await check()

        can.assert_not_called()

    async def test_reads_no_bindings(self, dedup, can, bindings, metrics):
        await check()

        bindings.assert_not_called()

    async def test_claims_nothing(self, dedup, can, bindings, metrics):
        await check()

        assert len(dedup) == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on", "permissions_on", "dedup")
class TestCheckStorageGrants:
    async def test_asks_for_each_storage_action_once(self, can, bindings, metrics):
        await check()

        assert sorted(c.args[0] for c in can.await_args_list) == [
            CREATE_ACTION,
            DELETE_ACTION,
        ]

    async def test_reads_no_bindings_when_every_grant_is_held(
        self, can, bindings, metrics
    ):
        await check()

        bindings.assert_not_called()

    async def test_reads_the_queues_bindings_when_a_grant_is_missing(
        self, lacking, bindings, metrics
    ):
        lacking(DELETE_ACTION)

        await check()

        bindings.assert_awaited_once_with(QUEUE_NAME, dedicated_pool=True)

    @pytest.mark.parametrize("keys", _DELETE_SELECTING_KEYS)
    async def test_warns_once_for_a_missing_grant_the_filters_need(
        self, lacking, bindings, metrics, grant_gap_lines, keys
    ):
        lacking(DELETE_ACTION)
        bindings.return_value = keys

        await check()

        assert [r.levelno for r in grant_gap_lines()] == [logging.WARNING]

    @pytest.mark.parametrize("keys", _DELETE_SELECTING_KEYS)
    async def test_counts_once_for_a_missing_grant_the_filters_need(
        self, lacking, bindings, metrics, keys
    ):
        lacking(DELETE_ACTION)
        bindings.return_value = keys

        await check()

        metrics.record_grant_gap.assert_called_once_with(DELETE_ACTION)

    async def test_the_warning_names_the_queue_principal_action_and_types(
        self, lacking, bindings, metrics, grant_gap_lines
    ):
        lacking(DELETE_ACTION)
        bindings.return_value = derived_keys(STORAGE_DELETED) | derived_keys(
            STORAGE_DIR_DELETED
        )

        await check()

        (line,) = grant_gap_lines()
        assert (line.queue_id, line.principal, line.action, line.event_types) == (
            QUEUE_ID,
            PRINCIPAL,
            DELETE_ACTION,
            f"{STORAGE_DELETED},{STORAGE_DIR_DELETED}",
        )

    async def test_warns_once_per_missing_action_the_filters_need(
        self, lacking, bindings, metrics, grant_gap_lines
    ):
        lacking(CREATE_ACTION, DELETE_ACTION)
        bindings.return_value = derived_keys(STORAGE_DIR_CREATED) | derived_keys(
            STORAGE_DELETED
        )

        await check()

        assert sorted(r.action for r in grant_gap_lines()) == [
            CREATE_ACTION,
            DELETE_ACTION,
        ]

    async def test_counts_once_per_missing_action_the_filters_need(
        self, lacking, bindings, metrics
    ):
        lacking(CREATE_ACTION, DELETE_ACTION)
        bindings.return_value = derived_keys(STORAGE_DIR_CREATED) | derived_keys(
            STORAGE_DELETED
        )

        await check()

        assert sorted(c.args[0] for c in metrics.record_grant_gap.call_args_list) == [
            CREATE_ACTION,
            DELETE_ACTION,
        ]

    async def test_says_nothing_of_a_missing_grant_the_filters_do_not_need(
        self, lacking, bindings, metrics, grant_gap_lines
    ):
        lacking(CREATE_ACTION)
        bindings.return_value = derived_keys(STORAGE_DIR_DELETED)

        await check()

        assert grant_gap_lines() == []

    async def test_counts_nothing_for_a_missing_grant_the_filters_do_not_need(
        self, lacking, bindings, metrics
    ):
        lacking(CREATE_ACTION)
        bindings.return_value = derived_keys(STORAGE_DIR_DELETED)

        await check()

        metrics.record_grant_gap.assert_not_called()

    async def test_says_nothing_when_only_non_storage_keys_are_bound(
        self, lacking, bindings, metrics, grant_gap_lines
    ):
        lacking(CREATE_ACTION, DELETE_ACTION)
        bindings.return_value = NON_STORAGE_KEYS

        await check()

        assert grant_gap_lines() == []

    async def test_counts_nothing_when_only_non_storage_keys_are_bound(
        self, lacking, bindings, metrics
    ):
        lacking(CREATE_ACTION, DELETE_ACTION)
        bindings.return_value = NON_STORAGE_KEYS

        await check()

        metrics.record_grant_gap.assert_not_called()


# Ways a check can fail to finish, each with where it fails: at the
# permissions service, or reading the bindings permanently or transiently.
_UNFINISHED_CHECKS = [
    pytest.param("can", RuntimeError("permissions service down"), id="can_raises"),
    pytest.param(
        "bindings", ManagementApiReadError("unreadable"), id="bindings_unreadable"
    ),
    pytest.param("bindings", _TransientReadError("timed out"), id="bindings_transient"),
]


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on", "permissions_on", "dedup")
class TestCheckStorageGrantsThatCannotFinish:
    @pytest.fixture
    def failing(self, lacking, can, bindings):
        lacking(DELETE_ACTION)
        bindings.return_value = derived_keys(STORAGE_DIR_DELETED)

        def _fail(where, error):
            target = can if where == "can" else bindings
            target.side_effect = error

        return _fail

    @pytest.mark.parametrize("where, error", _UNFINISHED_CHECKS)
    async def test_does_not_raise(self, failing, metrics, where, error):
        failing(where, error)

        await check()  # must not raise

    @pytest.mark.parametrize("where, error", _UNFINISHED_CHECKS)
    async def test_does_not_warn(self, failing, metrics, grant_gap_lines, where, error):
        failing(where, error)

        await check()

        assert grant_gap_lines() == []

    @pytest.mark.parametrize("where, error", _UNFINISHED_CHECKS)
    async def test_counts_nothing(self, failing, metrics, where, error):
        failing(where, error)

        await check()

        metrics.record_grant_gap.assert_not_called()

    @pytest.mark.parametrize("where, error", _UNFINISHED_CHECKS)
    async def test_logs_one_debug_line_naming_the_queue_and_the_error_class(
        self, failing, metrics, logs, where, error
    ):
        failing(where, error)

        await check()

        assert [r.getMessage() for r in logs.records if r.levelno == logging.DEBUG] == [
            "Connect-time storage permission check for durable queue "
            f"{QUEUE_ID} did not finish: {type(error).__name__}"
        ]

    @pytest.mark.parametrize("where", ["can", "bindings"])
    async def test_a_cancellation_propagates(self, failing, metrics, where):
        failing(where, asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):
            await check()


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on", "permissions_on")
class TestCheckStorageGrantsRunsOncePerTtl:
    @pytest.fixture
    def gap(self, lacking, bindings):
        """A missing grant the queue's filters need, so a check that runs warns."""
        lacking(DELETE_ACTION)
        bindings.return_value = derived_keys(STORAGE_DIR_DELETED)

    async def test_a_repeat_inside_the_ttl_asks_for_no_grant(
        self, dedup, can, bindings, metrics, clock
    ):
        await check()
        asked = can.await_count
        clock.advance(TTL_SECONDS - 1)

        await check()

        assert can.await_count == asked

    async def test_a_repeat_inside_the_ttl_reads_no_bindings(
        self, dedup, gap, bindings, metrics
    ):
        await check()

        await check()

        bindings.assert_awaited_once()

    async def test_a_repeat_inside_the_ttl_logs_nothing(
        self, dedup, gap, metrics, grant_gap_lines
    ):
        await check()

        await check()

        assert len(grant_gap_lines()) == 1

    async def test_a_repeat_inside_the_ttl_counts_nothing(self, dedup, gap, metrics):
        await check()

        await check()

        metrics.record_grant_gap.assert_called_once()

    async def test_a_repeat_after_the_ttl_runs_again(
        self, dedup, gap, metrics, grant_gap_lines, clock
    ):
        await check()
        clock.advance(TTL_SECONDS)

        await check()

        assert len(grant_gap_lines()) == 2

    async def test_another_principal_on_the_same_queue_is_checked(
        self, dedup, gap, metrics, grant_gap_lines
    ):
        await check(PRINCIPAL)

        await check(OTHER_PRINCIPAL)

        assert [r.principal for r in grant_gap_lines()] == [
            PRINCIPAL,
            OTHER_PRINCIPAL,
        ]

    async def test_concurrent_checks_of_one_pair_run_once(
        self, dedup, gap, bindings, metrics
    ):
        await asyncio.gather(check(), check())

        bindings.assert_awaited_once()

    async def test_at_the_bound_the_oldest_pair_is_checked_again(
        self, mocker, clock, gap, metrics, grant_gap_lines
    ):
        mocker.patch.object(
            durable_denials,
            "grant_check_dedup",
            GrantCheckDedup(ttl_seconds=TTL_SECONDS, max_entries=2, clock=clock),
        )
        for queue_id in ("q1", "q2", "q3"):
            await check(queue_id=queue_id)

        await check(queue_id="q1")

        assert [r.queue_id for r in grant_gap_lines()] == ["q1", "q2", "q3", "q1"]
