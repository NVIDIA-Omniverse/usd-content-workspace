# SPDX-FileCopyrightText: Copyright (c) 2024-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from typing import (
    Dict,
    List,
    Optional,
    Tuple,
)

import grpc
from conformance_tests.steps.utils.rest_client import RestClient
from conformance_tests.storage_testdata_generator import AbstractTestDataGenerator
from nvidia.omniverse.storage.capabilities.v1alpha import (
    capabilities_pb2 as capabilities_pb2_v1alpha,
)
from nvidia.omniverse.storage.capabilities.v1alpha import (
    capabilities_pb2_grpc as capabilities_pb2_grpc_v1alpha,
)
from nvidia.omniverse.storage.capabilities.v1beta import (
    capabilities_pb2 as capabilities_pb2_v1beta,
)
from nvidia.omniverse.storage.capabilities.v1beta import (
    capabilities_pb2_grpc as capabilities_pb2_grpc_v1beta,
)
from nvidia.omniverse.storage.filefolder.v1alpha import (
    filefolder_service_pb2 as filefolder_service_pb2_v1alpha,
)
from nvidia.omniverse.storage.filefolder.v1alpha import (
    filefolder_service_pb2_grpc as filefolder_service_pb2_grpc_v1alpha,
)
from nvidia.omniverse.storage.filefolder.v1beta import (
    filefolder_service_pb2 as filefolder_service_pb2_v1beta,
)
from nvidia.omniverse.storage.filefolder.v1beta import (
    filefolder_service_pb2_grpc as filefolder_service_pb2_grpc_v1beta,
)
from nvidia.omniverse.storage.filefolder.v1beta2 import (
    filefolder_service_pb2 as filefolder_service_pb2_v1beta2,
)
from nvidia.omniverse.storage.filefolder.v1beta2 import (
    filefolder_service_pb2_grpc as filefolder_service_pb2_grpc_v1beta2,
)
from nvidia.omniverse.storage.fileobject.v1alpha import (
    fileobject_pb2 as fileobject_pb2_v1alpha,
)
from nvidia.omniverse.storage.fileobject.v1alpha import (
    fileobject_service_pb2 as fileobject_service_pb2_v1alpha,
)
from nvidia.omniverse.storage.fileobject.v1alpha import (
    fileobject_service_pb2_grpc as fileobject_service_pb2_grpc_v1alpha,
)
from nvidia.omniverse.storage.fileobject.v1beta import (
    fileobject_pb2 as fileobject_pb2_v1beta,
)
from nvidia.omniverse.storage.fileobject.v1beta import (
    fileobject_service_pb2 as fileobject_service_pb2_v1beta,
)
from nvidia.omniverse.storage.fileobject.v1beta import (
    fileobject_service_pb2_grpc as fileobject_service_pb2_grpc_v1beta,
)
from nvidia.omniverse.storage.fileobject.v1beta2 import (
    fileobject_pb2 as fileobject_pb2_v1beta2,
)
from nvidia.omniverse.storage.fileobject.v1beta2 import (
    fileobject_service_pb2 as fileobject_service_pb2_v1beta2,
)
from nvidia.omniverse.storage.fileobject.v1beta2 import (
    fileobject_service_pb2_grpc as fileobject_service_pb2_grpc_v1beta2,
)
from nvidia.omniverse.storage.metadata.v1alpha import (
    metadata_pb2 as metadata_pb2_v1alpha,
)
from nvidia.omniverse.storage.metadata.v1alpha import (
    metadata_pb2_grpc as metadata_pb2_grpc_v1alpha,
)
from nvidia.omniverse.storage.versioning.v1alpha import (
    versioning_pb2 as versioning_pb2_v1alpha,
)
from nvidia.omniverse.storage.versioning.v1alpha import (
    versioning_pb2_grpc as versioning_pb2_grpc_v1alpha,
)
from nvidia.omniverse.storage.versioning.v1beta import (
    versioning_pb2 as versioning_pb2_v1beta,
)
from nvidia.omniverse.storage.versioning.v1beta import (
    versioning_pb2_grpc as versioning_pb2_grpc_v1beta,
)
from nvidia.omniverse.storage.versioning.v1beta2 import (
    versioning_pb2 as versioning_pb2_v1beta2,
)
from nvidia.omniverse.storage.versioning.v1beta2 import (
    versioning_pb2_grpc as versioning_pb2_grpc_v1beta2,
)


