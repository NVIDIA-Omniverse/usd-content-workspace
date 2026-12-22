# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
A sentinel for the text of an exception the service did not compose, and a
reader for where a log record could carry it.

An exception-logging site names the exception by its class (or as
notification_common's ``describe_exception`` renders it) and keeps the
traceback's frames in the record's ``exc_text``, with ``exc_info`` unset. The
tests that pin a site raise an exception whose text is
``SENTINEL_EXCEPTION_TEXT`` and look for it in the record's rendered message
and its traceback.
"""

import logging

#: Text an exception carries that no log record or span may hold: a user
#: name in a path, as an upstream error's text could quote one.
SENTINEL_EXCEPTION_TEXT = "sentinel-exception-text /users/sentinel-user/f.usd"


def record_text(record: logging.LogRecord) -> str:
    """The record's rendered message and its traceback, as one string."""
    return f"{record.getMessage()}\n{record.exc_text or ''}"
