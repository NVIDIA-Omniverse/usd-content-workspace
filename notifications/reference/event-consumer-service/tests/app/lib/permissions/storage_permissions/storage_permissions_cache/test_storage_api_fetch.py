# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json

import pytest
import pytest_asyncio
from notification_common.errors.errors import ServerError, AuthenticationError
from notification_common.http_client.http_client import http_client

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import storage_api
from app.lib.permissions.storage_permissions.directory_contents import ListingOutcome

from app.lib.permissions.storage_permissions.storage_api import fetch_from_storage_api
from tests.fixtures.mock_http_response import MockHttpResponse
from tests.fixtures.storage_listing_bodies import (
    AZURE_EMPTY_LISTING_BODY,
    EMPTY_LISTING_BODIES,
    EMPTY_LISTING_IDS,
    UNRECOGNIZED_NOT_FOUND_BODIES,
    UNRECOGNIZED_NOT_FOUND_IDS,
    UNSUPPORTED_ADDRESS_BODY,
)


class TestIsUnsupportedAddressResponse:
    @pytest.mark.parametrize(
        "body",
        [
            '{"type":"about:blank","status":400,"title":"Bad Request",'
            '"detail":"resource address is not supported"}',
            '{"detail": "Resource Address Is Not Supported"}',
            '{"detail": "  resource address is not supported  "}',
            "resource address is not supported",
        ],
    )
    def test_true_for_unsupported_address(self, body):
        assert storage_api._is_unsupported_address_response(body) is True

    @pytest.mark.parametrize(
        "body",
        [
            '{"detail": "malformed request"}',
            '{"status": 400}',
            "some other error",
            "",
        ],
    )
    def test_false_for_anything_else(self, body):
        assert storage_api._is_unsupported_address_response(body) is False


#: The body of a storage API 401, which must reach the log but not the client.
_UPSTREAM_401_BODY = "internal-detail-from-storage-api"