class ConformanceTestClient:
    def __init__(self, grpc_port, grpc_channel, rest_endpoint: str, testdata_generator):
        self._grpc_port = grpc_port
        self._grpc_channel = grpc_channel
        self._rest_endpoint = rest_endpoint
        self._testdata_generator = testdata_generator
        self._capabilities_service = {
            "v1alpha": capabilities_pb2_grpc_v1alpha.CapabilitiesServiceStub(self._grpc_channel),
            "v1beta": capabilities_pb2_grpc_v1beta.CapabilitiesServiceStub(self._grpc_channel),
        }
        self._capabilities_pb2 = {
            "v1alpha": capabilities_pb2_v1alpha,
            "v1beta": capabilities_pb2_v1beta,
        }
        self._fileobject_service = {
            "v1alpha": fileobject_service_pb2_grpc_v1alpha.FileObjectServiceStub(self._grpc_channel),
            "v1beta": fileobject_service_pb2_grpc_v1beta.FileObjectServiceStub(self._grpc_channel),
            "v1beta2": fileobject_service_pb2_grpc_v1beta2.FileObjectServiceStub(self._grpc_channel),
        }
        self._fileobject_service_pb2 = {
            "v1alpha": fileobject_service_pb2_v1alpha,
            "v1beta": fileobject_service_pb2_v1beta,
            "v1beta2": fileobject_service_pb2_v1beta2,
        }
        self._fileobject_pb2 = {
            "v1alpha": fileobject_pb2_v1alpha,
            "v1beta": fileobject_pb2_v1beta,
            "v1beta2": fileobject_pb2_v1beta2,
        }
        self._filefolder_service = {
            "v1alpha": filefolder_service_pb2_grpc_v1alpha.FileFolderServiceStub(self._grpc_channel),
            "v1beta": filefolder_service_pb2_grpc_v1beta.FileFolderServiceStub(self._grpc_channel),
            "v1beta2": filefolder_service_pb2_grpc_v1beta2.FileFolderServiceStub(self._grpc_channel),
        }
        self._filefolder_service_pb2 = {
            "v1alpha": filefolder_service_pb2_v1alpha,
            "v1beta": filefolder_service_pb2_v1beta,
            "v1beta2": filefolder_service_pb2_v1beta2,
        }
        self._versioning_service = {
            "v1alpha": versioning_pb2_grpc_v1alpha.VersioningServiceStub(self._grpc_channel),
            "v1beta": versioning_pb2_grpc_v1beta.VersioningServiceStub(self._grpc_channel),
            "v1beta2": versioning_pb2_grpc_v1beta2.VersioningServiceStub(self._grpc_channel),
        }
        self._versioning_pb2 = {
            "v1alpha": versioning_pb2_v1alpha,
            "v1beta": versioning_pb2_v1beta,
            "v1beta2": versioning_pb2_v1beta2,
        }
        self._metadata_service = {"v1alpha": metadata_pb2_grpc_v1alpha.MetadataServiceStub(self._grpc_channel)}
        self._metadata_pb2 = {
            "v1alpha": metadata_pb2_v1alpha,
        }
        self._additional_testdata_generators: Dict[str, AbstractTestDataGenerator] = {}

    def grpc_port(self) -> int:
        return self._grpc_port

    def grpc_channel(self) -> grpc.Channel:
        return self._grpc_channel

    def capabilities_grpc_client(self, version):
        return self._capabilities_service[version]

    def capabilities_pb2(self, version):
        return self._capabilities_pb2[version]

    def fileobject_grpc_client(self, version):
        return self._fileobject_service[version]

    def fileobject_common_pb2(self, version):
        return self._fileobject_pb2[version]

    def fileobject_pb2(self, version):
        return self._fileobject_service_pb2[version]

    def filefolder_grpc_client(self, version):
        return self._filefolder_service[version]

    def filefolder_pb2(self, version):
        return self._filefolder_service_pb2[version]

    def versioning_grpc_client(self, version):
        return self._versioning_service[version]

    def versioning_pb2(self, version):
        return self._versioning_pb2[version]

    def metadata_grpc_client(self, version):
        return self._metadata_service[version]

    def metadata_pb2(self, version):
        return self._metadata_pb2[version]

    def speaks_protocol(self, protocol: str) -> bool:
        if protocol.lower() == "rest":
            return self._rest_endpoint is not None and self._rest_endpoint.lower() not in ["", "off"]
        elif protocol.lower() == "grpc":
            # TODO Currently assuming you always at least implement GRPC
            return True
        else:
            raise Exception(f"unknown protocol: {protocol}")

    def rest_base_url(self) -> str:
        return self._rest_endpoint

    def openapi_urls(self) -> List[str]:
        return [
            f"{self._rest_endpoint}/v1alpha/capabilities/openapi.json",
            f"{self._rest_endpoint}/v1beta/capabilities/openapi.json",
            f"{self._rest_endpoint}/v1alpha/fileobject/openapi.json",
            f"{self._rest_endpoint}/v1beta/fileobject/openapi.json",
            f"{self._rest_endpoint}/v1alpha/filefolder/openapi.json",
            f"{self._rest_endpoint}/v1beta/filefolder/openapi.json",
            f"{self._rest_endpoint}/v1alpha/versioning/openapi.json",
            f"{self._rest_endpoint}/v1beta/versioning/openapi.json",
        ] + [
            # Versions newer than v1beta are only expected from a service that advertises them.
            f"{self._rest_endpoint}/{version}/{service_name}/openapi.json"
            for service_name, version in self._advertised_rest_services()
            if version == "v1beta2" and service_name in ("fileobject", "filefolder", "versioning")
        ]

    def _advertised_rest_services(self) -> List[Tuple[str, str]]:
        """The (service_name, version) pairs the service advertises over REST."""
        response = self.rest_client().list_services()
        if response.status_code != 200:
            return []
        return [(service["service_name"], version) for service in response.json()["services"] for version in service["service_versions"]]

    def create_namespace(self, name, generator: Optional[AbstractTestDataGenerator] = None):
        if generator is None:
            namespace = self._testdata_generator.create_namespace(name)
            self._additional_testdata_generators[name] = self._testdata_generator
        else:
            namespace = generator.create_namespace(name)
            self._additional_testdata_generators[name] = generator
        return namespace

    def generator(self, name=None) -> AbstractTestDataGenerator:
        if name is None:
            return self._testdata_generator
        else:
            return self._additional_testdata_generators[name]

    def rest_client(self) -> RestClient:
        if not self.speaks_protocol("REST"):
            raise Exception(
                "Rest endpoint is not defined, test should not run and needs a protocol guard in front using 'given the service speaks...'"
            )
        return RestClient(self.rest_base_url())
