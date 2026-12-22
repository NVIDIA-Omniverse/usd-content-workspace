// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import { useQuery } from "@tanstack/react-query";
import { useAppConfig } from "@/hooks/useAppConfig";
import { useServiceApi } from "@/hooks/useServiceApi";
import { getApiOptions } from "@/services/api";
import { Connection } from "@/state/slices/connectionSlice";

/**
 * Loads all services advertised by discovery for a connection, with their versions.
 */
export function useConnectionServicesQuery(connection: Connection) {
  const { requestTimeout } = useAppConfig();
  const { getServices } = useServiceApi();
  return useQuery({
    queryKey: connectionServicesQueryKey(connection.endpoint),
    queryFn: () => getServices(connection.info.discovery, getApiOptions(connection, { requestTimeout })),
  });
}

export function connectionServicesQueryKey(endpoint: string) {
  return [endpoint, "services"] as const;
}