@pytest.mark.asyncio
class TestFetchFromStorageApi:
    @pytest_asyncio.fixture(autouse=True)
    async def manage_http_session(self, mock_api_fetch, mocker):
        mocker.patch.object(
            _settings_module,
            "storage_endpoint",
            return_value="storage-endpoint/",
        )
        await http_client.open()

        yield

        await http_client.close()

    @pytest.fixture
    def http_response(self):
        return MockHttpResponse()

    @pytest.fixture(autouse=True)
    def mock_http_request(self, http_response, mocker):
        future = asyncio.Future()
        future.set_result(http_response)
        return mocker.patch.object(http_client.session, "get", return_value=future)

    @pytest.fixture
    def url(self):
        return "storage-endpoint/v1beta/filefolder/list/test%2Fad"

    async def test_makes_http_call_to_api(self, url, mock_http_request):
        await fetch_from_storage_api("test/ad")

        mock_http_request.assert_called_once_with(
            url,
            headers={"Authorization": "Bearer test-token"},
        )

    async def test_can_limit_to_returning_a_single_result(self, mock_http_request, url):
        await fetch_from_storage_api("test/ad", limit_to_one_result=True)

        mock_http_request.assert_called_once_with(
            f"{url}?max_page_size=1",
            headers={"Authorization": "Bearer test-token"},
        )

    async def test_returns_dir_contents_object_with_authorized_resources(self):
        dir_contents = await fetch_from_storage_api("test-address")
        assert dir_contents.authorized is True
        assert dir_contents.resource_paths == {"a", "b"}
        assert dir_contents.folders == {"dir_a", "dir_b"}

    async def test_raises_authentication_error_on_401(self, http_response):
        http_response.status = 401
        with pytest.raises(AuthenticationError, match="Authentication failed"):
            await fetch_from_storage_api("test-address")

    @pytest.fixture
    def rejected_with_a_body(self, http_response):
        """The AuthenticationError a 401 carrying ``_UPSTREAM_401_BODY`` raises."""

        async def _run() -> AuthenticationError:
            http_response.status = 401
            http_response.text_response = _UPSTREAM_401_BODY
            with pytest.raises(AuthenticationError) as exc_info:
                await fetch_from_storage_api("test-address")
            return exc_info.value

        return _run

    async def test_401_keeps_the_upstream_body_out_of_the_client_message(
        self, rejected_with_a_body
    ):
        error = await rejected_with_a_body()

        assert _UPSTREAM_401_BODY not in error.user_message

    async def test_401_keeps_the_upstream_body_out_of_the_log(
        self, rejected_with_a_body
    ):
        # The internal message is logged in full by the exception interceptor
        # and the REST error middleware, and an upstream body is uncontrolled
        # text that can echo the requested folder path, so only the status
        # (and a problem title) reaches it.
        error = await rejected_with_a_body()

        assert _UPSTREAM_401_BODY not in str(error)

    async def test_401_carries_the_problem_title_for_the_log(self, http_response):
        http_response.status = 401
        http_response.text_response = json.dumps(
            {"status": 401, "title": "Unauthorized", "detail": _UPSTREAM_401_BODY}
        )

        with pytest.raises(AuthenticationError) as exc_info:
            await fetch_from_storage_api("test-address")

        assert str(exc_info.value).endswith(" - HTTP 401 (Unauthorized)")

    async def test_classifies_200_as_listed(self):
        dir_contents = await fetch_from_storage_api("test-address")
        assert dir_contents.outcome is ListingOutcome.LISTED

    async def test_returns_unauthorized_dir_contents_on_403(self, http_response):
        http_response.status = 403
        dir_contents = await fetch_from_storage_api("test-address")
        assert dir_contents.authorized is False

    async def test_classifies_403_as_forbidden(self, http_response):
        http_response.status = 403
        dir_contents = await fetch_from_storage_api("test-address")
        assert dir_contents.outcome is ListingOutcome.FORBIDDEN

    @pytest.fixture
    def not_found_with_body(self, http_response):
        """Answer the listing with a 404 carrying the given body."""

        def _set(body):
            http_response.status = 404
            http_response.text_response = body

        return _set

    @pytest.mark.parametrize("body", EMPTY_LISTING_BODIES, ids=EMPTY_LISTING_IDS)
    async def test_empty_listing_404_is_authorized(self, body, not_found_with_body):
        # The storage service runs its List check before it reads any blobs,
        # so this 404 is only ever sent to a principal that may list the
        # folder.
        not_found_with_body(body)
        dir_contents = await fetch_from_storage_api("test-address")
        assert dir_contents.authorized is True

    @pytest.mark.parametrize("body", EMPTY_LISTING_BODIES, ids=EMPTY_LISTING_IDS)
    async def test_empty_listing_404_has_no_files(self, body, not_found_with_body):
        not_found_with_body(body)
        dir_contents = await fetch_from_storage_api("test-address")
        assert dir_contents.resource_paths == set()

    @pytest.mark.parametrize("body", EMPTY_LISTING_BODIES, ids=EMPTY_LISTING_IDS)
    async def test_empty_listing_404_has_no_folders(self, body, not_found_with_body):
        not_found_with_body(body)
        dir_contents = await fetch_from_storage_api("test-address")
        assert dir_contents.folders == set()

    @pytest.mark.parametrize("body", EMPTY_LISTING_BODIES, ids=EMPTY_LISTING_IDS)
    async def test_classifies_empty_listing_404_as_empty_listing(
        self, body, not_found_with_body
    ):
        not_found_with_body(body)
        dir_contents = await fetch_from_storage_api("test-address")
        assert dir_contents.outcome is ListingOutcome.EMPTY_LISTING

    @pytest.mark.parametrize(
        "body", UNRECOGNIZED_NOT_FOUND_BODIES, ids=UNRECOGNIZED_NOT_FOUND_IDS
    )
    async def test_other_404_is_unauthorized(self, body, not_found_with_body):
        not_found_with_body(body)
        dir_contents = await fetch_from_storage_api("test-address")
        assert dir_contents.authorized is False

    @pytest.mark.parametrize(
        "body", UNRECOGNIZED_NOT_FOUND_BODIES, ids=UNRECOGNIZED_NOT_FOUND_IDS
    )
    async def test_classifies_other_404_as_unrecognized_not_found(
        self, body, not_found_with_body
    ):
        not_found_with_body(body)
        dir_contents = await fetch_from_storage_api("test-address")
        assert dir_contents.outcome is ListingOutcome.UNRECOGNIZED_NOT_FOUND

    @pytest.fixture
    def unreadable_404(self, http_response, mocker):
        """A 404 whose body read fails, as a dropped connection would."""
        # Retries would sleep for real if the 404 branch raised.
        mocker.patch.object(asyncio, "sleep")
        http_response.status = 404
        mocker.patch.object(
            http_response, "text", side_effect=ConnectionResetError("body lost")
        )

    async def test_404_with_unreadable_body_does_not_raise_and_is_unauthorized(
        self, unreadable_404
    ):
        # Raising here would fail the event's authorization check, which
        # nacks the message and tears the stream down.
        dir_contents = await fetch_from_storage_api("test-address")
        assert dir_contents.authorized is False

    async def test_classifies_404_with_unreadable_body_as_unrecognized_not_found(
        self, unreadable_404
    ):
        dir_contents = await fetch_from_storage_api("test-address")
        assert dir_contents.outcome is ListingOutcome.UNRECOGNIZED_NOT_FOUND

    async def test_404_with_unreadable_body_is_not_retried(
        self, unreadable_404, mock_http_request
    ):
        await fetch_from_storage_api("test-address")
        mock_http_request.assert_called_once()

    async def test_returns_unauthorized_dir_contents_on_unsupported_address_400(
        self, http_response
    ):
        # storage-service returns this when the address routes to no configured
        # backend; we treat it as an unauthorized directory so the stream still
        # opens.
        http_response.status = 400
        http_response.text_response = UNSUPPORTED_ADDRESS_BODY
        dir_contents = await fetch_from_storage_api("https://test-resource/x/")
        assert dir_contents.authorized is False

    async def test_classifies_unsupported_address_400_as_unsupported_address(
        self, http_response
    ):
        http_response.status = 400
        http_response.text_response = UNSUPPORTED_ADDRESS_BODY
        dir_contents = await fetch_from_storage_api("https://test-resource/x/")
        assert dir_contents.outcome is ListingOutcome.UNSUPPORTED_ADDRESS

    async def test_other_400_still_raises(self, http_response, mocker):
        mocker.patch.object(asyncio, "sleep")
        http_response.status = 400
        http_response.text_response = json.dumps(
            {"status": 400, "title": "Bad Request", "detail": "malformed request"}
        )
        with pytest.raises(
            ServerError, match="Failed to get data from storage API: 400"
        ):
            await fetch_from_storage_api("test-address")

    async def test_other_400_carries_the_problem_title(self, http_response, mocker):
        mocker.patch.object(asyncio, "sleep")
        http_response.status = 400
        http_response.text_response = json.dumps(
            {"status": 400, "title": "Bad Request", "detail": "malformed request"}
        )

        with pytest.raises(ServerError) as exc_info:
            await fetch_from_storage_api("test-address")

        assert str(exc_info.value).endswith(
            "Failed to get data from storage API: 400 (Bad Request)"
        )

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param("not json", id="not-json"),
            pytest.param(json.dumps({"detail": "x"}), id="no-title"),
            pytest.param(json.dumps({"title": "  "}), id="blank-title"),
            pytest.param(json.dumps({"title": 7}), id="non-string-title"),
        ],
    )
    async def test_error_without_a_usable_title_names_the_status_alone(
        self, http_response, mocker, body
    ):
        mocker.patch.object(asyncio, "sleep")
        http_response.status = 500
        http_response.text_response = body

        with pytest.raises(ServerError) as exc_info:
            await fetch_from_storage_api("test-address")

        assert str(exc_info.value).endswith("Failed to get data from storage API: 500")

    async def test_error_with_an_unreadable_body_names_the_status(
        self, http_response, mocker
    ):
        mocker.patch.object(asyncio, "sleep")
        http_response.status = 400
        mocker.patch.object(
            http_response, "text", side_effect=ConnectionResetError("body lost")
        )

        with pytest.raises(ServerError) as exc_info:
            await fetch_from_storage_api("test-address")

        assert str(exc_info.value).endswith("Failed to get data from storage API: 400")

    class TestWhenErrorsReturnedFromApiCall:
        @pytest.fixture(autouse=True)
        def mock_retry_sleep(self, mocker):
            """
            Doing this for a shorter time between retries during the test suite.
            """
            mocker.patch.object(asyncio, "sleep")

        @pytest.fixture
        def mock_status(self, mocker):
            return mocker.patch.object(storage_api, "_status_code")

        async def test_it_retries_on_error(self, http_response, mock_status, mocker):
            mock_status.side_effect = [500, 500, 500, 200]
            spy = mocker.spy(http_response, "text")
            await fetch_from_storage_api("test-address")
            assert spy.call_count == 3

        async def test_it_raises_after_four_tries(self, mock_status):
            mock_status.side_effect = [500, 500, 500, 500]
            with pytest.raises(
                ServerError, match="Failed to get data from storage API: 500"
            ):
                await fetch_from_storage_api("test-address")

    class TestPagination:
        @pytest.fixture
        def paginated_responses(self):
            page1 = MockHttpResponse(
                json_response={
                    "sub_resource_addresses": ["file1", "file2"],
                    "subfolder_addresses": ["folder1"],
                    "next_continuation_handle": "page2-handle",
                }
            )
            page2 = MockHttpResponse(
                json_response={
                    "sub_resource_addresses": ["file3"],
                    "subfolder_addresses": ["folder2", "folder3"],
                    "next_continuation_handle": "page3-handle",
                }
            )
            page3 = MockHttpResponse(
                json_response={
                    "sub_resource_addresses": ["file4"],
                    "subfolder_addresses": [],
                }
            )
            return [page1, page2, page3]

        @pytest.fixture
        def mock_paginated_request(self, paginated_responses, mocker):
            futures = []
            for response in paginated_responses:
                future = asyncio.Future()
                future.set_result(response)
                futures.append(future)
            return mocker.patch.object(http_client.session, "get", side_effect=futures)

        async def test_paginates_until_no_continuation_handle(
            self, mock_paginated_request
        ):
            await fetch_from_storage_api("test/path")

            assert mock_paginated_request.call_count == 3

        async def test_collects_all_files_from_all_pages(self, mock_paginated_request):
            dir_contents = await fetch_from_storage_api("test/path")

            assert dir_contents.resource_paths == {"file1", "file2", "file3", "file4"}

        async def test_collects_all_folders_from_all_pages(
            self, mock_paginated_request
        ):
            dir_contents = await fetch_from_storage_api("test/path")

            assert dir_contents.folders == {"folder1", "folder2", "folder3"}

        async def test_passes_continuation_handle_in_subsequent_requests(
            self, mock_paginated_request
        ):
            await fetch_from_storage_api("test/path")

            calls = mock_paginated_request.call_args_list
            # First call should not have continuation_handle
            assert "continuation_handle" not in calls[0][0][0]
            # The Second call should have the handle from the first response
            assert "continuation_handle=page2-handle" in calls[1][0][0]
            # Third call should have the handle from second response
            assert "continuation_handle=page3-handle" in calls[2][0][0]

        async def test_does_not_paginate_when_limit_to_one_result_is_true(
            self, mock_paginated_request
        ):
            await fetch_from_storage_api("test/path", limit_to_one_result=True)

            assert mock_paginated_request.call_count == 1

        async def test_stops_when_continuation_handle_is_null(self, mocker):
            page1 = MockHttpResponse(
                json_response={
                    "sub_resource_addresses": ["file1"],
                    "subfolder_addresses": [],
                    "next_continuation_handle": None,
                }
            )
            future = asyncio.Future()
            future.set_result(page1)
            mock_request = mocker.patch.object(
                http_client.session, "get", return_value=future
            )

            dir_contents = await fetch_from_storage_api("test/path")

            assert mock_request.call_count == 1
            assert dir_contents.resource_paths == {"file1"}


