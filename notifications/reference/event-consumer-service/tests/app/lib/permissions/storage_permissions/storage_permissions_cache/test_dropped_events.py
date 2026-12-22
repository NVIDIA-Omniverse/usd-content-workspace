# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging
import time

import pytest

from app.lib.permissions.storage_permissions import storage_permissions_cache
from app.lib.permissions.storage_permissions.directory_contents import (
    DirectoryContents,
    ListingOutcome,
)
from app.lib.queue_names import redact_reconnect_token

# noinspection PyProtectedMember
from app.lib.permissions.storage_permissions.storage_permissions_cache import (
    init_cache_for_user,
    _cache_key,
    _fetch_dir_contents,
)

from tests.fixtures.cache_scope import CACHE_SCOPE
from tests.fixtures.dropped_storage_events import (
    DROP_REPORT_MESSAGE,
    DROPPED,
    UNAUTHORIZED_LISTING_MESSAGE,
    opens_with,
    unauthorized_entry_with_drops,
)
from tests.fixtures.storage_listing_bodies import AZURE_EMPTY_LISTING_BODY

# The queues that hydrate storage permissions are non-durable ones, and a
# non-durable broker name embeds the stream's reconnect token -- the queue's
# identifier. The Redis keys keep the exact name (inside the scope key); the
# log lines must not.
from tests.fixtures.reconnect_token import RECONNECT_TOKEN
from tests.app.lib.permissions.storage_permissions.storage_permissions_cache.samples import (
    CLIENT_DIR,
    UNAUTHORIZED_ANSWERS,
    filters,
)

# --------------------------------------------------------------------------
# Exactly-once report of the events dropped against an unauthorized entry
# (b.54z). Each entry's count is reported once, when it leaves the stream's
# cache: by the fetch-time line when an unauthorized storage-API refetch
# replaces it, and by the drop-report line on every other way out.
# --------------------------------------------------------------------------


#: The listings that authorize a directory: a 200 and the storage API's
#: empty-listing 404.
AUTHORIZED_ANSWERS = [
    pytest.param(200, "test-msg", id="listed"),
    pytest.param(404, AZURE_EMPTY_LISTING_BODY, id="empty-listing"),
]


@pytest.fixture
def reports_of_the_drops(caplog):
    """
    Every captured record, of either message, that reports the ``DROPPED``
    events. Exactly-once means this holds one record.
    """
    caplog.set_level(logging.DEBUG, logger=storage_permissions_cache.logger.name)
    return lambda: [
        r for r in caplog.records if getattr(r, "dropped_events", None) == DROPPED
    ]


#: The outcomes an unauthorized entry can carry, each with the level its drop
#: report is logged at and the status and outcome extras it carries. ``None``
#: is an entry hydrated from Redis, whose outcome was not persisted.
UNAUTHORIZED_OUTCOMES = [
    pytest.param(ListingOutcome.FORBIDDEN, logging.INFO, 403, "forbidden", id="403"),
    pytest.param(
        ListingOutcome.UNSUPPORTED_ADDRESS,
        logging.WARNING,
        400,
        "unsupported_address",
        id="unsupported-400",
    ),
    pytest.param(
        ListingOutcome.UNRECOGNIZED_NOT_FOUND,
        logging.WARNING,
        404,
        "unrecognized_not_found",
        id="other-404",
    ),
    pytest.param(None, logging.WARNING, None, None, id="hydrated-from-redis"),
]


