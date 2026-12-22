# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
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
"""One exception-to-status table per error family, shared by the gRPC and REST services.

Each table maps the exceptions a backend call raises to the gRPC status code and the HTTP status the services
answer with, so the two transports cannot drift apart: a new exception type is added once, here.
"""

from dataclasses import dataclass
from typing import (
    Optional,
    Tuple,
    Type,
)

import grpc


@dataclass(frozen=True)
class ErrorStatus:
    """The answer to one exception type: a gRPC status code and the matching HTTP status."""

    grpc_code: grpc.StatusCode
    http_status: int


ErrorStatusTable = Tuple[Tuple[Type[BaseException], ErrorStatus], ...]

# folder_destination_error() (backends.storage_backend_interface): a v1beta2 Copy or Move onto an existing folder.
# A file cannot replace a folder, a state conflict (FAILED_PRECONDITION / 412); under fail_if_exists something is
# there (ALREADY_EXISTS / 409).
FOLDER_DESTINATION_ERRORS: ErrorStatusTable = (
    (FileExistsError, ErrorStatus(grpc.StatusCode.ALREADY_EXISTS, 409)),
    (IsADirectoryError, ErrorStatus(grpc.StatusCode.FAILED_PRECONDITION, 412)),
)


def error_status(error: BaseException, table: ErrorStatusTable) -> Optional[ErrorStatus]:
    """The status the table gives an exception (the first entry it is an instance of), or None."""
    for exception_type, status in table:
        if isinstance(error, exception_type):
            return status
    return None
