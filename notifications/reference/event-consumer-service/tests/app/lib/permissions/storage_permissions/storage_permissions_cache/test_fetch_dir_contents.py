# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import time

import pytest
import pytest_asyncio

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import cache_writer_registry
from app.lib.permissions.storage_permissions import redis_cache
from app.lib.permissions.storage_permissions import storage_permissions_cache
from app.lib.permissions.storage_permissions.directory_contents import (
    DirectoryContents,
    ListingOutcome,
)

# noinspection PyProtectedMember
from app.lib.permissions.storage_permissions.storage_permissions_cache import (
    get_parent_resource,
    _parent_folder_path,
    _cache_key,
    _fetch_dir_contents,
)
from tests.fixtures.cache_scope import CACHE_SCOPE, CACHE_SCOPE_KEY
from tests.fixtures.storage_listing_bodies import AZURE_EMPTY_LISTING_BODY
from tests.app.lib.permissions.storage_permissions.storage_permissions_cache.samples import (
    CLIENT_DIR,
    SCOPE_KEY,
)


@pytest.mark.asyncio
class TestFetchParentResource:
    async def test_gets_the_parent_folder_path(self, mocker):
        spy = mocker.patch.object(storage_permissions_cache, "_parent_folder_path")
        await get_parent_resource("test-address")
        spy.assert_called_once_with("test-address")

    async def test_fetches_the_dir_contents_object_from_cache(self, mock_fetch, mocker):
        mocker.patch.object(
            storage_permissions_cache, "_parent_folder_path", return_value="path"
        )
        await get_parent_resource("")
        mock_fetch.assert_called_once_with("path")

    async def test_returns_fetch_results(self):
        assert await get_parent_resource("") == "fetch-response"


class TestParentFolderPath:
    @pytest.mark.parametrize("path", ["a/b/c", "a/b/c/", "a/b/file.usd"])
    def test_always_returns_parent_folder_path(self, path):
        assert _parent_folder_path(path) == "a/b/"


class TestCacheKey:
    def test_combines_cache_string_with_the_path(self):
        assert _cache_key("test-path") == "storage-permissions:test-path"