class TestReportDroppedEvents:
    """
    The drop-report line. Like the fetch-time line, it carries its values in
    its message text, because the log formatters write no record extras, and
    as extras too; it names the stream by redacted reference and leaves the
    folder path out.
    """

    @pytest.fixture
    def report(self, drop_reports):
        """Report ``entry`` once and return the drop-report lines."""

        def _run(entry):
            storage_permissions_cache.report_dropped_events(CACHE_SCOPE, entry)
            return drop_reports()

        return _run

    @pytest.mark.parametrize("outcome, level, status, value", UNAUTHORIZED_OUTCOMES)
    def test_is_emitted_once(self, outcome, level, status, value, report):
        assert len(report(unauthorized_entry_with_drops(CLIENT_DIR, outcome))) == 1

    @pytest.mark.parametrize("outcome, level, status, value", UNAUTHORIZED_OUTCOMES)
    def test_level_follows_the_outcome(self, outcome, level, status, value, report):
        [record] = report(unauthorized_entry_with_drops(CLIENT_DIR, outcome))

        assert record.levelno == level

    @pytest.mark.parametrize("outcome, level, status, value", UNAUTHORIZED_OUTCOMES)
    def test_carries_the_storage_status(self, outcome, level, status, value, report):
        [record] = report(unauthorized_entry_with_drops(CLIENT_DIR, outcome))

        assert record.storage_status == status

    @pytest.mark.parametrize("outcome, level, status, value", UNAUTHORIZED_OUTCOMES)
    def test_carries_the_listing_outcome(self, outcome, level, status, value, report):
        [record] = report(unauthorized_entry_with_drops(CLIENT_DIR, outcome))

        assert record.listing_outcome == value

    def test_carries_the_drop_count(self, report):
        [record] = report(unauthorized_entry_with_drops(CLIENT_DIR))

        assert record.dropped_events == DROPPED

    @pytest.mark.parametrize("outcome, level, status, value", UNAUTHORIZED_OUTCOMES)
    def test_message_carries_its_values(self, outcome, level, status, value, report):
        [record] = report(unauthorized_entry_with_drops(CLIENT_DIR, outcome))

        assert record.getMessage().endswith(
            f"(queue_ref={redact_reconnect_token(RECONNECT_TOKEN)}, "
            f"storage_status={status}, listing_outcome={value}, "
            f"dropped_events={DROPPED})"
        )

    def test_carries_the_redacted_queue_reference(self, report):
        [record] = report(unauthorized_entry_with_drops(CLIENT_DIR))

        assert record.queue_ref == redact_reconnect_token(RECONNECT_TOKEN)

    def test_does_not_carry_the_token(self, report):
        [record] = report(unauthorized_entry_with_drops(CLIENT_DIR))

        assert RECONNECT_TOKEN not in str(record.__dict__)

    def test_does_not_carry_the_principal_reference(self, report):
        [record] = report(unauthorized_entry_with_drops(CLIENT_DIR))

        assert CACHE_SCOPE.principal_ref not in str(record.__dict__)

    def test_does_not_name_the_directory(self, report):
        [record] = report(unauthorized_entry_with_drops(CLIENT_DIR))

        assert CLIENT_DIR not in str(record.__dict__)

    def test_is_not_emitted_when_no_events_were_dropped(self, report):
        entry = unauthorized_entry_with_drops(CLIENT_DIR, dropped=0)

        assert report(entry) == []

    def test_is_not_emitted_for_an_authorized_entry(self, report):
        # The readers never count a drop against an authorized entry; a
        # count found on one is not a report of dropped events.
        entry = DirectoryContents(file_paths=[], folder_paths=[], dir_path=CLIENT_DIR)
        entry.dropped_events = DROPPED

        assert report(entry) == []

    def test_a_second_report_for_the_same_entry_emits_nothing(self, report):
        entry = unauthorized_entry_with_drops(CLIENT_DIR)
        report(entry)

        assert len(report(entry)) == 1