@pytest.mark.asyncio
class TestDirContentsConstructionPassesDirPath:
    """
    All `DirectoryContents` construction sites in storage_api must pass
    `dir_path` so future mutations on those instances enqueue Ops. Verified
    by reading `dir_path` off the returned instance.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def manage_http_session(self, mocker):
        mocker.patch.object(
            _settings_module,
            "storage_endpoint",
            return_value="storage-endpoint/",
        )
        await http_client.open()
        yield
        await http_client.close()

    @pytest.fixture
    def http_response_403(self):
        from tests.fixtures.mock_http_response import MockHttpResponse

        return MockHttpResponse(status=403)

    @pytest.fixture
    def http_response_200(self):
        from tests.fixtures.mock_http_response import MockHttpResponse

        return MockHttpResponse()

    async def test_authorized_response_carries_dir_path(
        self, mocker, http_response_200
    ):
        future = asyncio.Future()
        future.set_result(http_response_200)
        mocker.patch.object(http_client.session, "get", return_value=future)

        result = await fetch_from_storage_api("some/dir/")

        assert result.dir_path == "some/dir/"

    async def test_unauthorized_response_carries_dir_path(
        self, mocker, http_response_403
    ):
        future = asyncio.Future()
        future.set_result(http_response_403)
        mocker.patch.object(http_client.session, "get", return_value=future)

        result = await fetch_from_storage_api("some/dir/")

        assert result.dir_path == "some/dir/"
        assert result.authorized is False

    async def test_empty_listing_response_carries_dir_path(self, mocker):
        # The created events an empty listing admits mutate this entry, and
        # those mutations reach Redis only when it knows its dir_path.
        future = asyncio.Future()
        future.set_result(MockHttpResponse(status=404, text=AZURE_EMPTY_LISTING_BODY))
        mocker.patch.object(http_client.session, "get", return_value=future)

        result = await fetch_from_storage_api("some/dir/")

        assert result.dir_path == "some/dir/"
