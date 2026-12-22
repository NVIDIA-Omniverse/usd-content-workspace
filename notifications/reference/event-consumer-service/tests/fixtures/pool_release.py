# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Count the pool releases of the one channel a test is about (issue b.rtp).

Every consumer's ``connector`` is the module-global ``rabbitmq_connector``,
so a test that patches its ``return_channel`` records every release in the
process, not only its own stream's. A ``NonDurableQueueConsumer`` that an
earlier test left holding a channel stays alive until the garbage
collector frees it, and when that happens while a later test's event loop
is running, its ``__del__`` schedules ``cleanup_channel()``, which awaits
the later test's mock with the leaked consumer's channel. The collector
picks that moment, not the test, so a count of every await on the mock
(``assert_awaited_once``, ``assert_called_once*``, ``call_count``,
``.called``) fails at random under load and random ordering.

:func:`releases_of` counts only the awaits that released the channel under
test. A second release of that same channel still counts, so a stream that
really returns its own channel twice still fails a ``== 1`` assertion. It
lives here rather than in a test module because test modules cannot import
from each other.
"""


def releases_of(return_channel, channel):
    """
    The number of times ``return_channel`` was awaited with ``channel``.

    :param return_channel: The ``AsyncMock`` patched over
        ``rabbitmq_connector.return_channel``.
    :param channel: The pool channel the test's own stream holds, matched
        by identity.
    :returns: How many awaits passed ``channel`` as their first positional
        argument. Awaits that released any other channel are not counted.
    """
    return sum(
        1
        for await_args in return_channel.await_args_list
        if await_args.args and await_args.args[0] is channel
    )