@pytest.mark.asyncio
class TestFetchDirContents:
    @pytest.fixture
    def cache_key(self):
        return "test-key"

    @pytest.fixture(autouse=True)
    def cache_key_mock(self, cache_key, mocker):
        return mocker.patch.object(
            storage_permissions_cache, "_cache_key", return_value=cache_key
        )

    async def test_gets_cache_key(self, cache_key_mock):
        await _fetch_dir_contents("test-address")
        cache_key_mock.assert_called_once_with("test-address")

    class TestWithCacheHit:
        @pytest.fixture
        def dir_contents(self):
            return DirectoryContents(file_paths=[], folder_paths=[])

        @pytest_asyncio.fixture(autouse=True)
        async def setup_teardown_cache(self, cache_key, dir_contents, cache_instance):
            cache_instance[cache_key] = dir_contents

            yield

            del cache_instance[cache_key]

        async def test_returns_dir_contents(self, dir_contents):
            assert await _fetch_dir_contents("") == dir_contents

        async def test_doesnt_fetch_from_api(self, mock_api_fetch):
            await _fetch_dir_contents("")
            mock_api_fetch.assert_not_called()

        async def test_does_fetch_from_api_if_dir_contents_expired(
            self, mock_api_fetch, dir_contents, mocker
        ):
            mocker.patch.object(dir_contents, "expired", return_value=True)
            await _fetch_dir_contents("")
            assert mock_api_fetch.call_count == 1

        async def test_absorbs_disappeared_paths_on_refresh(
            self, cache_key, mock_api_fetch, dir_contents, mocker, cache_instance
        ):
            dir_contents.authorized = True
            dir_contents.resource_paths = {"a", "b"}
            mocker.patch.object(dir_contents, "expired", return_value=True)

            new_contents = DirectoryContents(file_paths=["a"], folder_paths=[])
            mock_api_fetch.return_value = new_contents

            result = await _fetch_dir_contents("")

            assert result is new_contents
            assert "b" in result.previously_visible_paths

        async def test_does_not_absorb_when_old_entry_was_unauthorized(
            self, cache_key, mock_api_fetch, dir_contents, mocker, cache_instance
        ):
            dir_contents.authorized = False
            mocker.patch.object(dir_contents, "expired", return_value=True)

            new_contents = DirectoryContents(file_paths=["a"], folder_paths=[])
            mock_api_fetch.return_value = new_contents

            result = await _fetch_dir_contents("")

            assert result.previously_visible_paths == {}

        async def test_does_not_absorb_when_new_entry_is_unauthorized(
            self, cache_key, mock_api_fetch, dir_contents, mocker, cache_instance
        ):
            dir_contents.authorized = True
            dir_contents.resource_paths = {"a"}
            mocker.patch.object(dir_contents, "expired", return_value=True)

            new_contents = DirectoryContents()
            mock_api_fetch.return_value = new_contents

            result = await _fetch_dir_contents("")

            assert result.previously_visible_paths == {}

    class TestWithCacheMiss:
        @pytest_asyncio.fixture(autouse=True)
        async def teardown_cache(self, cache_key, cache_instance):
            try:
                del cache_instance[cache_key]
            except KeyError:
                pass

            yield

            try:
                del cache_instance[cache_key]
            except KeyError:
                pass

        async def test_fetches_from_storage_api(self, mock_api_fetch):
            await _fetch_dir_contents("test-address")
            mock_api_fetch.assert_called_once_with("test-address")

        async def test_sets_result_of_fetch_in_dict_with_cache_key(
            self, cache_key, mock_api_fetch, cache_instance
        ):
            await _fetch_dir_contents("test-address")
            assert cache_instance[cache_key] == mock_api_fetch.return_value

        async def test_returns_results_of_fetch(self, mock_api_fetch):
            expected = mock_api_fetch.return_value
            assert await _fetch_dir_contents("test-address") == expected

        async def test_does_not_debounce_initial_unauthorized_result(
            self, mock_api_fetch, freezer
        ):
            mock_api_fetch.return_value = DirectoryContents()
            result = await _fetch_dir_contents("test-address")
            assert result.expires_at == 0

    class TestUnauthorizedRecheck:
        @pytest_asyncio.fixture(autouse=True)
        async def setup_expired_entry(self, cache_key, cache_instance):
            cache_instance[cache_key] = DirectoryContents()
            yield
            try:
                del cache_instance[cache_key]
            except KeyError:
                pass

        async def test_applies_debounce_ttl(self, mock_api_fetch, freezer):
            mock_api_fetch.return_value = DirectoryContents()
            result = await _fetch_dir_contents("test-address")
            expected = (
                time.time() + _settings_module.settings.unauthorized_recheck_seconds
            )
            assert result.expires_at == expected

        async def test_fetches_from_api(self, mock_api_fetch):
            mock_api_fetch.return_value = DirectoryContents()
            await _fetch_dir_contents("test-address")
            mock_api_fetch.assert_called_once_with("test-address")

        async def test_authorized_recheck_uses_full_ttl(self, mock_api_fetch, freezer):
            mock_api_fetch.return_value = DirectoryContents(
                file_paths=["a"], folder_paths=[]
            )
            result = await _fetch_dir_contents("test-address")
            expected = time.time() + _settings_module.settings.permissions_ttl_seconds
            assert result.expires_at == expected


# --------------------------------------------------------------------------
# _fetch_dir_contents against the storage API's real answers (b.54z)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
class TestFetchDirContentsByListingOutcome:
    @pytest.fixture
    def expired_entry_holding_a_file(self, cache_instance, freezer):
        """Seed an authorized entry that listed one file and has expired."""
        entry = DirectoryContents(
            file_paths=[f"{CLIENT_DIR}file.usd"],
            folder_paths=[],
            dir_path=CLIENT_DIR,
            outcome=ListingOutcome.LISTED,
        )
        entry.expires_at = time.time() - 1
        cache_instance[_cache_key(CLIENT_DIR)] = entry
        return entry

    async def test_empty_listing_on_the_initial_fetch_gets_the_full_ttl(
        self, storage_answers, freezer
    ):
        storage_answers(404, AZURE_EMPTY_LISTING_BODY)

        result = await _fetch_dir_contents(CLIENT_DIR)

        expected = time.time() + _settings_module.settings.permissions_ttl_seconds
        assert result.expires_at == expected

    async def test_empty_listing_on_a_recheck_gets_the_full_ttl(
        self, storage_answers, unauthorized_entry, freezer
    ):
        storage_answers(404, AZURE_EMPTY_LISTING_BODY)

        result = await _fetch_dir_contents(CLIENT_DIR)

        expected = time.time() + _settings_module.settings.permissions_ttl_seconds
        assert result.expires_at == expected

    async def test_empty_listing_refresh_keeps_vanished_files_deletable(
        self, storage_answers, expired_entry_holding_a_file
    ):
        storage_answers(404, AZURE_EMPTY_LISTING_BODY)

        result = await _fetch_dir_contents(CLIENT_DIR)

        assert f"{CLIENT_DIR}file.usd" in result.previously_visible_paths

    async def test_forbidden_recheck_does_not_list_again_inside_the_window(
        self, storage_answers, unauthorized_entry, freezer
    ):
        listing = storage_answers(403)
        await _fetch_dir_contents(CLIENT_DIR)
        freezer.tick(_settings_module.settings.unauthorized_recheck_seconds - 1)

        await _fetch_dir_contents(CLIENT_DIR)

        assert listing.call_count == 1

    async def test_empty_listing_is_mirrored_to_redis_as_authorized_with_the_full_ttl(
        self, storage_answers, patch_writer_for_op, freezer
    ):
        storage_answers(404, AZURE_EMPTY_LISTING_BODY)

        await _fetch_dir_contents(CLIENT_DIR)

        assert patch_writer_for_op.ops == [
            redis_cache.replace_dir(
                scope_key=CACHE_SCOPE_KEY,
                dir_path=CLIENT_DIR,
                files=frozenset(),
                folders=frozenset(),
                authorized=True,
                expires_at=time.time()
                + _settings_module.settings.permissions_ttl_seconds,
                prev={},
            )
        ]


