# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import AsyncMock

import pytest

from app.lib.permissions.storage_permissions import storage_permissions
from app.lib.permissions.storage_permissions.directory_contents import (
    DirectoryContents,
    ListingOutcome,
)

from app.lib.permissions.storage_permissions.storage_permissions import (
    can_access_deleted_event,
    can_access_created_event,
    can_access_dir_created_event,
    can_access_dir_deleted_event,
)
from tests.app.lib.permissions.storage_permissions.storage_permissions.samples import (
    AUTHORIZED_OUTCOMES,
    UNAUTHORIZED_OUTCOMES,
    listing,
)


@pytest.fixture
def mock_authorized(mocker, authorized_dir_contents):
    mocker.patch.object(
        storage_permissions.cache,
        "get_parent_resource",
        return_value=authorized_dir_contents,
    )


@pytest.fixture
def mock_unauthorized(mocker, unauthorized_dir_contents):
    mocker.patch.object(
        storage_permissions.cache,
        "get_parent_resource",
        return_value=unauthorized_dir_contents,
    )


@pytest.fixture
def mock_can_access_dir(mocker):
    return mocker.patch.object(storage_permissions, "_can_access_dir")


@pytest.fixture
def spy_dir_was_not_deleted(mocker) -> AsyncMock:
    return mocker.patch.object(storage_permissions, "_dir_was_not_deleted")


@pytest.mark.asyncio
class TestCanAccessCreatedEvent:
    async def test_gets_parent_resource_for_event_resource(
        self, rabbitmq_message, mocker
    ):
        spy = mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=DirectoryContents(),
        )
        await can_access_created_event(rabbitmq_message)
        spy.assert_called_once_with("test-address")

    class TestWhenAuthorizedForParentResource:
        @pytest.fixture(autouse=True)
        def mock_authorization(self, mock_authorized):
            pass

        async def test_returns_true(self, rabbitmq_message):
            assert await can_access_created_event(rabbitmq_message) is True

        async def test_adds_file_path_to_parent_resource(
            self, rabbitmq_message, authorized_dir_contents, mocker
        ):
            spy = mocker.patch.object(authorized_dir_contents, "add_file_path")
            await can_access_created_event(rabbitmq_message)
            spy.assert_called_once_with("test-address")

    class TestWhenNotAuthorizedForParentResource:
        @pytest.fixture(autouse=True)
        def setup_unauthorized(self, mock_unauthorized):
            pass

        async def test_returns_false(self, rabbitmq_message):
            assert await can_access_created_event(rabbitmq_message) is False

        async def test_doesnt_add_file_path_to_parent_resource(
            self, rabbitmq_message, unauthorized_dir_contents, mocker
        ):
            spy = mocker.patch.object(unauthorized_dir_contents, "add_file_path")
            await can_access_created_event(rabbitmq_message)
            spy.assert_not_called()

        async def test_counts_the_drop_against_the_parent_entry(
            self, rabbitmq_message, unauthorized_dir_contents
        ):
            await can_access_created_event(rabbitmq_message)
            assert unauthorized_dir_contents.dropped_events == 1

    async def test_does_not_count_a_delivered_event_as_a_drop(
        self, rabbitmq_message, authorized_dir_contents, mock_authorized
    ):
        await can_access_created_event(rabbitmq_message)
        assert authorized_dir_contents.dropped_events == 0


@pytest.mark.asyncio
class TestCanAccessDeletedEvent:
    async def test_gets_parent_resource_for_event_resource(
        self, rabbitmq_message, mocker
    ):
        spy = mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=DirectoryContents(),
        )
        await can_access_deleted_event(rabbitmq_message)
        spy.assert_called_once_with("test-address")

    async def test_returns_true_when_path_in_resource_paths(
        self, rabbitmq_message, authorized_dir_contents, mocker
    ):
        authorized_dir_contents.resource_paths = {"test-address"}

        mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=authorized_dir_contents,
        )

        assert await can_access_deleted_event(rabbitmq_message) is True

    async def test_removes_path_from_resource_paths_on_delete(
        self, rabbitmq_message, authorized_dir_contents, mocker
    ):
        authorized_dir_contents.resource_paths = {
            "test-address",
            "other-file",
        }

        mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=authorized_dir_contents,
        )

        await can_access_deleted_event(rabbitmq_message)

        assert "test-address" not in authorized_dir_contents.resource_paths
        assert "other-file" in authorized_dir_contents.resource_paths

    async def test_returns_false_when_not_authorized_for_parent_resource(
        self, rabbitmq_message, unauthorized_dir_contents, mocker
    ):
        mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=unauthorized_dir_contents,
        )
        assert await can_access_deleted_event(rabbitmq_message) is False

    async def test_counts_the_drop_when_not_authorized_for_parent_resource(
        self, rabbitmq_message, unauthorized_dir_contents, mock_unauthorized
    ):
        await can_access_deleted_event(rabbitmq_message)
        assert unauthorized_dir_contents.dropped_events == 1

    async def test_returns_true_when_path_in_previously_visible_paths(
        self, rabbitmq_message, authorized_dir_contents, mocker
    ):
        mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=authorized_dir_contents,
        )
        mocker.patch.object(
            authorized_dir_contents,
            "consume_previously_visible_path",
            return_value=True,
        )

        assert await can_access_deleted_event(rabbitmq_message) is True

    async def test_consumes_previously_visible_path(
        self, rabbitmq_message, authorized_dir_contents, mocker
    ):
        mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=authorized_dir_contents,
        )
        spy = mocker.patch.object(
            authorized_dir_contents,
            "consume_previously_visible_path",
            return_value=True,
        )

        await can_access_deleted_event(rabbitmq_message)
        spy.assert_called_once_with("test-address")

    async def test_returns_false_when_path_not_in_any_set(
        self, rabbitmq_message, authorized_dir_contents, mocker
    ):
        mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=authorized_dir_contents,
        )

        assert await can_access_deleted_event(rabbitmq_message) is False


