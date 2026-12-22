# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The error the queue-policy hook raises when a policy cannot be applied."""

from __future__ import annotations


class PolicyApplyError(Exception):
    """A policy could not be applied. Fatal -- fails the Job and the release.

    ``policy`` names the policy the failure concerns (for example ``the
    dead-letter-queue policy 'dead-letter-queue-limits'``), or is None for a
    failure found before either policy is built or sent that concerns both,
    such as a vhost that cannot be determined, a vhost mismatch, or a missing
    credential. A failure at the broker -- an unreachable management API or a
    vhost it does not know -- surfaces at the first PUT and is reported
    against the policy being PUT, the event-queue policy first. ``main`` puts
    it in its error line.
    """

    policy: str | None = None