class TestReportDroppedEventsAtStreamEnd:
    @pytest.fixture
    def ended_stream_cache(self, cache_instance):
        """
        A stream's cache at stream end: two unauthorized entries with drops
        (two and five) and one authorized entry.
        """
        cache_instance.update(
            {
                _cache_key("/denied/"): unauthorized_entry_with_drops(
                    "/denied/", dropped=2
                ),
                _cache_key("/misrouted/"): unauthorized_entry_with_drops(
                    "/misrouted/", ListingOutcome.UNRECOGNIZED_NOT_FOUND, dropped=5
                ),
                _cache_key("/listed/"): DirectoryContents(
                    file_paths=[], folder_paths=[], dir_path="/listed/"
                ),
            }
        )
        return cache_instance

    def test_reports_each_unauthorized_entry_with_drops(
        self, ended_stream_cache, drop_reports
    ):
        storage_permissions_cache.report_dropped_events_at_stream_end(
            ended_stream_cache
        )

        assert sorted(r.dropped_events for r in drop_reports()) == [2, 5]

    def test_leaves_the_entries_in_the_cache(self, ended_stream_cache):
        keys_before = set(ended_stream_cache)

        storage_permissions_cache.report_dropped_events_at_stream_end(
            ended_stream_cache
        )

        assert set(ended_stream_cache) == keys_before

    def test_a_second_report_emits_nothing(self, ended_stream_cache, drop_reports):
        storage_permissions_cache.report_dropped_events_at_stream_end(
            ended_stream_cache
        )
        storage_permissions_cache.report_dropped_events_at_stream_end(
            ended_stream_cache
        )

        assert len(drop_reports()) == 2

    def test_emits_nothing_for_an_empty_cache(self, cache_instance, drop_reports):
        storage_permissions_cache.report_dropped_events_at_stream_end(cache_instance)

        assert drop_reports() == []


@pytest.mark.asyncio
class TestFetchDirContentsUnauthorizedRefetchDropReport:
    """
    Exit 1: an unauthorized storage-API refetch replaces the entry. The
    fetch-time line carries the replaced entry's drops, and is their only
    report.
    """

    @pytest.fixture(autouse=True)
    def replaced_entry_has_drops(self, unauthorized_entry):
        unauthorized_entry.dropped_events = DROPPED
        return unauthorized_entry

    @pytest.mark.parametrize("status, body, level, outcome", UNAUTHORIZED_ANSWERS)
    async def test_reports_the_drops_exactly_once(
        self, status, body, level, outcome, storage_answers, reports_of_the_drops
    ):
        storage_answers(status, body)

        await _fetch_dir_contents(CLIENT_DIR)

        assert len(reports_of_the_drops()) == 1

    @pytest.mark.parametrize("status, body, level, outcome", UNAUTHORIZED_ANSWERS)
    async def test_does_not_also_emit_the_drop_report(
        self, status, body, level, outcome, storage_answers, drop_reports
    ):
        storage_answers(status, body)

        await _fetch_dir_contents(CLIENT_DIR)

        assert drop_reports() == []

    async def test_a_later_report_for_the_replaced_entry_emits_nothing(
        self, storage_answers, replaced_entry_has_drops, drop_reports
    ):
        storage_answers(403)
        await _fetch_dir_contents(CLIENT_DIR)

        storage_permissions_cache.report_dropped_events(
            CACHE_SCOPE, replaced_entry_has_drops
        )

        assert drop_reports() == []


