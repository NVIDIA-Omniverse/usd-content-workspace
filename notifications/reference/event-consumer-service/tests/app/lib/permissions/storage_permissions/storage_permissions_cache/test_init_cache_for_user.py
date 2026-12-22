# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
import time
from unittest.mock import call, AsyncMock

import pytest

from app.lib.permissions.storage_permissions import storage_permissions_cache
from app.lib.permissions.storage_permissions.directory_contents import DirectoryContents
from app.lib.queue_names import redact_reconnect_token
from app.lib.permissions.storage_permissions.storage_permissions_cache import (
    init_cache_for_user,
)

from tests.fixtures.cache_scope import CACHE_SCOPE

# The queues that hydrate storage permissions are non-durable ones, and a
# non-durable broker name embeds the stream's reconnect token -- the queue's
# identifier. The Redis keys keep the exact name (inside the scope key); the
# log lines must not.
from tests.fixtures.reconnect_token import RECONNECT_TOKEN
from tests.app.lib.permissions.storage_permissions.storage_permissions_cache.samples import (
    filters,
)


@pytest.mark.asyncio
class TestInitCacheForUser:
    async def test_fetches_dir_contents_for_each_filter(self, mock_fetch):
        await init_cache_for_user(CACHE_SCOPE, filters())

        assert call("a/") in mock_fetch.call_args_list
        assert call("b/") in mock_fetch.call_args_list

    async def test_ignores_duplicate_filters(self, mock_fetch):
        await init_cache_for_user(CACHE_SCOPE, filters(second_filter_resource_id="a/"))
        mock_fetch.assert_called_once_with("a/")

    async def tests_clears_out_filters_no_longer_in_use(self, cache_instance):
        still_in_use = DirectoryContents(file_paths=[], folder_paths=[])
        cache_instance.update(
            {
                "storage-permissions:a/": still_in_use,
                "storage-permissions:not-still-in-use": DirectoryContents(),
            }
        )

        await init_cache_for_user(CACHE_SCOPE, filters())

        assert cache_instance == {"storage-permissions:a/": still_in_use}


@pytest.mark.asyncio
class TestInitCacheCleanupBranchNoOp:
    """
    The cleanup branch of init_cache_for_user (the loop that removes the
    keys no filter uses any more) must not enqueue any Redis op — the
    engineer's `.nd` source has a contractual comment to that effect;
    entries TTL out instead.
    """

    async def test_cleanup_branch_does_not_enqueue(
        self, mock_fetch, patch_writer_for_op, cache_instance
    ):
        cache_instance.update(
            {
                "storage-permissions:a/": DirectoryContents(),
                "storage-permissions:not-still-in-use": DirectoryContents(),
            }
        )

        # mock_fetch replaces _fetch_dir_contents so it does not enqueue
        # anything itself; this test isolates the cleanup branch.
        await init_cache_for_user(CACHE_SCOPE, filters())

        assert patch_writer_for_op.ops == []


# --------------------------------------------------------------------------
# Reconnect bulk-hydration in init_cache_for_user (Bee toc / Epic .o7)
# --------------------------------------------------------------------------


@pytest.fixture
def mock_hydrate_all(mocker) -> AsyncMock:
    """
    Patch the bulk-hydration helper on the consuming module's bound
    reference. ``init_cache_for_user`` reads it via ``redis_cache.``
    inside `storage_permissions_cache`, so patching that name is what
    the call site actually sees.
    """
    return mocker.patch.object(
        storage_permissions_cache.redis_cache,
        "hydrate_all_dirs_from_redis",
        AsyncMock(return_value=0),
    )


