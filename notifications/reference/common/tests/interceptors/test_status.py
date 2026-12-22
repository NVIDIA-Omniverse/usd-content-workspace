# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import MagicMock

import pytest
from grpc import StatusCode

from notification_common.interceptors.status import status_after_exception


@pytest.fixture
def context():
    """A servicer context whose status is still OK."""
    servicer_context = MagicMock()
    servicer_context.code.return_value = StatusCode.OK
    return servicer_context


class TestStatusAfterException:
    def test_status_set_by_an_abort_is_kept(self, context):
        context.code.return_value = StatusCode.UNAUTHENTICATED

        assert status_after_exception(context) is StatusCode.UNAUTHENTICATED

    @pytest.mark.parametrize("code", [StatusCode.OK, None], ids=["ok", "unset"])
    def test_status_without_an_abort_is_unknown(self, context, code):
        context.code.return_value = code

        assert status_after_exception(context) is StatusCode.UNKNOWN

    def test_failing_status_read_is_unknown(self, context):
        context.code.side_effect = RuntimeError("context is gone")

        assert status_after_exception(context) is StatusCode.UNKNOWN