@pytest.mark.asyncio
class TestCanAccessDirCreatedEvent:
    async def test_gets_parent_resource_for_event_resource(
        self, rabbitmq_message, mock_can_access_dir, mocker
    ):
        mock_can_access_dir.return_value = False
        spy = mocker.patch.object(storage_permissions.cache, "get_parent_resource")
        await can_access_dir_created_event(rabbitmq_message)
        spy.assert_called_once_with("test-address")

    class TestWhenNotAuthorizedForParentResource:
        @pytest.fixture(autouse=True)
        def setup_unauthorized(self, mock_unauthorized):
            pass

        async def test_returns_false(self, rabbitmq_message):
            assert await can_access_dir_created_event(rabbitmq_message) is False

        async def test_doesnt_check_with_api_for_access(
            self, rabbitmq_message, unauthorized_dir_contents, mock_can_access_dir
        ):
            await can_access_dir_created_event(rabbitmq_message)
            mock_can_access_dir.assert_not_called()

        async def test_doesnt_add_folder_path_to_parent_resource(
            self, rabbitmq_message, unauthorized_dir_contents, mocker
        ):
            spy = mocker.patch.object(unauthorized_dir_contents, "add_folder_path")
            await can_access_dir_created_event(rabbitmq_message)
            spy.assert_not_called()

        async def test_counts_the_drop_against_the_parent_entry(
            self, rabbitmq_message, unauthorized_dir_contents
        ):
            await can_access_dir_created_event(rabbitmq_message)
            assert unauthorized_dir_contents.dropped_events == 1

    class TestWhenTheNewFolderListsAs:
        @pytest.fixture(autouse=True)
        def mock_authorization(self, mock_authorized):
            pass

        @pytest.mark.parametrize("outcome", AUTHORIZED_OUTCOMES)
        async def test_an_authorized_listing_delivers_the_event(
            self, outcome, rabbitmq_message, mock_direct_fetch
        ):
            # An empty-listing 404 for the new folder is the storage API's
            # answer to a principal that may list it.
            mock_direct_fetch.return_value = listing(outcome)
            assert await can_access_dir_created_event(rabbitmq_message) is True

        @pytest.mark.parametrize("outcome", UNAUTHORIZED_OUTCOMES)
        async def test_an_unauthorized_listing_drops_the_event(
            self, outcome, rabbitmq_message, mock_direct_fetch
        ):
            mock_direct_fetch.return_value = listing(outcome)
            assert await can_access_dir_created_event(rabbitmq_message) is False

    class TestWhenAuthorizedForParentResource:
        @pytest.fixture(autouse=True)
        def mock_authorization(self, mock_authorized):
            pass

        async def test_returns_false_when_the_dir_is_already_cached(
            self, authorized_dir_contents, rabbitmq_message, mock_can_access_dir
        ):
            authorized_dir_contents.add_folder_path("test-address")
            assert await can_access_dir_created_event(rabbitmq_message) is False
            mock_can_access_dir.assert_not_called()

        class TestWhenAuthorizedForTheDir:
            @pytest.fixture(autouse=True)
            def mock_cached_dir_results(self, mock_can_access_dir):
                mock_can_access_dir.return_value = True

            async def test_returns_true(self, rabbitmq_message):
                assert await can_access_dir_created_event(rabbitmq_message) is True

            async def test_adds_folder_path_to_parent_resource(
                self, rabbitmq_message, authorized_dir_contents, mocker
            ):
                spy = mocker.patch.object(authorized_dir_contents, "add_folder_path")
                await can_access_dir_created_event(rabbitmq_message)
                spy.assert_called_once_with("test-address")

        class TestWhenNotAuthorizedForTheDir:
            @pytest.fixture(autouse=True)
            def mock_cached_dir_results(self, mock_can_access_dir):
                mock_can_access_dir.return_value = False

            async def test_returns_false(self, rabbitmq_message):
                assert await can_access_dir_created_event(rabbitmq_message) is False

            async def test_doesnt_add_folder_path_to_parent_resource(
                self, rabbitmq_message, authorized_dir_contents, mocker
            ):
                spy = mocker.patch.object(authorized_dir_contents, "add_folder_path")
                await can_access_dir_created_event(rabbitmq_message)
                spy.assert_not_called()