# --------------------------------------------------------------------------
# Per-mutation write-through replace_dir Op (Bee oo / Epic .nd)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
class TestFetchDirContentsReplaceDirOp:
    @pytest.fixture
    def cache_key(self):
        return "test-key"

    @pytest.fixture(autouse=True)
    def cache_key_mock(self, cache_key, mocker):
        return mocker.patch.object(
            storage_permissions_cache, "_cache_key", return_value=cache_key
        )

    @pytest_asyncio.fixture
    async def empty_cache(self, cache_key, cache_instance):
        try:
            del cache_instance[cache_key]
        except KeyError:
            pass
        yield cache_instance
        try:
            del cache_instance[cache_key]
        except KeyError:
            pass

    async def test_enqueues_one_replace_dir_op_on_cache_miss(
        self, empty_cache, mock_api_fetch, patch_writer_for_op, freezer
    ):
        new_contents = DirectoryContents(
            file_paths=["a", "b"],
            folder_paths=["d1"],
            dir_path="some/dir/",
        )
        mock_api_fetch.return_value = new_contents

        await _fetch_dir_contents("some/dir/")

        assert patch_writer_for_op.ops == [
            redis_cache.replace_dir(
                scope_key=SCOPE_KEY,
                dir_path="some/dir/",
                files=frozenset({"a", "b"}),
                folders=frozenset({"d1"}),
                authorized=True,
                expires_at=new_contents.expires_at,
                prev={},
            )
        ]

    async def test_enqueues_one_replace_dir_op_on_expired_refresh(
        self, cache_key, cache_instance, mock_api_fetch, patch_writer_for_op, freezer
    ):
        # Seed cache with an expired entry. The expired-refresh code path
        # is the same as cache miss (both fall through to the API fetch +
        # enqueue).
        old = DirectoryContents(file_paths=["x"], folder_paths=[])
        old.expires_at = time.time() - 1
        cache_instance[cache_key] = old

        new_contents = DirectoryContents(
            file_paths=["x"], folder_paths=[], dir_path="some/dir/"
        )
        mock_api_fetch.return_value = new_contents

        await _fetch_dir_contents("some/dir/")

        # Exactly one Op (replace_dir), and it is for this dir.
        assert len(patch_writer_for_op.ops) == 1
        assert isinstance(patch_writer_for_op.ops[0], redis_cache.replace_dir)
        assert patch_writer_for_op.ops[0].dir_path == "some/dir/"

        # Cleanup.
        try:
            del cache_instance[cache_key]
        except KeyError:
            pass

    async def test_no_op_on_cache_hit_not_expired(
        self,
        cache_key,
        cache_instance,
        mock_api_fetch,
        patch_writer_for_op,
        freezer,
    ):
        # Seed cache with a fresh, non-expired entry.
        live = DirectoryContents(file_paths=["a"], folder_paths=[])
        cache_instance[cache_key] = live

        await _fetch_dir_contents("some/dir/")

        assert patch_writer_for_op.ops == []
        mock_api_fetch.assert_not_called()

        try:
            del cache_instance[cache_key]
        except KeyError:
            pass

    async def test_replace_dir_payload_reflects_post_absorb_prev_state(
        self,
        cache_key,
        cache_instance,
        mock_api_fetch,
        patch_writer_for_op,
        mocker,
        freezer,
    ):
        # Seed cache with an authorized old entry whose resource_paths
        # contains a path that will disappear in the new fetch. The new
        # entry must absorb that disappeared path into its
        # ``previously_visible_paths`` BEFORE the replace_dir Op is
        # enqueued, so the Op carries the right `prev=` mapping.
        mocker.patch.object(
            _settings_module.settings, "previously_visible_paths_ttl_seconds", 100
        )

        old = DirectoryContents(file_paths=["a", "disappears"], folder_paths=[])
        old.expires_at = time.time() - 1
        cache_instance[cache_key] = old

        new_contents = DirectoryContents(
            file_paths=["a"], folder_paths=[], dir_path="some/dir/"
        )
        mock_api_fetch.return_value = new_contents

        await _fetch_dir_contents("some/dir/")

        assert len(patch_writer_for_op.ops) == 1
        op = patch_writer_for_op.ops[0]
        assert isinstance(op, redis_cache.replace_dir)
        assert "disappears" in op.prev
        assert op.prev["disappears"] == time.time() + 100

        try:
            del cache_instance[cache_key]
        except KeyError:
            pass