@pytest.mark.asyncio
class TestFetchDirContentsAuthorizedRefetchDropReport:
    """
    Exit 2: an authorized storage-API refetch replaces an unauthorized entry.
    No fetch-time line is written for an authorized listing, so the
    drop-report line reports the replaced entry's drops.
    """

    @pytest.mark.parametrize("status, body", AUTHORIZED_ANSWERS)
    async def test_reports_the_replaced_entrys_drops(
        self, status, body, storage_answers, unauthorized_entry, drop_reports
    ):
        unauthorized_entry.dropped_events = DROPPED
        storage_answers(status, body)

        await _fetch_dir_contents(CLIENT_DIR)

        [record] = drop_reports()
        assert record.dropped_events == DROPPED

    @pytest.mark.parametrize("status, body", AUTHORIZED_ANSWERS)
    async def test_reports_the_drops_exactly_once(
        self, status, body, storage_answers, unauthorized_entry, reports_of_the_drops
    ):
        unauthorized_entry.dropped_events = DROPPED
        storage_answers(status, body)

        await _fetch_dir_contents(CLIENT_DIR)

        assert len(reports_of_the_drops()) == 1

    async def test_describes_the_replaced_entry_not_the_new_listing(
        self, storage_answers, unauthorized_entry, drop_reports
    ):
        # The drops were against the 403 entry, so the line carries its
        # outcome and level, not the listing that replaced it.
        unauthorized_entry.dropped_events = DROPPED
        storage_answers(200)

        await _fetch_dir_contents(CLIENT_DIR)

        [record] = drop_reports()
        assert (record.listing_outcome, record.levelno) == ("forbidden", logging.INFO)

    @pytest.mark.parametrize("status, body", AUTHORIZED_ANSWERS)
    async def test_reports_nothing_when_no_events_were_dropped(
        self, status, body, storage_answers, unauthorized_entry, drop_reports
    ):
        storage_answers(status, body)

        await _fetch_dir_contents(CLIENT_DIR)

        assert drop_reports() == []


@pytest.mark.asyncio
class TestFetchDirContentsRedisHydrationDropReport:
    """
    Exit 3: Redis hydration in _fetch_dir_contents replaces an unauthorized
    entry. Hydration writes no fetch-time line, whatever the hydrated entry
    says, so the drop-report line reports the replaced entry's drops.
    """

    @pytest.fixture(params=[True, False], ids=["authorized", "unauthorized"])
    def redis_hydrates(self, request, mock_hydrate, mock_api_fetch):
        """Make Redis answer for ``CLIENT_DIR`` with a live entry."""
        mock_hydrate.return_value = DirectoryContents.from_redis(
            authorized=request.param,
            files=set() if request.param else None,
            folders=set() if request.param else None,
            expires_at=time.time() + 100,
            prev={},
            dir_path=CLIENT_DIR,
        )

    async def test_reports_the_replaced_entrys_drops(
        self, redis_hydrates, unauthorized_entry, drop_reports
    ):
        unauthorized_entry.dropped_events = DROPPED

        await _fetch_dir_contents(CLIENT_DIR)

        [record] = drop_reports()
        assert record.dropped_events == DROPPED

    async def test_reports_the_drops_exactly_once(
        self, redis_hydrates, unauthorized_entry, reports_of_the_drops
    ):
        unauthorized_entry.dropped_events = DROPPED

        await _fetch_dir_contents(CLIENT_DIR)

        assert len(reports_of_the_drops()) == 1

    async def test_reports_nothing_when_no_events_were_dropped(
        self, redis_hydrates, unauthorized_entry, drop_reports
    ):
        await _fetch_dir_contents(CLIENT_DIR)

        assert drop_reports() == []


