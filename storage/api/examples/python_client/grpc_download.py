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

import argparse
import os
import stat
import sys
import tempfile

import grpc
import requests
from nvidia.omniverse.storage.fileobject.v1alpha.fileobject_service_pb2 import (
    DownloadPreference,
    ReadFromAddressRequest,
)
from utils import (
    GRPC_SERVICE_ENDPOINT,
    unexpected_response,
)

# isort: split
# start example
from nvidia.omniverse.storage.fileobject.v1alpha.fileobject_service_pb2_grpc import (
    FileObjectServiceStub,
)


def download(
    grpc_address: str,
    resource_address: str,
    destination_file_name: str,
    download_preference: DownloadPreference,
):
    # Write to a private temporary file next to the destination and move it into place only after the
    # download succeeds, so a failed download never leaves a partial file or touches someone else's file.
    file_descriptor, partial_file_name = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(destination_file_name)), prefix=".download-")
    source = "grpc"
    try:
        with os.fdopen(file_descriptor, "wb") as destination_file, grpc.insecure_channel(grpc_address) as channel:
            storage_api_server = FileObjectServiceStub(channel)
            for reply in storage_api_server.ReadFromAddress(
                ReadFromAddressRequest(resource_address=resource_address, download_preference=download_preference)
            ):
                if reply.HasField("resource_info"):
                    print(f"Found {resource_address}, downloading {reply.resource_info.metadata.data_object_size} bytes")
                elif reply.HasField("chunk"):
                    destination_file.write(reply.chunk.chunk)
                elif reply.HasField("redirect"):
                    redirected_response = requests.get(
                        reply.redirect.redirect_target_url,
                        headers={header.name: header.value for header in reply.redirect.additional_headers},
                        stream=True,
                    )
                    if not redirected_response.ok:
                        raise unexpected_response(redirected_response)
                    for chunk in redirected_response.iter_content(chunk_size=None):
                        destination_file.write(chunk)
                    source = "webserver"
                    break
                else:
                    raise RuntimeError(f"Unexpected reply {reply}")
        # mkstemp creates the file readable by its owner only; give it the mode the destination has, or the
        # mode a newly created file would get under the current umask, before it takes the destination's place.
        try:
            mode = stat.S_IMODE(os.stat(destination_file_name).st_mode)
        except FileNotFoundError:
            umask = os.umask(0)
            os.umask(umask)
            mode = 0o666 & ~umask
        os.chmod(partial_file_name, mode)
        os.replace(partial_file_name, destination_file_name)
    except BaseException:
        os.remove(partial_file_name)
        raise
    print(f"Done downloading via {source}, file {destination_file_name} written!")


# end example


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("resource_address", help="The resource address of the data object to download")
    parser.add_argument("output", help="The name of the output file")
    parser.add_argument(
        "--download-preference",
        help="The preferred download method, the service chooses when not given",
        choices=["body", "redirect"],
    )
    args = parser.parse_args()
    preference: DownloadPreference = DownloadPreference.DOWNLOAD_PREFERENCE_UNSPECIFIED
    if args.download_preference == "body":
        preference = DownloadPreference.DOWNLOAD_PREFERENCE_BODY
    elif args.download_preference == "redirect":
        preference = DownloadPreference.DOWNLOAD_PREFERENCE_REDIRECT

    try:
        download(
            grpc_address=GRPC_SERVICE_ENDPOINT,
            resource_address=args.resource_address,
            destination_file_name=args.output,
            download_preference=preference,
        )
    except (grpc.RpcError, requests.RequestException, RuntimeError, OSError) as e:
        print(f"Failed to download {args.resource_address}: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
