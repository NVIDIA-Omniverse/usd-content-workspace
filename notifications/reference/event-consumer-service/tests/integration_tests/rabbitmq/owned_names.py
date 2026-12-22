# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Names for the broker policies the REAL-broker tests in this package create.

Several modules here put policies on the broker, and under xdist they run at
the same time. A module that guards a shared broker by comparing its policies
before and after a test would then see a neighbour's policy appear between
the two snapshots, and fail on it rather than on any damage it did. So every
policy a test creates is named ``OWNED_NAME_PREFIX``, then a kind made of
lowercase letters, digits and hyphens, then a hyphen and a uuid4. Such a guard
leaves every name of that shape (``is_owned``) out of its comparison: what is
left is exactly the set no test may disturb, such as a deployment's
``event-queue-limits``. A test policy named any other way would be compared as
if a deployment owned it.

``owned_name`` builds such a name. A module that names several objects after
one run may instead put the prefix and kind in front of a uuid4 of its own, as
long as the result has the same shape. The modules that create policies name
their queues and users the same way, so a leftover can be traced to them.
"""

import re
import uuid

# The prefix that marks a broker object as created by a test. Chosen so that
# no deployment would plausibly name a policy with it.
OWNED_NAME_PREFIX = "integration-test-"

# A test-owned name: the prefix, a kind, and the uuid4 that makes it unique.
# The uuid4 is what keeps a real policy that merely starts with the prefix in
# a guard's comparison.
_OWNED_NAME = re.compile(
    re.escape(OWNED_NAME_PREFIX)
    + r"[a-z0-9-]+-"
    + r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)


def owned_name(kind: str) -> str:
    """A unique test-owned name: the prefix, ``kind``, then a uuid4."""
    return f"{OWNED_NAME_PREFIX}{kind}-{uuid.uuid4()}"


def is_owned(name: str) -> bool:
    """Whether ``name`` has the shape of a test-owned name."""
    return _OWNED_NAME.fullmatch(name) is not None
