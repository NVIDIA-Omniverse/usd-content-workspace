# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging
import os

logger = logging.getLogger(__name__)


async def run():
    """Run the main service."""
    # Import app modules here to avoid loading auth settings in scaler mode
    from notification_common.servers import start_servers

    from app.config import settings

    # Before anything starts: with the management API switch on,
    # UpdateDurableQueue needs the management API credential, and a deployment
    # without it must fail here, by name, rather than on every update at
    # runtime. The method itself returns at once while the switch is off.
    settings.settings.require_rabbitmq_management_settings()

    from app.grpc.grpc_server import GrpcServer
    from app.lib.rabbitmq import rabbitmq_connector
    from app.rest.rest_server import RestServer

    # Importing the singleton registers the channel-pool observable gauges with
    # the meter provider. Nothing else consumes it (its gauges are callback-
    # driven and read pool stats at scrape time), so it must be imported
    # explicitly at service startup, on the service path only (not the scaler).
    import app.lib.observability.channel_pool_metrics  # noqa: F401

    from app.lib.rabbitmq import management_api

    rest_server_class = RestServer if settings.settings.rest_api_enabled else None

    # start_servers closes the shared clients (the connector and the
    # process-wide HTTP session) in its own finally, once both servers have
    # stopped. While the management API switch is on, UpdateDurableQueue reads
    # the management API through that shared session, and the durable
    # connect-time checks and the dead-letter browse session's delivery-limit
    # check read it through a session of their own, which this finally closes
    # right after them, on every way the servers end. With the switch off that
    # session is never opened, and the close does nothing.
    try:
        await start_servers.start_servers(
            rabbitmq_connector, GrpcServer, rest_server_class
        )
    finally:
        await management_api.close_session()


async def run_scaler():
    """Run the autoscaler instead of the main service."""
    from notification_common.scaler import run_autoscaler

    await run_autoscaler()


if __name__ == "__main__":
    mode = os.environ.get("OMNI_EVENTS_MODE", "service").lower()

    if mode == "scaler":
        asyncio.run(run_scaler())
    else:
        asyncio.run(run())