@pytest.mark.asyncio
class TestCanAccessDirDeletedEvent:
    async def test_gets_parent_resource_for_event_resource(
        self, rabbitmq_message, mocker
    ):
        spy = mocker.patch.object(storage_permissions.cache, "get_parent_resource")
        await can_access_dir_deleted_event(rabbitmq_message)
        spy.assert_called_once_with("test-address")

    class TestWhenNotAuthorizedForParentResource:
        @pytest.fixture(autouse=True)
        def setup_unauthorized(self, mock_unauthorized):
            pass

        async def test_returns_false(self, rabbitmq_message):
            assert await can_access_dir_deleted_event(rabbitmq_message) is False

        async def test_doesnt_check_with_api_to_see_if_the_folder_was_really_deleted(
            self, rabbitmq_message, spy_dir_was_not_deleted
        ):
            await can_access_dir_deleted_event(rabbitmq_message)
            spy_dir_was_not_deleted.assert_not_called()

        async def test_counts_the_drop_against_the_parent_entry(
            self, rabbitmq_message, unauthorized_dir_contents
        ):
            await can_access_dir_deleted_event(rabbitmq_message)
            assert unauthorized_dir_contents.dropped_events == 1

    class TestWhenTheKnownFolderListsAs:
        """
        The deleted folder's own listing decides whether the delete is real.
        Only a 200 listing means it still holds blobs; an empty-listing 404 is
        authorized but means the folder is gone, so the delete is delivered.
        """

        @pytest.fixture(autouse=True)
        def known_folder(self, mock_authorized, authorized_dir_contents):
            authorized_dir_contents.folders.add("test-address")

        async def test_a_listed_folder_drops_the_synthetic_delete(
            self, rabbitmq_message, mock_direct_fetch
        ):
            mock_direct_fetch.return_value = listing(ListingOutcome.LISTED)
            assert await can_access_dir_deleted_event(rabbitmq_message) is False

        @pytest.mark.parametrize(
            "outcome", [ListingOutcome.EMPTY_LISTING, *UNAUTHORIZED_OUTCOMES]
        )
        async def test_any_other_listing_delivers_the_delete(
            self, outcome, rabbitmq_message, mock_direct_fetch
        ):
            mock_direct_fetch.return_value = listing(outcome)
            assert await can_access_dir_deleted_event(rabbitmq_message) is True

    class TestWhenAuthorizedForParentResource:
        @pytest.fixture(autouse=True)
        def mock_authorization(self, mock_authorized):
            pass

        class TestButNotAuthorizedForTheDir:
            async def test_returns_false(self, rabbitmq_message):
                assert await can_access_dir_deleted_event(rabbitmq_message) is False

            async def test_no_check_with_api_to_see_if_the_folder_was_really_deleted(
                self, rabbitmq_message, spy_dir_was_not_deleted
            ):
                await can_access_dir_deleted_event(rabbitmq_message)
                spy_dir_was_not_deleted.assert_not_called()

            async def test_doesnt_try_to_remove_folder_path_from_parent_resource_cache(
                self, rabbitmq_message, authorized_dir_contents, mocker
            ):
                spy = mocker.patch.object(authorized_dir_contents, "remove_folder_path")
                await can_access_dir_deleted_event(rabbitmq_message)
                spy.assert_not_called()

        class TestAndIsAuthorizedForDir:
            @pytest.fixture(autouse=True)
            def mock_cached_dir_results(self, authorized_dir_contents):
                authorized_dir_contents.folders.add("test-address")

            class TestWhenTheFolderWasActuallyDeleted:
                @pytest.fixture(autouse=True)
                def mock_dir_was_not_deleted(self, mocker):
                    mocker.patch.object(
                        storage_permissions, "_dir_was_not_deleted", return_value=False
                    )

                async def test_returns_true(self, rabbitmq_message):
                    assert await can_access_dir_deleted_event(rabbitmq_message) is True

                async def test_removes_the_folder_path_from_parent_resource_cache(
                    self, rabbitmq_message, authorized_dir_contents, mocker
                ):
                    spy = mocker.patch.object(
                        authorized_dir_contents, "remove_folder_path"
                    )
                    await can_access_dir_deleted_event(rabbitmq_message)
                    spy.assert_called_once_with("test-address")

            class TestWhenTheFolderWasNotActuallyDeleted:
                async def test_returns_false(self, rabbitmq_message, mocker):
                    mocker.patch.object(
                        storage_permissions, "_dir_was_not_deleted", return_value=True
                    )
                    assert await can_access_dir_deleted_event(rabbitmq_message) is False
