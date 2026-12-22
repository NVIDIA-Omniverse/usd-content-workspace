# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from fastapi.testclient import TestClient

from notification_common.access_log import AccessLogHooks
from notification_common.config.common_settings import common_settings
from notification_common.config.observability_config import (
    ACCESS_LOG_EXCLUDED_PATHS,
)
from notification_common.rest.middleware import access_log_call
from notification_common.rest.middleware.access_log_middleware import (
    AccessLogMiddleware,
)
from tests.rest.conftest import RESOURCE_PATH
from tests.rest.middleware.access_log_middleware.conftest import (
    CHANNEL_POOL_PATH,
    SUBSCRIBE_PATH,
    _http_scope,
)

#: A reconnect token value that must never reach an access record.
RECONNECT_TOKEN = "sentinel-reconnect-token"


class TestAccessLogMiddleware:
    class TestCall:
        class TestExclusions:
            @pytest.mark.parametrize("path", ACCESS_LOG_EXCLUDED_PATHS)
            def test_default_excluded_path_writes_no_record(
                self, client, access_records, path
            ):
                client.get(path)
                client.get(RESOURCE_PATH)

                assert [record["endpoint"] for record in access_records.records()] == [
                    f"GET {RESOURCE_PATH}"
                ]

            def test_unserved_capabilities_probe_404_writes_no_record(
                self, client, access_records
            ):
                # The REST Capabilities API path, which this app does not serve.
                response = client.get("/v1beta/services")
                client.get(RESOURCE_PATH)

                assert (
                    response.status_code,
                    [record["endpoint"] for record in access_records.records()],
                ) == (404, [f"GET {RESOURCE_PATH}"])

            def test_hooks_excluded_path_writes_no_record(
                self, access_app, access_records
            ):
                client = TestClient(
                    access_app(AccessLogHooks(excluded_paths={CHANNEL_POOL_PATH}))
                )

                client.get(CHANNEL_POOL_PATH)
                client.get(RESOURCE_PATH)

                assert [record["endpoint"] for record in access_records.records()] == [
                    f"GET {RESOURCE_PATH}"
                ]

            @pytest.mark.asyncio
            async def test_non_http_scope_passes_through_without_a_record(
                self, access_log_enabled, access_records, mocker
            ):
                inner = mocker.AsyncMock()
                scope = {"type": "lifespan"}

                await AccessLogMiddleware(inner)(scope, "receive", "send")

                assert (inner.await_args.args, access_records.lines()) == (
                    (scope, "receive", "send"),
                    [],
                )

        class TestHooks:
            def test_rename_replaces_the_default_operation(
                self, access_app, access_records
            ):
                TestClient(
                    access_app(AccessLogHooks(operation_names={"get_item": "item"}))
                ).get("/api/v1/items/7")

                assert access_records.record()["operation"] == "item"

            def test_redaction_removes_declared_and_sub_dependency_params(
                self, access_app, access_records
            ):
                TestClient(
                    access_app(
                        AccessLogHooks(
                            redacted_params={"reconnect_token", "filter_groups"}
                        )
                    )
                ).get(
                    SUBSCRIBE_PATH,
                    params={"reconnect_token": RECONNECT_TOKEN, "filter_groups": "g"},
                )

                assert access_records.record()["request"] == {"params": {}}

            def test_redacted_token_is_absent_from_the_line(
                self, access_app, access_records
            ):
                TestClient(
                    access_app(AccessLogHooks(redacted_params={"reconnect_token"}))
                ).get(SUBSCRIBE_PATH, params={"reconnect_token": RECONNECT_TOKEN})

                assert RECONNECT_TOKEN not in access_records.text()

            def test_sub_dependency_param_is_declared(self, client, access_records):
                client.get(SUBSCRIBE_PATH, params={"filter_groups": "g"})

                assert access_records.record()["request"] == {
                    "params": {"filter_groups": "g"}
                }

        class TestAccessLogsOff:
            def test_no_record_is_written(self, client, access_records, mocker):
                mocker.patch.object(common_settings, "access_log_enabled", False)

                client.get(RESOURCE_PATH)
                client.get("/api/v1/nothing/here")

                assert access_records.lines() == []


class TestDeclaredParams:
    def test_unmatched_request_has_none(self):
        assert access_log_call._declared_params(_http_scope(None), None) == {}
