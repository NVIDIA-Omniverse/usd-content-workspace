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
import sys
import urllib.parse

import requests
from utils import (
    REST_API_ROOT,
    unexpected_response,
)

# start example


def delete(
    api_root: str,
    resource_address: str,
):
    api_url = api_root + f"/fileobject/by-address/{urllib.parse.quote_plus(resource_address)}"
    response = requests.delete(api_url)
    if response.status_code == 204:
        print(f"Done deleting via rest, file {resource_address}!")
    else:
        raise unexpected_response(response)


# end example


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("resource_address", help="The resource address of the data object to delete")
    parser.add_argument(
        "--server-address",
        default=REST_API_ROOT,
        help=f"The root URL of the REST API, below which /fileobject and /filefolder are served (default: {REST_API_ROOT})",
    )
    args = parser.parse_args()

    try:
        delete(api_root=args.server_address, resource_address=args.resource_address)
    except (requests.RequestException, RuntimeError) as exception:
        print(f"Failed to delete {args.resource_address}: {exception}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
