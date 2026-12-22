# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from tests.app.lib.rabbitmq.mock_messages import MockMessageWithXDeath


class TestMockMessageWithXDeath:
    """
    The SDD's Test Fixtures section requires a MockMessage variant carrying
    x-death headers so reason/origin-queue decoding can be exercised. This
    Task introduces no header-decoding helper, so these tests scope the
    variant to making the x-death structure available for the Epic 2
    consume/replay work.
    """

    def test_exposes_x_death_array_shape(self):
        msg = MockMessageWithXDeath(b'{"a": "b"}')
        x_death = msg.headers["x-death"]
        assert x_death[0]["reason"] == "rejected"

    def test_exposes_origin_queue(self):
        msg = MockMessageWithXDeath(b'{"a": "b"}')
        assert msg.headers["x-death"][0]["queue"] == "origin-queue"

    def test_exposes_delivery_count(self):
        msg = MockMessageWithXDeath(b'{"a": "b"}')
        assert msg.headers["x-delivery-count"] == 1