@pytest.mark.asyncio
class TestInitCacheForUserReconnectHydration:
    """
    Reconnect path: when filters_used_in_request is empty, the
    consumer is reconnecting to a previously-used queue and must
    bulk-hydrate every dir Pod A had touched from Redis.
    """

    async def test_calls_hydrate_all_when_filters_empty(
        self, mock_hydrate_all, mock_fetch, cache_instance
    ):
        await init_cache_for_user(CACHE_SCOPE, [])

        mock_hydrate_all.assert_awaited_once_with(CACHE_SCOPE, cache_instance)

    async def test_does_not_fetch_per_filter_on_reconnect(
        self, mock_hydrate_all, mock_fetch
    ):
        await init_cache_for_user(CACHE_SCOPE, [])

        mock_fetch.assert_not_called()

    async def test_does_not_call_hydrate_all_when_filters_present(
        self, mock_hydrate_all, mock_fetch
    ):
        await init_cache_for_user(CACHE_SCOPE, filters())

        mock_hydrate_all.assert_not_called()

    async def test_does_not_call_hydrate_all_for_each_filter(
        self, mock_hydrate_all, mock_fetch
    ):
        # Sanity: the per-filter loop still drives _fetch_dir_contents,
        # not hydrate_all. Both ResourceFilters in `filters()` map to
        # one _fetch_dir_contents call each.
        await init_cache_for_user(CACHE_SCOPE, filters())

        assert mock_fetch.call_count == 2
        mock_hydrate_all.assert_not_called()

    async def test_cache_dict_unchanged_when_helper_returns_zero(
        self, mock_hydrate_all, mock_fetch, cache_instance
    ):
        # Pre-seed cache so we can verify nothing is added or removed
        # by the reconnect path when the helper finds nothing in Redis.
        cache_instance["storage-permissions:/preexisting/"] = DirectoryContents(
            file_paths=["a"], folder_paths=[], dir_path="/preexisting/"
        )
        snapshot = dict(cache_instance)
        mock_hydrate_all.return_value = 0

        await init_cache_for_user(CACHE_SCOPE, [])

        assert dict(cache_instance) == snapshot

    async def test_helper_mutates_cache_dict_returns_count(
        self, mock_hydrate_all, mock_fetch, cache_instance
    ):
        # The helper writes hydrated entries into cache_instance under
        # the same _cache_key shape that _fetch_dir_contents uses
        # ("storage-permissions:<dir_path>") — verified here by having
        # the mock perform that mutation and asserting it survives.
        hydrated = DirectoryContents.from_redis(
            authorized=True,
            files={"a"},
            folders=set(),
            expires_at=time.time() + 100,
            prev={},
            dir_path="/foo/",
        )

        async def fake_hydrate(scope, cd):
            cd["storage-permissions:/foo/"] = hydrated
            return 1

        mock_hydrate_all.side_effect = fake_hydrate

        await init_cache_for_user(CACHE_SCOPE, [])

        assert cache_instance["storage-permissions:/foo/"] is hydrated

    async def test_redis_disabled_branch_is_helpers_responsibility(
        self, mock_hydrate_all, mock_fetch, cache_instance, mocker
    ):
        # init_cache_for_user does not gate on settings.redis_enabled
        # at this layer — the helper short-circuits internally. Patch
        # via the module-import path so when this test grows in the
        # future to verify behavior under disabled Redis, the patch
        # lands on the live settings singleton (b.fwi).
        mocker.patch.object(
            storage_permissions_cache.settings.settings, "redis_enabled", False
        )
        mock_hydrate_all.return_value = 0

        await init_cache_for_user(CACHE_SCOPE, [])

        # Wired contract: helper is still called; it short-circuits
        # internally and returns 0. cache_dict stays unchanged.
        mock_hydrate_all.assert_awaited_once_with(CACHE_SCOPE, cache_instance)
        mock_fetch.assert_not_called()

    async def test_reconnect_logs_hydrated_count(
        self, mock_hydrate_all, mock_fetch, caplog
    ):
        # The Epic AC requires an INFO log on reconnect with the
        # hydrated-dir count, so operators can see whether reconnect
        # carried over state. Helper returns 7; assert log carries 7.
        #
        # Only the count. How that line NAMES the queue is a separate
        # contract -- it reports the redacted reference, never the broker
        # name, because the reconnect branch always holds one carrying the
        # client's token -- and is pinned in
        # TestInitCacheForUserReconnectLogHygiene below.
        import logging as _logging

        mock_hydrate_all.return_value = 7

        with caplog.at_level(
            _logging.INFO, logger=storage_permissions_cache.logger.name
        ):
            await init_cache_for_user(CACHE_SCOPE, [])

        info_records = [r for r in caplog.records if r.levelno == _logging.INFO]
        assert any(
            "7 directories" in record.getMessage() for record in info_records
        ), f"expected INFO log with count=7; saw {info_records}"


@pytest.mark.asyncio
class TestInitCacheForUserReconnectLogHygiene:
    """
    The reconnect summary line names the queue by redacted reference.

    That branch is reached only when a client presents a reconnect token,
    so the scope's queue name ALWAYS embeds one -- this is the log line
    most certain to carry a live token, and it runs once per reconnect at
    INFO, where the aggregator keeps it. The scope KEY carries the name
    plus the presenting principal's reference and is more sensitive still;
    only ``scope.queue_ref`` may be written down.
    """

    @pytest.fixture
    def reconnect_record(self, mock_hydrate_all, mock_fetch, cache_instance, caplog):
        """The INFO record the reconnect branch emits."""

        async def _run():
            with caplog.at_level(
                logging.INFO, logger=storage_permissions_cache.logger.name
            ):
                await init_cache_for_user(CACHE_SCOPE, [])

            return next(
                r for r in caplog.records if "reconnect hydrated" in r.getMessage()
            )

        return _run

    async def test_the_line_carries_the_redacted_reference(self, reconnect_record):
        record = await reconnect_record()

        assert redact_reconnect_token(RECONNECT_TOKEN) in record.getMessage()

    async def test_the_line_does_not_carry_the_token(self, reconnect_record):
        record = await reconnect_record()

        assert RECONNECT_TOKEN not in str(record.__dict__)

    async def test_the_redis_lookup_still_uses_the_exact_scope(
        self, reconnect_record, mock_hydrate_all, cache_instance
    ):
        # Redacting the log line must not redact the key: hydrating from a
        # reference would read a queue that has never existed.
        await reconnect_record()

        mock_hydrate_all.assert_awaited_once_with(CACHE_SCOPE, cache_instance)

    async def test_the_line_does_not_carry_the_principal_reference(
        self, reconnect_record
    ):
        # The scope key reaches Redis and the registry and nothing else;
        # an exported reference stays queue-only so logs, spans, and
        # metrics keep joining by exact match.
        record = await reconnect_record()

        assert CACHE_SCOPE.principal_ref not in str(record.__dict__)
