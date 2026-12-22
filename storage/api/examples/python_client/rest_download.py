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
import json
import sys
import urllib.parse

import requests
from utils import (
    REST_API_ROOT,
    unexpected_response,
)


# start body example
def download_via_body(api_root: str, resource_address: str, destination_file_name: str):
    api_url = api_root + f"/fileobject/by-address/{urllib.parse.quote_plus(resource_address)}?download_preference=body"
    response = requests.get(api_url, stream=True)
    if response.status_code == 200:
        with open(destination_file_name, "wb") as downloaded_file:
            for chunk in response.iter_content(chunk_size=None):
                downloaded_file.write(chunk)
        print(f"finished writing to file {destination_file_name}")
    else:
        raise unexpected_response(response)


# end body example


# start redirect example
def download_via_redirect(api_root: str, resource_address: str, destination_file_name: str):
    api_url = api_root + f"/fileobject/by-address/{urllib.parse.quote_plus(resource_address)}?download_preference=redirect"
    response = requests.get(api_url, stream=True)
    if response.status_code == 300:
        redirection_properties = json.loads(response.content)
        redirected_response = requests.get(
            redirection_properties["redirect_target_url"], headers=redirection_properties["additional_headers"], stream=True
        )
        if redirected_response.status_code == 200:
            with open(destination_file_name, "wb") as downloaded_file:
                for chunk in redirected_response.iter_content(chunk_size=None):
                    downloaded_file.write(chunk)
            print(f"finished writing to file {destination_file_name}")
        else:
            raise unexpected_response(redirected_response)
    else:
        raise unexpected_response(response)


# end redirect example


# start complete download example
def download(api_root: str, resource_address: str, destination_file_name: str):
    api_url = api_root + f"/fileobject/by-address/{urllib.parse.quote_plus(resource_address)}"
    response = requests.get(api_url, stream=True)
    if response.status_code == 200:
        with open(destination_file_name, "wb") as downloaded_file:
            for chunk in response.iter_content(chunk_size=None):
                downloaded_file.write(chunk)
        print(f"finished writing to file {destination_file_name}")
    elif response.status_code == 300:
        redirection_properties = json.loads(response.content)
        redirected_response = requests.get(
            redirection_properties["redirect_target_url"], headers=redirection_properties["additional_headers"], stream=True
        )

        if redirected_response.status_code == 200:
            with open(destination_file_name, "wb") as downloaded_file:
                for chunk in redirected_response.iter_content(chunk_size=None):
                    downloaded_file.write(chunk)
            print(f"finished writing to file {destination_file_name}")
        else:
            raise unexpected_response(redirected_response)
    else:
        raise unexpected_response(response)


# end complete download example


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("resource_address", help="The resource address of the data object to download")
    parser.add_argument("output", help="The name of the output file")
    parser.add_argument(
        "--server-address",
        default=REST_API_ROOT,
        help=f"The root URL of the REST API, below which /fileobject and /filefolder are served (default: {REST_API_ROOT})",
    )
    parser.add_argument(
        "--download-preference",
        "--download_preference",
        dest="download_preference",
        help="The preferred download method, the service chooses when not given",
        choices=["body", "redirect"],
    )
    args = parser.parse_args()

    try:
        if args.download_preference == "body":
            print("Downloading via response body...")
            download_via_body(api_root=args.server_address, resource_address=args.resource_address, destination_file_name=args.output)
        elif args.download_preference == "redirect":
            print("Downloading via redirect...")
            download_via_redirect(api_root=args.server_address, resource_address=args.resource_address, destination_file_name=args.output)
        else:
            print("Downloading via default method...")
            download(api_root=args.server_address, resource_address=args.resource_address, destination_file_name=args.output)
    except (requests.RequestException, RuntimeError, OSError) as exception:
        print(f"Failed to download {args.resource_address}: {exception}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
