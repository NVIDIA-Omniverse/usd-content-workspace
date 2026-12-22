# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from notification_common.config import logging_config
from notification_common.config.common_settings import common_settings

# Stands in for an argument the caller left out, so that configure_logging is
# called without it and its own default applies.
_OMITTED = object()


@pytest.fixture
def configured_handler(mocker, mock_basic_config):
    """Run configure_logging and return the handler it would install on root."""

    def configure(tracing_enabled, structured=False, trace_context=_OMITTED):
        mocker.patch.object(common_settings, "tracing_enabled", tracing_enabled)
        mocker.patch.object(common_settings, "structured_logging", structured)
        kwargs = {} if trace_context is _OMITTED else {"trace_context": trace_context}
        logging_config.configure_logging(**kwargs)
        (handler,) = mock_basic_config.call_args.kwargs["handlers"]
        return handler

    return configure


@pytest.fixture
def configured_formatter(configured_handler):
    """Run configure_logging and return the formatter its handler uses.

    Takes the same arguments as ``configured_handler``.
    """

    def configure(*args, **kwargs):
        return configured_handler(*args, **kwargs).formatter

    return configure