@pytest.mark.asyncio
# `mock_hydrate` makes Redis hydration a miss, so a fetch with Redis enabled
# falls through to the storage API and reaches the write-through.
@pytest.mark.usefixtures("isolated_registry", "unwarned", "mock_hydrate")
class TestFetchDirContentsReplaceDirSkipIsCounted:
    """
    A storage-API miss whose ``replace_dir`` Op finds no active writer is
    counted as a skip in ``cache_writer.skips``, through the REAL
    ``writer_for_op()`` -- ``patch_writer_for_op`` replaces exactly the
    function that does the counting, so it is not used here. Only the
    metrics singleton is faked, Redis hydration is forced to miss, and the
    ContextVar and writer registry are isolated per test (the binding
    fixtures are in the parent directory's conftest.py).
    """

    @pytest.fixture
    def cache_key(self):
        return "test-key"

    @pytest.fixture(autouse=True)
    def cache_key_mock(self, cache_key, mocker):
        return mocker.patch.object(
            storage_permissions_cache, "_cache_key", return_value=cache_key
        )

    @pytest_asyncio.fixture
    async def empty_cache(self, cache_key, cache_instance):
        try:
            del cache_instance[cache_key]
        except KeyError:
            pass
        yield cache_instance
        try:
            del cache_instance[cache_key]
        except KeyError:
            pass

    @pytest.fixture
    def bound_registered(self, bound_unregistered, writer):
        cache_writer_registry._writer_registry[CACHE_SCOPE_KEY] = writer
        return writer

    @pytest.fixture
    def storage_listing(self, mock_api_fetch):
        mock_api_fetch.return_value = DirectoryContents(
            file_paths=["a"], folder_paths=["d1"], dir_path="some/dir/"
        )
        return mock_api_fetch

    async def test_unbound_miss_records_one_unbound_skip(
        self, empty_cache, storage_listing, redis_enabled, unbound, skip_metrics
    ):
        await _fetch_dir_contents("some/dir/")

        skip_metrics.record_skip.assert_called_once_with("unbound", None)

    async def test_unregistered_miss_records_one_skip_naming_the_queue_ref(
        self,
        empty_cache,
        storage_listing,
        redis_enabled,
        bound_unregistered,
        skip_metrics,
    ):
        await _fetch_dir_contents("some/dir/")

        skip_metrics.record_skip.assert_called_once_with(
            "unregistered", CACHE_SCOPE.queue_ref
        )

    async def test_registered_writer_receives_the_replace_dir_op(
        self, empty_cache, storage_listing, redis_enabled, bound_registered
    ):
        await _fetch_dir_contents("some/dir/")

        assert [type(op) for op in bound_registered.ops] == [redis_cache.replace_dir]

    async def test_registered_writer_records_no_skip(
        self,
        empty_cache,
        storage_listing,
        redis_enabled,
        bound_registered,
        skip_metrics,
    ):
        await _fetch_dir_contents("some/dir/")

        skip_metrics.record_skip.assert_not_called()

    @pytest.mark.parametrize(
        "binding", ["unbound", "bound_unregistered"], indirect=True
    )
    async def test_redis_disabled_records_no_skip(
        self, empty_cache, storage_listing, redis_disabled, binding, skip_metrics
    ):
        await _fetch_dir_contents("some/dir/")

        skip_metrics.record_skip.assert_not_called()

    @pytest.mark.parametrize(
        "binding", ["unbound", "bound_unregistered"], indirect=True
    )
    async def test_cache_hit_records_no_skip(
        self,
        cache_key,
        empty_cache,
        storage_listing,
        redis_enabled,
        binding,
        skip_metrics,
    ):
        # The cache-hit early return builds no Op, so it never asks for a
        # writer and there is nothing to skip.
        empty_cache[cache_key] = DirectoryContents(file_paths=["a"], folder_paths=[])

        await _fetch_dir_contents("some/dir/")

        skip_metrics.record_skip.assert_not_called()
