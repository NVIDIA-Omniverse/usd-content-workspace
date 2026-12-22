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

Feature: ListRoutes() CapabilitiesAPI

  Background:
    Given a new test namespace called 'list_routes_test_alpha'
    And a connection to the storage service
    And an authenticated user

Scenario Outline: ListRoutes returns valid wildcard patterns
  Given the service speaks '<protocol>'
  And the '<protocol>' service supports the 'capabilities' API in version 'v1alpha' for feature 'capabilities'
  When calling '<protocol>' ListRoutes returns '<return_value>'
  Then the routes returned by ListRoutes are valid wildcard patterns
Examples:
  | protocol | return_value |
  | GRPC     | OK           |
  | REST     | 200          |

Scenario Outline: The address of an existing object is matched by a route
  Given the service speaks '<protocol>'
  And the '<protocol>' service supports the 'capabilities' API in version 'v1alpha' for feature 'capabilities'
  And the '<protocol>' service supports the 'fileobject' API in version 'v1alpha' for feature 'fileobject'
  Given a resource address for 'routed-<protocol>.usd'
  And an object of size '1024' exists at that address and is readable
  When calling '<protocol>' ListRoutes returns '<return_value>'
  Then that address is matched by a route returned by ListRoutes
Examples:
  | protocol | return_value |
  | GRPC     | OK           |
  | REST     | 200          |
