# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve one real Discovery v2beta capability on loopback for the guide."""

from concurrent.futures import ThreadPoolExecutor

import grpc
from discovery_conformance.generated.nvidia.omniverse.discovery.capabilities.v2beta import (
    capabilities_service_pb2 as messages,
    capabilities_service_pb2_grpc as rpc,
)


class Catalog(rpc.CapabilitiesServiceServicer):
    def ListServices(self, request, context):
        if request.page_token or request.page_size < 0:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Invalid page request")
        response = messages.ListServicesResponse()
        entry = response.services.add(service_name="capabilities")
        endpoint = entry.grpc_services.add().endpoints.add()
        endpoint.service_name = messages.DESCRIPTOR.services_by_name["CapabilitiesService"].full_name
        return response


def main():
    server = grpc.server(ThreadPoolExecutor(max_workers=2), options=[("grpc.so_reuseport", 0)])
    rpc.add_CapabilitiesServiceServicer_to_server(Catalog(), server)
    server.add_insecure_port("127.0.0.1:15061")
    server.start()
    print("Listening on 127.0.0.1:15061", flush=True)
    try:
        server.wait_for_termination()
    except KeyboardInterrupt:
        server.stop(0).wait()


if __name__ == "__main__":
    main()