@pytest.mark.asyncio
class TestFetchDirContentsDropReportRace:
    """
    A fetch reads the cache, then awaits Redis or the storage API. While it
    waits, another task on the stream installs an unauthorized entry under
    the same key and the readers drop events against it. That entry is the
    one the waiting fetch's install replaces, so its drops are reported once
    when that install lands, not lost to the entry the fetch first read.
    """

    @pytest.fixture
    def racing_install(self, mock_api_fetch, mock_hydrate, cache_instance):
        """
        Start a fetch of ``CLIENT_DIR`` that parks on ``waits_on`` ("redis"
        or "storage_api"), complete a second fetch of the same directory
        that installs a 403 entry, drop ``DROPPED`` events against that
        entry, then let the parked fetch install ``parked_result``.
        """

        async def _run(waits_on, parked_result):
            parked = asyncio.Event()
            release = asyncio.Event()
            racing_entry = DirectoryContents(
                dir_path=CLIENT_DIR, outcome=ListingOutcome.FORBIDDEN
            )

            async def _park_first_call(*_args):
                if parked.is_set():
                    return None if waits_on == "redis" else racing_entry
                parked.set()
                await release.wait()
                return parked_result

            if waits_on == "redis":
                mock_hydrate.side_effect = _park_first_call
                mock_api_fetch.return_value = racing_entry
            else:
                mock_api_fetch.side_effect = _park_first_call

            parked_fetch = asyncio.create_task(_fetch_dir_contents(CLIENT_DIR))
            await asyncio.wait_for(parked.wait(), timeout=1.0)

            installed = await _fetch_dir_contents(CLIENT_DIR)
            assert installed is racing_entry
            installed.dropped_events += DROPPED

            release.set()
            await asyncio.wait_for(parked_fetch, timeout=1.0)

        return _run

    @staticmethod
    def _listed():
        return DirectoryContents(file_paths=[], folder_paths=[], dir_path=CLIENT_DIR)

    @staticmethod
    def _forbidden():
        return DirectoryContents(dir_path=CLIENT_DIR, outcome=ListingOutcome.FORBIDDEN)

    @staticmethod
    def _hydrated():
        return DirectoryContents.from_redis(
            authorized=True,
            files=set(),
            folders=set(),
            expires_at=time.time() + 100,
            prev={},
            dir_path=CLIENT_DIR,
        )

    async def test_an_authorized_storage_api_install_reports_the_drops_once(
        self, racing_install, reports_of_the_drops
    ):
        await racing_install("storage_api", self._listed())

        assert len(reports_of_the_drops()) == 1

    async def test_an_authorized_storage_api_install_reports_them_as_drops(
        self, racing_install, reports_of_the_drops
    ):
        await racing_install("storage_api", self._listed())

        [record] = reports_of_the_drops()
        assert opens_with(record, DROP_REPORT_MESSAGE)

    async def test_an_unauthorized_storage_api_install_reports_the_drops_once(
        self, racing_install, reports_of_the_drops
    ):
        await racing_install("storage_api", self._forbidden())

        assert len(reports_of_the_drops()) == 1

    async def test_an_unauthorized_storage_api_install_reports_them_at_fetch_time(
        self, racing_install, reports_of_the_drops
    ):
        await racing_install("storage_api", self._forbidden())

        [record] = reports_of_the_drops()
        assert opens_with(record, UNAUTHORIZED_LISTING_MESSAGE)

    async def test_a_redis_install_reports_the_drops_once(
        self, racing_install, reports_of_the_drops
    ):
        await racing_install("redis", self._hydrated())

        assert len(reports_of_the_drops()) == 1


@pytest.mark.asyncio
class TestInitCacheForUserDropReport:
    """
    Exit 4: a filter update that no longer names a directory removes its
    entry from the stream's cache, and the entry's drops are reported then.
    """

    #: A directory no filter in ``filters()`` names.
    DROPPED_DIR = "/no-longer-filtered/"

    async def test_reports_the_removed_entrys_drops(self, cache_instance, drop_reports):
        cache_instance[_cache_key(self.DROPPED_DIR)] = unauthorized_entry_with_drops(
            self.DROPPED_DIR
        )

        await init_cache_for_user(CACHE_SCOPE, filters())

        [record] = drop_reports()
        assert record.dropped_events == DROPPED

    async def test_reports_nothing_for_a_removed_entry_without_drops(
        self, cache_instance, drop_reports
    ):
        cache_instance[_cache_key(self.DROPPED_DIR)] = unauthorized_entry_with_drops(
            self.DROPPED_DIR, dropped=0
        )

        await init_cache_for_user(CACHE_SCOPE, filters())

        assert drop_reports() == []

    async def test_does_not_report_an_entry_a_filter_still_names(
        self, cache_instance, drop_reports
    ):
        # The entry stays, so its drops are reported when it does leave.
        cache_instance[_cache_key("a/")] = unauthorized_entry_with_drops("a/")

        await init_cache_for_user(CACHE_SCOPE, filters())

        assert drop_reports() == []
